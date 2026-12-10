"""A small fake of Prusa Account, Prusa Connect and PrusaLink for the tests.

It mimics what the integration relies on:

* Prusa Account: OAuth2 authorize (PKCE S256) redirecting to a Django-style
  login form (CSRF cookie + hidden field), optional TOTP step, token endpoint
  with single-use rotating refresh tokens.
* Prusa Connect: ``/app/...`` REST endpoints (Bearer), commands, queue,
  history, files, camera snapshots and the GraphQL camera query.
* Camera signalling: Socket.IO v4 over WebSocket at ``/socket.io/`` with a
  fake Buddy3D camera (protobuf status / settings).
* PrusaLink: ``/api/v1`` with ``X-Api-Key``.

Everything is served by one aiohttp app under path prefixes:
``/account`` (Prusa Account), ``/connect`` (Prusa Connect), ``/graphql``,
``/link`` (PrusaLink).
"""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import secrets
import time
from typing import Any
from urllib.parse import urlencode

from aiohttp import WSMsgType, web

from custom_components.prusa_connect.camera_control import (
    CAMERA_FEATURES,
    CAMERA_TO_SERVER,
    CAMERA_TRIGGER,
    CLIENT_AUTHENTICATION,
    SERVER_TO_CAMERA,
    WEBRTC,
    pb_decode,
    pb_encode,
)

CLIENT_ID = "MRHTlZhZqkNrrQ6FUPtjyusAz8nc59ErHXP8XkS4"
EMAIL = "maker@example.com"
PASSWORD = "correct horse"
OTP = "123456"
USER_ID = "4242"
API_KEY = "link-api-key"
PNG = b"\x89PNG\r\n\x1a\nfake-preview"
JPEG = b"\xff\xd8\xff\xe0fake-snapshot"

UUID_MK4 = "c0ffee00-0000-4000-8000-000000000001"
UUID_CORE = "c0ffee00-0000-4000-8000-000000000002"


def make_jwt(sub: str, exp: float) -> str:
    def enc(obj: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    return f"{enc({'alg': 'none'})}.{enc({'sub': sub, 'exp': int(exp)})}.{secrets.token_hex(8)}"


def _printer_mk4() -> dict[str, Any]:
    return {
        "uuid": UUID_MK4,
        "name": "Workshop MK4",
        "printer_type": "1.4.0",
        "printer_type_name": "MK4",
        "connect_state": "PRINTING",
        "printer_state": "PRINTING",
        "firmware": "6.2.0",
        "sn": "SN-MK4-0001",
        "network_info": {"lan_ipv4": "192.168.1.50"},
        "temp": {"temp_nozzle": 214.6, "target_nozzle": 215, "temp_bed": 59.8, "target_bed": 60},
        "speed": 100,
        "flow": 95,
        "axis_x": 120.0,
        "axis_y": 80.0,
        "axis_z": 2.4,
        "tools": {
            "1": {
                "material": "PETG",
                "temp": 214.6,
                "fan_hotend": 5200,
                "fan_print": 3100,
                "nozzle_diameter": 0.4,
                "active": True,
            }
        },
        "job_info": {
            "id": 77,
            "progress": 42,
            "time_remaining": 3600,
            "time_printing": 1800,
            "display_name": "benchy.bgcode",
            "path": "/usb/benchy.bgcode",
            "preview_url": "/connect/media/preview/77.png",
            "start": 1_765_000_000,
        },
        "dialog_info": None,
        "job_queue_count": 2,
        "support": {"current": "6.2.0", "latest": "6.2.0", "state": "supported"},
    }


def _printer_core() -> dict[str, Any]:
    return {
        "uuid": UUID_CORE,
        "name": "CORE One",
        "printer_type": "7.1.0",
        "printer_type_name": "CORE One",
        "connect_state": "IDLE",
        "printer_state": "IDLE",
        "firmware": "6.4.0",
        "sn": "SN-CORE-0002",
        "temp": {"temp_nozzle": 24.0, "target_nozzle": 0, "temp_bed": 23.5, "target_bed": 0},
        "speed": 100,
        "flow": 100,
        "axis_z": 10.0,
        "chamber": {"temp": 28.0, "target_temp": 0, "led_intensity": 80},
        "tools": {"1": {"material": "PLA", "nozzle_diameter": 0.4, "active": True}},
        "job_info": None,
        "support": {"current": "6.4.0+11974", "latest": "6.5.0", "state": "outdated"},
        "allowed_functionalities": ["fw_update", "files", "camera"],
    }


ALL_COMMANDS = [
    ("PAUSE_PRINT", [], ["PRINTING"]),
    ("RESUME_PRINT", [], ["PAUSED"]),
    ("STOP_PRINT", [], ["PRINTING", "PAUSED"]),
    ("SET_PRINTER_READY", [], ["IDLE", "FINISHED", "STOPPED"]),
    ("CANCEL_PRINTER_READY", [], ["READY"]),
    ("SET_NOZZLE_TEMPERATURE", [("nozzle_temperature", "integer", True)], []),
    ("SET_HEATBED_TEMPERATURE", [("bed_temperature", "integer", True)], []),
    ("SET_SPEED", [("speed", "integer", True)], ["PRINTING", "PAUSED"]),
    ("SET_FLOW", [("flow", "integer", True)], ["PRINTING", "PAUSED"]),
    ("HOME", [("axis", "string", False)], ["IDLE", "READY", "FINISHED", "STOPPED"]),
    ("MOVE", [("feedrate", "integer", True), ("x", "number", False), ("y", "number", False)], ["IDLE", "READY", "FINISHED", "STOPPED"]),
    ("MOVE_Z", [("feedrate", "integer", True), ("distance", "number", True)], ["IDLE", "READY", "FINISHED", "STOPPED"]),
    ("MOVE_E", [("feedrate", "integer", True), ("length", "number", True)], ["IDLE", "READY", "FINISHED", "STOPPED"]),
    ("UNLOAD_FILAMENT", [("filament", "string", True), ("nozzle_temperature", "integer", True), ("bed_temperature", "integer", True)], ["IDLE", "READY", "FINISHED", "STOPPED"]),
    ("CANCEL_OBJECT", [("object_id", "integer", True)], ["PRINTING", "PAUSED"]),
    ("DIALOG_ACTION", [("dialog_id", "integer", True), ("button", "string", True)], []),
    ("DISABLE_STEPPERS", [], ["IDLE", "READY", "FINISHED", "STOPPED"]),
    ("FLASH", [("path", "string", True)], ["IDLE", "READY", "FINISHED", "STOPPED"]),
]
CAMERA_FEATURE_LIST = (
    "SocketCom,PhotoResolution,UploadInterval,TimelapseEn,TimelapseInterval,GetSnapshot,"
    "LightEn,IrMode,SpeakerVolume,WiFi,FwVer,HwVer,CameraName,MicroSd,CameraReboot,"
    "McuTemp,VideoQuality,RtspStream,WebRtc,RotationX,RotationZ"
)


def _camera_status() -> dict[str, Any]:
    return {
        "control": {"camera_light": 2, "camera_mode": 1, "snapshot_interval": 30, "volume": 50},
        "video": {"quality": 2},
        "timelapse": {"enable": 2, "interval": 30, "file_count": 0},
        "system": {
            "fw_version": "1.4.2",
            "hw_version": "B3D-2",
            "camera_name": "Buddy3D cam",
            "sd_card": {"detected": 1, "size": 32 * 1024**3, "free": 8 * 1024**3, "used": 24 * 1024**3},
            "rtsp_server": {"mode": 3, "status": 2, "url": "rtsp://192.168.1.60:554/live"},
            "webrtc": {"mode": 2, "status": 2},
        },
        "network": {"wifi": {"ssid": "workshop", "signal_quality": 76}},
        "camera_status": {"mcu_temperature": 41.5},
        "camera_token": "camtoken",
    }


CHAMBER_COMMANDS = [
    ("SET_CHAMBER_TARGET_TEMP", [("chamber_target_temp", "integer", True)], []),
    ("SET_CHAMBER_LED_INTENSITY", [("chamber.led_intensity", "integer", True)], []),
]


def _commands(defs) -> list[dict[str, Any]]:
    return [
        {
            "command": name,
            "args": [{"name": a, "type": t, "required": r, "input": True} for a, t, r in args],
            "executable_from_state": states,
        }
        for name, args, states in defs
    ]


class MockPrusa:
    """State + aiohttp app of the fake cloud and PrusaLink."""

    def __init__(self, base_url: str) -> None:
        self.base = base_url.rstrip("/")
        self.account = f"{self.base}/account"
        self.connect = f"{self.base}/connect"
        self.two_factor = False
        self.email_verification = False  # extra e-mail code step (new device)
        self.passkey_offer: str | None = None  # None | "done_url" | "form"
        self.offer_shown = 0
        self.login_redirects_to_dashboard = False
        self.access_ttl = 3600
        self.reset()

    # -- state --------------------------------------------------------------------

    def reset(self) -> None:
        self.sessions: dict[str, dict[str, Any]] = {}
        self.codes: dict[str, dict[str, Any]] = {}
        self.access_tokens: set[str] = set()
        self.refresh_tokens: dict[str, bool] = {}  # token -> still valid
        self.token_requests: list[dict[str, str]] = []
        self.login_posts = 0
        self.resolve_calls: list[str] = []
        self.commands: list[tuple[str, str, dict[str, Any]]] = []
        self.queue_calls: list[tuple[str, str, Any]] = []
        self.requests: list[str] = []
        self.reject_next_command: str | None = None
        self.printers = {UUID_MK4: _printer_mk4(), UUID_CORE: _printer_core()}
        self.supported = {
            UUID_MK4: _commands(ALL_COMMANDS),
            UUID_CORE: _commands(ALL_COMMANDS + CHAMBER_COMMANDS),
        }
        self.queues = {
            UUID_MK4: [
                {
                    "id": 501,
                    "path": "/usb/part_a.bgcode",
                    "state": "PLANNED",
                    "file": {
                        "display_name": "part_a.bgcode",
                        "preview_url": "/connect/media/preview/501.png",
                        "meta": {"filament_type": "PETG", "estimated_print_time": 5400},
                    },
                    "planned": {"set_ready": False},
                },
                {
                    "id": 502,
                    "path": "/usb/part_b.bgcode",
                    "state": "PLANNED",
                    "file": {"display_name": "part_b.bgcode"},
                },
            ],
            UUID_CORE: [],
        }
        self.history = {
            UUID_MK4: [
                {"id": 70, "state": "FIN_OK", "file": {"display_name": "clip.bgcode"}, "start": 1, "end": 2, "time_printing": 600},
                {"id": 69, "state": "FIN_STOPPED", "file": {"display_name": "vase.bgcode"}},
            ],
            UUID_CORE: [],
        }
        self.cameras = {
            UUID_MK4: [
                {
                    "id": 11,
                    "name": "Buddy3D cam",
                    "type": "BUDDY",
                    "token": "camtoken",
                    "snapshots": {"lastSnapshotUrl": f"{self.connect}/media/snap/11.jpg"},
                    "features": ["SocketCom"],
                    "capabilities": [],
                    "rotation": 0,
                    "webcamUrl": None,
                }
            ],
            UUID_CORE: [],
        }
        self.cameras_extra: list[dict[str, Any]] = []
        self.snapshot = JPEG
        # Fake Buddy3D camera behind the signalling server.
        self.camera_online = True
        self.camera_state = _camera_status()
        self.camera_messages: list[tuple[str, dict[str, Any]]] = []
        self.camera_auths: list[dict[str, Any]] = []
        self.sio_connections = 0
        self.websockets: set[web.WebSocketResponse] = set()
        self.rotations: list[tuple[str, int]] = []
        self.webrtc_messages: list[dict[str, Any]] = []
        # Firmware update: file known to Connect, transfer simulated over polls.
        self.firmware_file = {
            "hash": "fwhash65",
            "team_id": 9,
            "name": "COREONE_firmware_6.5.0.bbf",
            "display_name": "COREONE_firmware_6.5.0.bbf",
            "meta": {"version": "6.5.0"},
        }
        self.firmware_downloads: list[dict[str, Any]] = []
        self.firmware_polls = 0
        self.job_detail = {
            77: {
                "id": 77,
                "state": "PRINTING",
                "cancelable": {
                    "objects": [
                        {"id": 0, "name": "Benchy 1", "canceled": False},
                        {"id": 1, "name": "Benchy 2", "canceled": True},
                    ]
                },
            }
        }
        self.link_status = {
            "printer": {
                "state": "PRINTING",
                "temp_nozzle": 210.0,
                "target_nozzle": 210.0,
                "temp_bed": 60.0,
                "target_bed": 60.0,
                "axis_z": 1.2,
                "speed": 100,
                "flow": 100,
                "fan_hotend": 5000,
                "fan_print": 2000,
                "material": "PLA",
            },
            "job": {"id": 9},
        }
        self.link_calls: list[tuple[str, str]] = []

    # -- helpers --------------------------------------------------------------------

    def issue_tokens(self) -> dict[str, Any]:
        access = make_jwt(USER_ID, time.time() + self.access_ttl)
        refresh = secrets.token_urlsafe(24)
        self.access_tokens.add(access)
        self.refresh_tokens[refresh] = True
        return {"access_token": access, "refresh_token": refresh, "token_type": "Bearer", "expires_in": self.access_ttl}

    def revoke_all(self) -> None:
        self.access_tokens.clear()
        for key in self.refresh_tokens:
            self.refresh_tokens[key] = False

    def expire_access_tokens(self) -> None:
        self.access_tokens.clear()

    def _authorized(self, request: web.Request) -> bool:
        auth = request.headers.get("Authorization", "")
        return auth.startswith("Bearer ") and auth[7:] in self.access_tokens

    def _session(self, request: web.Request) -> dict[str, Any] | None:
        sid = request.cookies.get("sessionid")
        return self.sessions.get(sid) if sid else None

    # -- app ------------------------------------------------------------------------

    def app(self) -> web.Application:
        app = web.Application()
        r = app.router
        r.add_get("/account/o/authorize/", self.authorize)
        r.add_get("/account/login/", self.login_page)
        r.add_post("/account/login/", self.login_post)
        r.add_post("/account/login/resolve/", self.resolve)
        r.add_get("/account/login/verify/", self.verify_page)
        r.add_get("/account/passkeys/offer/", self.offer_page)
        r.add_post("/account/passkeys/offer/", self.offer_post)
        r.add_get("/account/passkeys/offer/skip/", self.offer_skip)
        r.add_post("/account/login/verify/", self.verify_post)
        r.add_get("/account/login/totp/", self.totp_page)
        r.add_post("/account/login/totp/", self.totp_post)
        r.add_get("/account/", self.dashboard)
        r.add_post("/account/o/token/", self.token)
        r.add_get("/connect/login/auth-callback", self.callback)
        r.add_post("/graphql", self.graphql)
        r.add_get("/socket.io/", self.socketio)
        r.add_route("*", "/connect/{tail:.*}", self.connect_api)
        r.add_route("*", "/link/{tail:.*}", self.link_api)
        return app

    # -- Prusa Account -----------------------------------------------------------------

    async def authorize(self, request: web.Request) -> web.Response:
        q = request.query
        if q.get("client_id") != CLIENT_ID or q.get("code_challenge_method") != "S256":
            return web.Response(status=400, text="invalid_request")
        if q.get("redirect_uri") != f"{self.connect}/login/auth-callback":
            return web.Response(status=400, text="invalid redirect_uri")
        session = self._session(request)
        if session and session.get("user") and self.passkey_offer and not session.get("offer_done"):
            nxt = f"/account/o/authorize/?{request.query_string}"
            raise web.HTTPFound(f"/account/passkeys/offer/?{urlencode({'next': nxt})}")
        if session and session.get("user"):
            code = secrets.token_urlsafe(16)
            self.codes[code] = {"challenge": q["code_challenge"], "redirect_uri": q["redirect_uri"]}
            raise web.HTTPFound(f"{q['redirect_uri']}?{urlencode({'code': code})}")
        nxt = f"/account/o/authorize/?{request.query_string}"
        raise web.HTTPFound(f"/account/login/?{urlencode({'next': nxt})}")

    def _login_html(self, csrf: str, nxt: str, error: str = "") -> str:
        err = f'<div class="invalid-feedback d-block" role="alert">\n  {error}\n</div>' if error else ""
        stage = "password" if error else "email"
        return f"""<!doctype html><html><body>
<form data-tb-search-form="true"><input type="search" placeholder="Search"/></form>
<form id="lang-switcher" method="post" action="/account/i18n/">
  <input type="hidden" name="csrfmiddlewaretoken" value="{csrf}"><select name="language"></select></form>
<form id="recaptcha_form" novalidate method="post" action="" data-stage="{stage}" data-resolve-url="/account/login/resolve/">
  <input type="hidden" name="csrfmiddlewaretoken" value="{csrf}-masked">
  <input type="hidden" name="next" value="{nxt}" />
  {err}
  <div id="js-passkey-login-error" class="invalid-feedback" role="alert" style="display: none;"></div>
  <input type="text" name="email" placeholder="e.g. john@doe.com" autocomplete="username webauthn" required id="id_email">
  <button type="button" id="js-continue-btn">Continue</button>
  <input type="password" name="password" placeholder="Your password" required id="id_password">
  <button type="submit">Log in</button>
</form>
<form method="post" action="/account/newsletter/"><input type="hidden" name="csrfmiddlewaretoken" value="{csrf}">
  <input type="email" name="email"></form>
</body></html>"""

    async def resolve(self, request: web.Request) -> web.Response:
        form = await request.post()
        if request.headers.get("X-CSRFToken") not in (request.cookies.get("csrftoken"), f"{request.cookies.get('csrftoken')}-masked"):
            return web.Response(status=403, text="CSRF")
        email = str(form.get("email"))
        self.resolve_calls.append(email)
        if email == "sso@example.com":
            return web.json_response({"action": "redirect", "url": "/login/google"})
        if email != EMAIL:
            return web.json_response({"action": "register", "register_url": "/registration/"})
        return web.json_response({"action": "password"})

    async def login_page(self, request: web.Request) -> web.Response:
        csrf = request.cookies.get("csrftoken") or secrets.token_hex(16)
        resp = web.Response(
            text=self._login_html(csrf, request.query.get("next", "/account/")),
            content_type="text/html",
        )
        resp.set_cookie("csrftoken", csrf, path="/")
        return resp

    async def login_post(self, request: web.Request) -> web.Response:
        self.login_posts += 1
        form = await request.post()
        csrf = request.cookies.get("csrftoken")
        if not csrf or form.get("csrfmiddlewaretoken") not in (csrf, f"{csrf}-masked"):
            return web.Response(status=403, text="CSRF verification failed")
        nxt = str(form.get("next") or "/account/")
        if form.get("email") != EMAIL or form.get("password") != PASSWORD:
            return web.Response(
                text=self._login_html(csrf, nxt, "Inserted credentials are invalid."),
                content_type="text/html",
            )
        sid = secrets.token_hex(16)
        pending = self.two_factor or self.email_verification
        self.sessions[sid] = {"user": None if pending else USER_ID, "pending": USER_ID}
        if self.two_factor:
            target = f"/account/login/totp/?{urlencode({'next': nxt})}"
        elif self.email_verification:
            target = f"/account/login/verify/?{urlencode({'next': nxt})}"
        else:
            target = "/account/" if self.login_redirects_to_dashboard else nxt
        resp = web.Response(status=302, headers={"Location": target})
        resp.set_cookie("sessionid", sid, path="/")
        return resp

    def _totp_html(self, csrf: str, nxt: str, error: str = "") -> str:
        err = f'<div class="invalid-feedback">{error}</div>' if error else ""
        return f"""<html><body><form method="post">
<input type="hidden" name="csrfmiddlewaretoken" value="{csrf}">
<input type="hidden" name="next" value="{nxt}">
<input type="text" name="otp_token" autocomplete="one-time-code" inputmode="numeric">
{err}<button>Verify</button></form></body></html>"""

    async def totp_page(self, request: web.Request) -> web.Response:
        if not self._session(request):
            raise web.HTTPFound("/account/login/")
        csrf = request.cookies.get("csrftoken", "")
        return web.Response(text=self._totp_html(csrf, request.query.get("next", "/account/")), content_type="text/html")

    async def totp_post(self, request: web.Request) -> web.Response:
        session = self._session(request)
        form = await request.post()
        csrf = request.cookies.get("csrftoken")
        if not session or form.get("csrfmiddlewaretoken") != csrf:
            return web.Response(status=403, text="forbidden")
        nxt = str(form.get("next") or "/account/")
        if form.get("otp_token") != OTP:
            return web.Response(text=self._totp_html(csrf, nxt, "Invalid token"), content_type="text/html")
        if self.email_verification:
            raise web.HTTPFound(f"/account/login/verify/?{urlencode({'next': nxt})}")
        session["user"] = session["pending"]
        raise web.HTTPFound(nxt)

    def _verify_html(self, csrf: str, nxt: str, error: str = "") -> str:
        err = f'<ul class="errorlist"><li>{error}</li></ul>' if error else ""
        return f"""<html><body><p>We sent a code to your e-mail.</p>
<form method="post" action="">
<input type="hidden" name="csrfmiddlewaretoken" value="{csrf}">
<input type="hidden" name="next" value="{nxt}">
{err}<input type="text" name="verification_code" maxlength="8">
<input type="checkbox" name="trust_device"><button>Verify</button></form></body></html>"""

    async def verify_page(self, request: web.Request) -> web.Response:
        if not self._session(request):
            raise web.HTTPFound("/account/login/")
        return web.Response(
            text=self._verify_html(request.cookies.get("csrftoken", ""), request.query.get("next", "/account/")),
            content_type="text/html",
        )

    async def verify_post(self, request: web.Request) -> web.Response:
        session = self._session(request)
        form = await request.post()
        csrf = request.cookies.get("csrftoken")
        if not session or form.get("csrfmiddlewaretoken") != csrf:
            return web.Response(status=403, text="forbidden")
        nxt = str(form.get("next") or "/account/")
        if form.get("verification_code") != "ABC123":
            return web.Response(text=self._verify_html(csrf, nxt, "Wrong code."), content_type="text/html")
        session["user"] = session["pending"]
        raise web.HTTPFound(nxt)

    async def offer_page(self, request: web.Request) -> web.Response:
        if not (self._session(request) or {}).get("user"):
            raise web.HTTPFound("/account/login/")
        self.offer_shown += 1
        csrf = request.cookies.get("csrftoken", "")
        nxt = request.query.get("next", "/account/")
        if self.passkey_offer == "done_url":
            body = f"""<div id="js-passkeys" data-options-url="/account/passkeys/options/"
  data-verify-url="/account/passkeys/verify/"
  data-done-url="/account/passkeys/offer/skip/?{urlencode({'next': nxt})}"
  data-text-add-failed="Failed">
  <input type="hidden" name="csrfmiddlewaretoken" value="{csrf}">
  <h1>Sign in faster with a passkey</h1>
  <button type="button" id="js-add-passkey-btn" style="display:none">Add a passkey</button>
</div>"""
        else:
            body = f"""<h1>Sign in faster with a passkey</h1>
<button type="button" id="js-add-passkey-btn">Add a passkey</button>
<form method="post" action=""><input type="hidden" name="csrfmiddlewaretoken" value="{csrf}">
<input type="hidden" name="next" value="{nxt}"><button type="submit" name="action" value="dismiss">Not now</button></form>"""
        return web.Response(text=f"<html><body>{body}</body></html>", content_type="text/html")

    async def offer_post(self, request: web.Request) -> web.Response:
        session = self._session(request)
        form = await request.post()
        if not session or form.get("csrfmiddlewaretoken") != request.cookies.get("csrftoken") or form.get("action") != "dismiss":
            return web.Response(status=403, text="forbidden")
        session["offer_done"] = True
        raise web.HTTPFound(str(form.get("next") or "/account/"))

    async def offer_skip(self, request: web.Request) -> web.Response:
        session = self._session(request)
        if not session:
            raise web.HTTPFound("/account/login/")
        session["offer_done"] = True
        raise web.HTTPFound(request.query.get("next", "/account/"))

    async def dashboard(self, request: web.Request) -> web.Response:
        if not (self._session(request) or {}).get("user"):
            raise web.HTTPFound("/account/login/")
        return web.Response(text="<html><body>Your account</body></html>", content_type="text/html")

    async def callback(self, request: web.Request) -> web.Response:
        return web.Response(text="connect spa")

    async def token(self, request: web.Request) -> web.Response:
        form = dict(await request.post())
        self.token_requests.append({k: str(v) for k, v in form.items()})
        if form.get("client_id") != CLIENT_ID:
            return web.json_response({"error": "invalid_client"}, status=401)
        grant = form.get("grant_type")
        if grant == "authorization_code":
            info = self.codes.pop(str(form.get("code")), None)
            if info is None:
                return web.json_response({"error": "invalid_grant"}, status=400)
            verifier = str(form.get("code_verifier", ""))
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
            if challenge != info["challenge"] or form.get("redirect_uri") != info["redirect_uri"]:
                return web.json_response({"error": "invalid_grant", "error_description": "PKCE"}, status=400)
            return web.json_response(self.issue_tokens())
        if grant == "refresh_token":
            token = str(form.get("refresh_token"))
            if not self.refresh_tokens.get(token):
                return web.json_response({"error": "invalid_grant"}, status=400)
            self.refresh_tokens[token] = False  # single use
            return web.json_response(self.issue_tokens())
        return web.json_response({"error": "unsupported_grant_type"}, status=400)

    # -- Prusa Connect -----------------------------------------------------------------

    async def graphql(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.json_response({"message": "Unauthorized"}, status=401)
        body = await request.json()
        if "setRotation" in body["query"]:
            cam_id, rotation = str(body["variables"]["cameraUuid"]), body["variables"]["rotation"]
            self.rotations.append((cam_id, rotation))
            for cams in self.cameras.values():
                for cam in cams:
                    if str(cam["id"]) == cam_id:
                        cam["rotation"] = rotation
            return web.json_response(
                {"data": {"camera": {"setRotation": {"__typename": "Camera", "id": cam_id, "rotation": rotation}}}}
            )
        uuid = body["variables"]["printerUuid"]
        assert "camerasConnection" in body["query"]
        cams = self.cameras.get(uuid, []) + (self.cameras_extra if uuid == UUID_MK4 else [])
        return web.json_response(
            {
                "data": {
                    "camera": {
                        "camerasConnection": {
                            "__typename": "CameraConnection",
                            "edges": [{"node": c} for c in cams],
                            "totalCount": len(cams),
                        }
                    }
                }
            }
        )

    async def connect_api(self, request: web.Request) -> web.StreamResponse:
        tail = request.match_info["tail"]
        self.requests.append(f"{request.method} /{tail}")
        if not self._authorized(request):
            return web.json_response({"code": "UNAUTHORIZED", "message": "Unauthorized"}, status=401)
        parts = tail.strip("/").split("/")

        if parts == ["webrtc-config"]:
            return web.json_response(
                {
                    "configuration": {
                        "iceServers": [
                            {"urls": ["stun:stun1.example.com:3478", "stun:stun2.example.com:3478", "stun:stun3.example.com:3478"]},
                            {"urls": ["turn:turn.example.com:3478?transport=udp"], "username": "u1", "credential": "secret"},
                        ]
                    },
                    "ttl": 600,
                }
            )
        if parts[:2] == ["media", "preview"]:
            return web.Response(body=PNG, content_type="image/png")
        if parts[:2] == ["media", "snap"]:
            return web.Response(body=self.snapshot, content_type="image/jpeg")
        if parts == ["app", "printer-types"]:
            return web.json_response(
                {
                    "printer_types": [
                        {
                            "id": "1.4.0",
                            "name": "MK4",
                            "parameters": {
                                "temp_nozzle": {"min": 0, "max": 290},
                                "temp_bed": {"min": 0, "max": 110},
                                "print_speed": {"min": 50, "max": 255},
                                "feedrate_x": {"default": 2400},
                                "feedrate_z": {"default": 480},
                            },
                        }
                    ]
                }
            )
        if parts == ["app", "printers"]:
            return web.json_response(
                {"printers": [copy.deepcopy(p) for p in self.printers.values()], "pager": {"total": len(self.printers)}}
            )
        if len(parts) >= 3 and parts[:2] == ["app", "printers"]:
            uuid = parts[2]
            if uuid not in self.printers:
                return web.json_response({"code": "NOT_FOUND"}, status=404)
            rest = parts[3:]
            if not rest:
                return web.json_response(copy.deepcopy(self.printers[uuid]))
            if rest == ["supported-commands"]:
                return web.json_response({"commands": self.supported[uuid]})
            if rest == ["commands", "sync"] and request.method == "POST":
                body = await request.json()
                self.commands.append((uuid, body["command"], body.get("kwargs") or {}))
                if self.reject_next_command == body["command"]:
                    self.reject_next_command = None
                    return web.json_response({"event": {"event": "REJECTED", "data": {"reason": "Printer busy"}}})
                self._apply(uuid, body["command"], body.get("kwargs") or {})
                return web.json_response({"event": {"event": "FINISHED"}})
            if rest[0] == "queue":
                return await self._queue(request, uuid, rest[1:])
            if rest == ["firmware"]:
                return self._firmware(request, uuid)
            if rest == ["download-queue"] and request.method == "POST":
                body = await request.json()
                self.firmware_downloads.append(body)
                self.firmware_polls = 0
                return web.json_response({"id": 31}, status=201)
            if rest == ["jobs"]:
                states = request.query.getall("state", [])
                assert set(states) == {"FIN_OK", "FIN_ERROR", "FIN_STOPPED", "UNKNOWN"}
                return web.json_response({"jobs": self.history[uuid]})
            if rest[0] == "jobs" and len(rest) == 2:
                detail = self.job_detail.get(int(rest[1]))
                return web.json_response(detail) if detail else web.json_response({}, status=404)
            if rest == ["storages"]:
                return web.json_response(
                    {"storages": [{"mountpoint": "/usb", "name": "USB", "type": "USB", "read_only": False, "free_space": 1000}]}
                )
            if rest == ["files"]:
                path = request.query.get("path")
                files = [
                    {"type": "FOLDER", "path": "/usb/parts", "display_name": "parts"},
                    {
                        "type": "PRINT_FILE",
                        "path": "/usb/benchy.bgcode",
                        "display_name": "benchy.bgcode",
                        "size": 1234,
                        "m_timestamp": 1700000000,
                        "preview_url": "/connect/media/preview/1.png",
                        "meta": {"filament_type": "PLA", "estimated_print_time": 3600, "layer_height": 0.2},
                    },
                ]
                if path == "/usb/parts":
                    files = [{"type": "PRINT_FILE", "path": "/usb/parts/gear.bgcode", "display_name": "gear.bgcode"}]
                return web.json_response({"files": files})
        return web.json_response({"code": "NOT_FOUND_ENDPOINT"}, status=404)

    async def _queue(self, request: web.Request, uuid: str, rest: list[str]) -> web.Response:
        queue = self.queues[uuid]
        method = request.method
        if not rest and method == "GET":
            return web.json_response({"planned_jobs": queue, "pager": {"total": len(queue)}})
        if not rest and method == "POST":
            body = await request.json()
            self.queue_calls.append(("add", uuid, body))
            job = {"id": 600 + len(self.queue_calls), "path": body["path"], "state": "PLANNED", "file": {"display_name": body["path"].rsplit("/", 1)[-1]}}
            pos = body.get("position", -1)
            queue.insert(len(queue) if pos == -1 else pos, job)
            return web.json_response(job, status=201)
        if not rest and method == "DELETE":
            self.queue_calls.append(("clear", uuid, None))
            queue.clear()
            return web.Response(status=204)
        job_id = int(rest[0])
        job = next((j for j in queue if j["id"] == job_id), None)
        if job is None:
            return web.json_response({"message": "Job not found"}, status=404)
        if len(rest) == 2 and rest[1] == "retry" and method == "POST":
            self.queue_calls.append(("retry", uuid, job_id))
            return web.Response(status=204)
        if method == "DELETE":
            self.queue_calls.append(("remove", uuid, job_id))
            queue.remove(job)
            return web.Response(status=204)
        if method == "PATCH":
            body = await request.json()
            self.queue_calls.append(("move", uuid, (job_id, body["position"])))
            queue.remove(job)
            queue.insert(body["position"], job)
            return web.Response(status=204)
        return web.Response(status=405)

    def _firmware(self, request: web.Request, uuid: str) -> web.Response:
        support = self.printers[uuid].get("support") or {}
        query = request.query
        if "hash" not in query and query.get("version") != support.get("latest"):
            return web.json_response({"code": "NOT_FOUND"}, status=404)
        file = copy.deepcopy(self.firmware_file)
        if self.firmware_downloads:
            self.firmware_polls += 1
            if self.firmware_polls == 1:
                file["planned"] = {"id": 31}
            elif self.firmware_polls == 2:
                file["transferring"] = {"progress": 55, "time_remaining": 20}
            else:
                file["path"] = self.firmware_downloads[-1]["path"]
        return web.json_response(file)

    def _apply(self, uuid: str, command: str, kwargs: dict[str, Any]) -> None:
        printer = self.printers[uuid]
        if command == "PAUSE_PRINT":
            printer["connect_state"] = printer["printer_state"] = "PAUSED"
        elif command == "RESUME_PRINT":
            printer["connect_state"] = printer["printer_state"] = "PRINTING"
        elif command == "STOP_PRINT":
            printer["connect_state"] = printer["printer_state"] = "STOPPED"
        elif command == "SET_PRINTER_READY":
            printer["connect_state"] = printer["printer_state"] = "READY"
        elif command == "CANCEL_PRINTER_READY":
            printer["connect_state"] = printer["printer_state"] = "IDLE"
        elif command == "SET_NOZZLE_TEMPERATURE":
            printer["temp"]["target_nozzle"] = kwargs["nozzle_temperature"]
        elif command == "SET_HEATBED_TEMPERATURE":
            printer["temp"]["target_bed"] = kwargs["bed_temperature"]
        elif command == "SET_SPEED":
            printer["speed"] = kwargs["speed"]
        elif command == "SET_FLOW":
            printer["flow"] = kwargs["flow"]
        elif command == "SET_CHAMBER_LED_INTENSITY":
            printer["chamber"]["led_intensity"] = kwargs["chamber.led_intensity"]
        elif command == "SET_CHAMBER_TARGET_TEMP":
            printer["chamber"]["target_temp"] = kwargs["chamber_target_temp"]
        elif command == "DIALOG_ACTION":
            printer["dialog_info"] = None
        elif command == "FLASH":
            version = printer["support"]["latest"]
            printer["firmware"] = version
            printer["support"] = {"current": f"{version}+12000", "latest": version, "state": "supported"}

    # -- camera signalling (Socket.IO v4) ------------------------------------------------

    async def socketio(self, request: web.Request) -> web.WebSocketResponse:
        assert request.query.get("EIO") == "4" and request.query.get("transport") == "websocket"
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.sio_connections += 1
        self.websockets.add(ws)
        try:
            return await self._socketio(ws)
        finally:
            self.websockets.discard(ws)

    async def close_websockets(self) -> None:
        for ws in list(self.websockets):
            await ws.close()

    async def _socketio(self, ws: web.WebSocketResponse) -> web.WebSocketResponse:
        await ws.send_str('0{"sid":"eio","upgrades":[],"pingInterval":25000,"pingTimeout":20000,"maxPayload":1000000}')
        first = await ws.receive()
        assert first.type == WSMsgType.TEXT and first.data.startswith("40"), first
        token = json.loads(first.data[2:] or "{}").get("token")
        await ws.send_str('40{"sid":"sio"}')
        pending: tuple[str, int | None] | None = None
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                text = msg.data
                if text == "3":
                    continue
                assert text.startswith("451-"), text
                rest = text[4:]
                digits = len(rest) - len(rest.lstrip("0123456789"))
                ack = int(rest[:digits]) if digits else None
                args = json.loads(rest[digits:])
                assert args[1] == {"_placeholder": True, "num": 0}
                pending = (args[0], ack)
            elif msg.type == WSMsgType.BINARY and pending is not None:
                event, ack = pending
                pending = None
                await self._camera_event(ws, token, event, ack, msg.data)
        return ws

    async def _emit(self, ws: web.WebSocketResponse, event: str, payload: bytes) -> None:
        await ws.send_str("451-" + json.dumps([event, {"_placeholder": True, "num": 0}]))
        await ws.send_bytes(payload)

    async def _camera_event(
        self, ws: web.WebSocketResponse, token: str | None, event: str, ack: int | None, data: bytes
    ) -> None:
        if event == "client_authentication":
            auth = pb_decode(CLIENT_AUTHENTICATION, data)
            self.camera_auths.append(auth)
            ok = auth.get("client_jwt_token") in self.access_tokens and auth.get("camera_token") == token == "camtoken"
            code = (0 if self.camera_online else 5) if ok else 1
            await ws.send_str(f"43{ack}[{code}]")
            if not ok:
                await ws.send_str('42["error","Invalid client JWT token"]')
            return
        if event == "trigger":
            trigger = pb_decode(CAMERA_TRIGGER, data)
            assert trigger.get("camera_token") == "camtoken"
            self.camera_messages.append(("trigger", trigger))
            if trigger.get("get_status") == 1:
                await self._emit(ws, "status", pb_encode(CAMERA_TO_SERVER, self.camera_state))
            if trigger.get("get_features") == 1:
                features = {"camera_token": "camtoken", "fw_version": "1.4.2", "hw_version": "B3D-2", "features": CAMERA_FEATURE_LIST}
                await self._emit(ws, "features", pb_encode(CAMERA_FEATURES, features))
            if "set_timelapse_enable" in trigger:
                self.camera_state["timelapse"]["enable"] = trigger["set_timelapse_enable"]
            return
        if event == "webrtc":
            message = pb_decode(WEBRTC, data)
            self.webrtc_messages.append(message)
            assert message["camera_token"] == "camtoken" and message["request_id"] == "sio"
            if message["message_type"] == 1:  # REQUEST -> the camera offers
                reply = {"camera_token": "camtoken", "request_id": "sio", "client_type": 1}
                await self._emit(ws, "webrtc", pb_encode(WEBRTC, {**reply, "message_type": 3, "sdp": {"candidate": "v=0 camera-offer"}}))
                await self._emit(ws, "webrtc", pb_encode(WEBRTC, {**reply, "message_type": 4, "sdp": {"candidate": "a=candidate:1 1 udp 1 10.0.0.5 5000 typ host", "mid": "0"}}))
                await self._emit(ws, "webrtc", pb_encode(WEBRTC, {**reply, "request_id": "other", "message_type": 3, "sdp": {"candidate": "not for us"}}))
            return
        if event == "configuration":
            config = pb_decode(SERVER_TO_CAMERA, data)
            assert config.get("camera_token") == "camtoken"
            self.camera_messages.append(("configuration", config))
            control = config.get("control") or {}
            state = self.camera_state
            for key in ("camera_mode", "camera_light", "snapshot_interval", "volume"):
                if key in control:
                    state["control"][key] = control[key]
            if "webrtc_mode" in control:
                state["system"]["webrtc"] = {"mode": control["webrtc_mode"], "status": 1 if control["webrtc_mode"] == 1 else 2}
            if "rtsp_server_mode" in control:
                state["system"]["rtsp_server"]["mode"] = control["rtsp_server_mode"]
                state["system"]["rtsp_server"]["status"] = 1 if control["rtsp_server_mode"] == 2 else 2
            if "video" in config:
                state["video"].update(config["video"])
            if "timelapse_interval" in config:
                state["timelapse"]["interval"] = config["timelapse_interval"]
            if (config.get("system") or {}).get("camera_name"):
                state["system"]["camera_name"] = config["system"]["camera_name"]

    # -- PrusaLink -------------------------------------------------------------------

    async def link_api(self, request: web.Request) -> web.StreamResponse:
        if request.headers.get("X-Api-Key") != API_KEY:
            return web.Response(status=401, text="Unauthorized")
        tail = "/" + request.match_info["tail"]
        self.link_calls.append((request.method, tail))
        if tail == "/api/version":
            return web.json_response({"api": "2.0.0", "server": "2.1.2", "text": "PrusaLink", "hostname": "mini"})
        if tail == "/api/v1/info":
            return web.json_response(
                {"name": "Garage MINI", "hostname": "mini", "serial": "SN-MINI-9", "nozzle_diameter": 0.4, "printer_type": "MINI"}
            )
        if tail == "/api/v1/status":
            return web.json_response(self.link_status)
        if tail == "/api/v1/job" and request.method == "GET":
            if not self.link_status.get("job"):
                return web.Response(status=204)
            return web.json_response(
                {
                    "id": 9,
                    "state": "PRINTING",
                    "progress": 12,
                    "time_remaining": 1200,
                    "time_printing": 300,
                    "file": {"name": "CLIP~1.BGC", "display_name": "clip.bgcode", "path": "/usb", "refs": {"thumbnail": "/thumb/s/usb/CLIP~1.BGC"}},
                }
            )
        if tail.startswith("/api/v1/job/9"):
            if tail.endswith("/pause"):
                self.link_status["printer"]["state"] = "PAUSED"
            return web.Response(status=204)
        if tail == "/api/v1/cameras/snap":
            return web.Response(body=JPEG, content_type="image/jpeg")
        if tail.startswith("/thumb/"):
            return web.Response(body=PNG, content_type="image/png")
        if tail == "/api/v1/storage":
            return web.json_response({"storage_list": [{"name": "usb", "path": "/usb", "type": "USB", "available": True, "read_only": False}]})
        if tail == "/api/v1/files/usb":
            return web.json_response(
                {"name": "usb", "type": "FOLDER", "children": [{"name": "CLIP~1.BGC", "display_name": "clip.bgcode", "type": "PRINT_FILE", "refs": {"icon": "/thumb/s/usb/CLIP~1.BGC"}}]}
            )
        if tail.startswith("/api/v1/files/") and request.method == "POST":
            return web.Response(status=204)
        return web.Response(status=404)
