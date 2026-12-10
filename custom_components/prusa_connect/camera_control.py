"""Settings of Prusa cameras (Buddy3D & co.) through Prusa Connect.

The Connect web app changes camera settings through the camera signalling
server (``CAMERA_SIGNALING_SERVER`` in ``environment.js``): a Socket.IO v4
server reached over a WebSocket. The Socket.IO ``auth`` payload is the camera
token. The client then authenticates with the user's access token
(``client_authentication``, acknowledged with ``0`` = ok, ``5`` = camera
offline). Every message is a protobuf blob sent as a binary attachment:

* ``trigger`` (CameraTrigger): get_status, get_features, get_snapshot, reboot …
* ``configuration`` (ServerToCamera): control (day/night mode, light, snapshot
  interval, volume, RTSP …), video quality, timelapse, camera name
* ``status`` (CameraToServer) and ``features`` (CameraFeatures) come back.

The schemas below were taken from the Connect web app's protobuf encoders.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
import json
import logging
import re
import struct
import time
from typing import Any

import aiohttp

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceInfo

from .api import PrusaConnectClient, PrusaConnectError
from .const import CAMERA_SIGNALING_URL, DOMAIN, MANUFACTURER, USER_AGENT

_LOGGER = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Minimal protobuf codec
# ---------------------------------------------------------------------------

VARINT, STRING, FLOAT, FIXED64, MESSAGE, REPEATED = range(6)  # REPEATED: of messages
Schema = dict[str, tuple[int, int, Any]]


def _varint(value: int) -> bytes:
    value &= (1 << 64) - 1
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _read_varint(data: bytes, pos: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        if pos >= len(data):
            raise ValueError("truncated varint")
        byte = data[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7
        if shift > 70:
            raise ValueError("varint too long")


def pb_encode(schema: Schema, message: dict[str, Any]) -> bytes:
    """Encode ``message`` (fields in field-number order, like protobuf-ts)."""
    out = bytearray()
    fields = sorted(
        ((schema[name], value) for name, value in message.items() if value is not None),
        key=lambda item: item[0][0],
    )
    for (num, kind, sub), value in fields:
        if kind == MESSAGE:
            body = pb_encode(sub, value)
            out += _varint(num << 3 | 2) + _varint(len(body)) + body
        elif kind == REPEATED:
            for item in value:
                body = pb_encode(sub, item)
                out += _varint(num << 3 | 2) + _varint(len(body)) + body
        elif kind == STRING:
            raw = str(value).encode()
            out += _varint(num << 3 | 2) + _varint(len(raw)) + raw
        elif kind == FLOAT:
            out += _varint(num << 3 | 5) + struct.pack("<f", float(value))
        elif kind == FIXED64:
            out += _varint(num << 3 | 1) + struct.pack("<Q", int(value))
        else:
            out += _varint(num << 3) + _varint(int(value))
    return bytes(out)


def pb_decode(schema: Schema, data: bytes) -> dict[str, Any]:
    """Decode ``data``; unknown fields are skipped."""
    by_num = {num: (name, kind, sub) for name, (num, kind, sub) in schema.items()}
    result: dict[str, Any] = {}
    pos = 0
    while pos < len(data):
        key, pos = _read_varint(data, pos)
        num, wire = key >> 3, key & 7
        if wire == 0:
            value, pos = _read_varint(data, pos)
            raw: Any = value
        elif wire == 1:
            raw, pos = data[pos : pos + 8], pos + 8
        elif wire == 2:
            length, pos = _read_varint(data, pos)
            raw, pos = data[pos : pos + length], pos + length
        elif wire == 5:
            raw, pos = data[pos : pos + 4], pos + 4
        else:
            raise ValueError(f"unsupported wire type {wire}")
        if pos > len(data):
            raise ValueError("truncated message")
        field = by_num.get(num)
        if field is None:
            continue
        name, kind, sub = field
        if kind == MESSAGE and wire == 2:
            result[name] = pb_decode(sub, raw)
        elif kind == REPEATED and wire == 2:
            result.setdefault(name, []).append(pb_decode(sub, raw))
        elif kind == STRING and wire == 2:
            result[name] = raw.decode(errors="replace")
        elif kind == FLOAT and wire == 5:
            result[name] = round(struct.unpack("<f", raw)[0], 2)
        elif kind == FIXED64 and wire == 1:
            result[name] = struct.unpack("<Q", raw)[0]
        elif kind == VARINT and wire == 0:
            result[name] = raw
    return result


# Enum values (protobuf enums of the camera protocol).
ENABLE, DISABLE = 1, 2
CAMERA_MODES = {"auto": 1, "day": 2, "night": 3}
# Pan & tilt (cameras with the RotationX/RotationZ features): direction enum and the
# step sizes the Connect web app offers (degrees; the camera takes whole degrees).
PAN_TILT_DIRECTIONS = {"left": 1, "right": 2, "up": 3, "down": 4}
PAN_TILT_STEPS = (1, 5, 10, 15, 20, 25, 30, 45, 60, 75, 90)
PAN_TILT_DEFAULT_STEP = 30
VIDEO_QUALITIES = {"sd": 1, "hd": 2, "fhd": 3}
RTSP_ON, RTSP_OFF = 2, 3
WEBRTC_ON, WEBRTC_OFF = 1, 2
STREAM_MODES = ["off", "rtsp", "webrtc"]
WEBRTC_REQUEST, WEBRTC_ANSWER, WEBRTC_OFFER, WEBRTC_CANDIDATE = 1, 2, 3, 4
WEBRTC_CLIENT = 2
AUTH_OK, AUTH_CAMERA_OFFLINE = 0, 5

_V, _S, _F, _M = VARINT, STRING, FLOAT, MESSAGE

CONTROL_OUT: Schema = {
    "rotation": (1, _M, {"direction": (1, _V, None), "angle": (2, _V, None)}),
    "camera_light": (2, _V, None),
    "camera_flash": (3, _M, {"enable": (1, _V, None), "interval": (2, _V, None)}),
    "camera_mode": (4, _V, None),
    "snapshot_interval": (5, _V, None),
    "volume": (7, _V, None),
    "led": (8, _V, None),
    "ftp_server": (9, _V, None),
    "printing_job_name": (10, _S, None),
    "rtsp_server_mode": (11, _V, None),
    "webrtc_mode": (12, _V, None),
}

SERVER_TO_CAMERA: Schema = {
    "timelapse_interval": (2, _V, None),
    "control": (3, _M, CONTROL_OUT),
    "system": (4, _M, {"camera_name": (1, _S, None), "timezone": (2, _S, None)}),
    "camera_token": (6, _S, None),
    "request_id": (7, _S, None),
    "video": (8, _M, {"quality": (1, _V, None)}),
    "timelapse": (9, _M, {"interval": (1, _V, None), "video_fps": (2, _F, None)}),
}

CAMERA_TRIGGER: Schema = {
    "get_status": (1, _V, None),
    "get_features": (2, _V, None),
    "get_snapshot": (3, _V, None),
    "set_snapshot_enable": (4, _V, None),
    "set_timelapse_enable": (5, _V, None),
    "start_device_reboot": (9, _V, None),
    "start_rtsp_server": (10, _V, None),
    "camera_token": (11, _S, None),
    "request_id": (13, _S, None),
}

CLIENT_AUTHENTICATION: Schema = {
    "camera_token": (1, _S, None),
    "client_type": (2, _S, None),
    "client_jwt_token": (3, _S, None),
}

CAMERA_FEATURES: Schema = {
    "camera_token": (2, _S, None),
    "fw_version": (3, _S, None),
    "hw_version": (4, _S, None),
    "protobuf_schema_version": (5, _S, None),
    "features": (6, _S, None),
    "fingerprint": (7, _S, None),
}

CLIENT_TRIGGER: Schema = {
    "camera_token": (1, _S, None),
    "request_id": (2, _S, None),
    "timelapse_video_process": (3, _V, None),
    "upgrade_process": (5, _V, None),
    "error_code": (6, _V, None),
}

_ICE_ENDPOINT: Schema = {
    "scheme_type": (1, _V, None),  # 1 STUN, 2 TURN
    "address": (2, _S, None),
    "port": (3, _V, None),
    "transport_protocol": (4, _V, None),  # 1 UDP, 2 TCP, 3 TLS
}

WEBRTC: Schema = {
    "camera_token": (1, _S, None),
    "request_id": (2, _S, None),
    "fingerprint": (3, _S, None),
    "sdp": (4, _M, {"candidate": (1, _S, None), "mid": (2, _S, None)}),
    "message_type": (5, _V, None),
    "webrtc_stream_status": (6, _V, None),
    "client_type": (7, _V, None),
    "ice_configuration": (
        8,
        _M,
        {
            "ice_servers": (
                1,
                REPEATED,
                {
                    "endpoints": (1, REPEATED, _ICE_ENDPOINT),
                    "username": (2, _S, None),
                    "credential": (3, _S, None),
                },
            ),
            "ice_transport_policy": (2, _V, None),  # 1 all, 2 relay
            "ttl": (3, _V, None),
        },
    ),
}

_ICE_URL = re.compile(r"^(stun|turn|turns):([^:?]+)(?::(\d+))?(?:\?transport=(udp|tcp|tls))?$")


def ice_endpoint(url: str) -> dict[str, Any]:
    """``turn:host:port?transport=udp`` -> protobuf endpoint (web app: wr)."""
    match = _ICE_URL.match(url)
    if not match:
        return {"address": url}
    scheme, host, port, transport = match.groups()
    endpoint: dict[str, Any] = {"scheme_type": 1 if scheme == "stun" else 2, "address": host}
    if port:
        endpoint["port"] = int(port)
    if transport == "udp":
        endpoint["transport_protocol"] = 1
    elif transport == "tcp":
        endpoint["transport_protocol"] = 2
    elif transport == "tls" or scheme == "turns":
        endpoint["transport_protocol"] = 3
    return endpoint


def trim_ice_servers(servers: list[dict[str, Any]], max_stun_urls: int = 2) -> list[dict[str, Any]]:
    """All TURN servers plus at most two STUN URLs (web app: Dr)."""
    turn, stun = [], []
    for server in servers:
        urls = server.get("urls")
        urls = urls if isinstance(urls, list) else [urls]
        (turn if any(str(u).startswith(("turn:", "turns:")) for u in urls) else stun).append(server)
    result, count = list(turn), 0
    for server in stun:
        if count >= max_stun_urls:
            break
        urls = server.get("urls")
        urls = urls if isinstance(urls, list) else [urls]
        take = urls[: max_stun_urls - count]
        result.append({**server, "urls": take})
        count += len(take)
    return result


_RESOLUTION: Schema = {"width": (1, _V, None), "height": (2, _V, None)}

CAMERA_TO_SERVER: Schema = {
    "image": (
        1,
        _M,
        {
            "current_resolution": (1, _M, _RESOLUTION),
            "quality": (3, _V, None),
            "rotation": (4, _V, None),
        },
    ),
    "timelapse": (
        2,
        _M,
        {
            "enable": (1, _V, None),
            "interval": (2, _V, None),
            "file_count": (3, _V, None),
            "project_name": (4, _S, None),
            "video_make_status": (5, _V, None),
            "video_fps": (6, _F, None),
            "video_file_count": (7, _V, None),
        },
    ),
    "control": (
        3,
        _M,
        {
            "camera_light": (1, _V, None),
            "camera_flash": (2, _M, {"enable": (1, _V, None), "interval": (2, _V, None)}),
            "camera_mode": (3, _V, None),
            "snapshot_interval": (4, _V, None),
            "snapshot_enable": (5, _V, None),
            "volume": (6, _V, None),
        },
    ),
    "network": (
        4,
        _M,
        {
            "wifi": (
                1,
                _M,
                {
                    "ssid": (1, _S, None),
                    "mac": (2, _S, None),
                    "ipv4": (3, _S, None),
                    "ipv6": (4, _S, None),
                    "signal_quality": (5, _V, None),
                },
            ),
            "ethernet": (
                2,
                _M,
                {"mac": (1, _S, None), "ipv4": (2, _S, None), "ipv6": (3, _S, None)},
            ),
        },
    ),
    "system": (
        5,
        _M,
        {
            "fw_version": (1, _S, None),
            "hw_version": (2, _S, None),
            "camera_name": (3, _S, None),
            "sd_card": (
                4,
                _M,
                {
                    "detected": (1, _V, None),
                    "size": (2, _V, None),
                    "free": (3, _V, None),
                    "used": (4, _V, None),
                    "status": (5, _S, None),
                },
            ),
            "rtsp_server": (
                6,
                _M,
                {"mode": (1, _V, None), "status": (2, _V, None), "url": (3, _S, None)},
            ),
            "error": (8, _M, {"error_code": (1, _V, None)}),
            "webrtc": (11, _M, {"mode": (1, _V, None), "status": (2, _V, None)}),
        },
    ),
    "sensors": (6, _M, {"temperature": (1, _F, None), "humidity": (2, _V, None)}),
    "timestamp": (7, FIXED64, None),
    "camera_token": (8, _S, None),
    "camera_status": (
        9,
        _M,
        {"mcu_temperature": (1, _F, None), "uptime_raw": (2, _V, None)},
    ),
    "request_id": (10, _S, None),
    "video": (11, _M, {"quality": (1, _V, None)}),
}

CAMERA_ERRORS = {
    1: "SD card missing",
    2: "SD card full",
    3: "SD card is read-only",
    4: "Timelapse needs an SD card",
    5: "Camera is overheating",
    6: "RTSP server failed to start",
    7: "WebRTC failed to start",
}


def parse_features(value: Any) -> set[str]:
    """Camera feature flags: a list, a JSON list or a comma separated string."""
    if isinstance(value, (list, tuple, set)):
        return {str(v).strip() for v in value if str(v).strip()}
    if not isinstance(value, str) or not value.strip():
        return set()
    text = value.strip()
    if text.startswith("["):
        with contextlib.suppress(ValueError):
            return parse_features(json.loads(text))
    return {part.strip() for part in text.split(",") if part.strip()}


def _merge(target: dict[str, Any], update: dict[str, Any]) -> dict[str, Any]:
    for key, value in update.items():
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            _merge(target[key], value)
        else:
            target[key] = value
    return target


# ---------------------------------------------------------------------------
# Socket.IO v4 (Engine.IO v4, WebSocket transport only)
# ---------------------------------------------------------------------------


def _placeholders(value: Any, attachments: list[bytes]) -> Any:
    if isinstance(value, dict):
        if value.get("_placeholder") is True and isinstance(value.get("num"), int):
            num = value["num"]
            return attachments[num] if num < len(attachments) else None
        return {k: _placeholders(v, attachments) for k, v in value.items()}
    if isinstance(value, list):
        return [_placeholders(v, attachments) for v in value]
    return value


def _as_bytes(value: Any) -> bytes | None:
    """Binary payloads may also arrive as a Buffer-like JSON object or list."""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, dict) and isinstance(value.get("data"), list):
        value = value["data"]
    if isinstance(value, list) and all(isinstance(v, int) for v in value):
        return bytes(v & 0xFF for v in value)
    return None


class SocketIOError(Exception):
    """The signalling connection failed."""


class SocketIOConnection:
    """A tiny Socket.IO client: binary events, acks, server pings."""

    def __init__(
        self, ws: aiohttp.ClientWebSocketResponse, ping_timeout: float
    ) -> None:
        self._ws = ws
        self._ping_timeout = ping_timeout
        self._send_lock = asyncio.Lock()
        self._next_id = 0
        self._acks: dict[int, asyncio.Future[list[Any]]] = {}
        self.sid: str | None = None

    @classmethod
    async def connect(
        cls, session: aiohttp.ClientSession, base_url: str, auth: dict[str, Any]
    ) -> SocketIOConnection:
        url = f"{base_url}/socket.io/?EIO=4&transport=websocket"
        try:
            ws = await session.ws_connect(
                url,
                headers={"User-Agent": USER_AGENT},
                timeout=aiohttp.ClientWSTimeout(ws_close=10),
                heartbeat=None,
                autoping=True,
            )
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise SocketIOError(f"Cannot reach the camera service: {err}") from err
        try:
            opened = await ws.receive(timeout=15)
            if opened.type != aiohttp.WSMsgType.TEXT or not opened.data.startswith("0"):
                raise SocketIOError(f"Unexpected handshake {opened.type}")
            info = json.loads(opened.data[1:] or "{}")
            conn = cls(
                ws,
                (info.get("pingInterval", 25000) + info.get("pingTimeout", 20000)) / 1000,
            )
            await ws.send_str("40" + json.dumps(auth))
            while True:
                msg = await ws.receive(timeout=15)
                if msg.type != aiohttp.WSMsgType.TEXT:
                    raise SocketIOError(f"Connection closed during handshake ({msg.type})")
                if msg.data == "2":
                    await ws.send_str("3")
                elif msg.data.startswith("40"):
                    with contextlib.suppress(ValueError, AttributeError):
                        conn.sid = json.loads(msg.data[2:] or "{}").get("sid")
                    return conn
                elif msg.data.startswith("44"):
                    raise SocketIOError(f"Camera service refused the connection: {msg.data[2:]}")
        except (asyncio.TimeoutError, ValueError) as err:
            await ws.close()
            raise SocketIOError(f"Camera service handshake failed: {err}") from err
        except BaseException:
            await ws.close()
            raise

    async def close(self) -> None:
        for fut in self._acks.values():
            if not fut.done():
                fut.set_exception(SocketIOError("Connection closed"))
        self._acks.clear()
        if not self._ws.closed:
            with contextlib.suppress(Exception):
                await self._ws.close()

    async def emit(self, event: str, payload: bytes, *, ack: bool = False) -> list[Any] | None:
        """Emit ``event`` with one binary attachment; optionally await the ack."""
        ack_id: int | None = None
        fut: asyncio.Future[list[Any]] | None = None
        if ack:
            ack_id = self._next_id
            self._next_id += 1
            fut = asyncio.get_running_loop().create_future()
            self._acks[ack_id] = fut
        header = "451-" + ("" if ack_id is None else str(ack_id))
        text = header + json.dumps([event, {"_placeholder": True, "num": 0}])
        try:
            async with self._send_lock:
                await self._ws.send_str(text)
                await self._ws.send_bytes(payload)
        except (aiohttp.ClientError, ConnectionError, RuntimeError) as err:
            if ack_id is not None:
                self._acks.pop(ack_id, None)
            raise SocketIOError(f"Sending {event} failed: {err}") from err
        if fut is None:
            return None
        try:
            return await asyncio.wait_for(fut, timeout=10)
        except asyncio.TimeoutError as err:
            raise SocketIOError(f"No answer to {event}") from err
        finally:
            self._acks.pop(ack_id, None)

    async def events(self):  # noqa: ANN201 - async generator
        """Yield ``(event, args)`` until the connection ends."""
        pending: tuple[str, int | None, Any, int] | None = None
        attachments: list[bytes] = []
        while True:
            try:
                msg = await self._ws.receive(timeout=self._ping_timeout)
            except asyncio.TimeoutError as err:
                raise SocketIOError("Camera service stopped answering") from err
            if msg.type == aiohttp.WSMsgType.BINARY:
                if pending is None:
                    continue
                attachments.append(msg.data)
                if len(attachments) >= pending[3]:
                    kind, ack_id, data, _count = pending
                    pending = None
                    data = _placeholders(data, attachments)
                    attachments = []
                    event = self._dispatch(kind, ack_id, data)
                    if event is not None:
                        yield event
                continue
            if msg.type != aiohttp.WSMsgType.TEXT:
                raise SocketIOError(f"Connection closed ({msg.type})")
            text: str = msg.data
            if text == "2":
                async with self._send_lock:
                    await self._ws.send_str("3")
                continue
            if text == "1":
                raise SocketIOError("Camera service closed the connection")
            if not text.startswith("4") or len(text) < 2:
                continue
            kind, ack_id, data, count = self._parse(text[1:])
            if kind == "1":
                raise SocketIOError("Disconnected by the camera service")
            if count:
                pending, attachments = (kind, ack_id, data, count), []
                continue
            event = self._dispatch(kind, ack_id, data)
            if event is not None:
                yield event

    @staticmethod
    def _parse(packet: str) -> tuple[str, int | None, Any, int]:
        kind, pos, count = packet[0], 1, 0
        if kind in "56":
            dash = packet.index("-", pos)
            count = int(packet[pos:dash])
            pos = dash + 1
        if pos < len(packet) and packet[pos] == "/":
            comma = packet.find(",", pos)
            pos = len(packet) if comma < 0 else comma + 1
        start = pos
        while pos < len(packet) and packet[pos].isdigit():
            pos += 1
        ack_id = int(packet[start:pos]) if pos > start else None
        try:
            data = json.loads(packet[pos:]) if packet[pos:] else None
        except ValueError:
            data = None
        return kind, ack_id, data, count

    def _dispatch(self, kind: str, ack_id: int | None, data: Any) -> tuple[str, list[Any]] | None:
        if kind in "36":  # (binary) ack
            fut = self._acks.get(ack_id) if ack_id is not None else None
            if fut is not None and not fut.done():
                fut.set_result(data if isinstance(data, list) else [data])
            return None
        if kind in "25" and isinstance(data, list) and data and isinstance(data[0], str):
            return data[0], data[1:]
        return None


# ---------------------------------------------------------------------------
# Per-camera controller
# ---------------------------------------------------------------------------

STATUS_INTERVAL = 60
RETRY_MIN, RETRY_MAX = 10, 600


class CameraController:
    """Keeps a signalling connection to one camera; exposes status + setters."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: PrusaConnectClient,
        printer_id: str,
        camera: dict[str, Any],
    ) -> None:
        self.hass = hass
        self._client = client
        self.printer_id = printer_id
        self.camera_id = str(camera.get("id"))
        self.camera: dict[str, Any] = camera
        self.status: dict[str, Any] = {}
        self.info: dict[str, Any] = {}
        self.features: set[str] = parse_features(camera.get("features"))
        self.connected = False
        self.camera_online = False
        self.last_error: str | None = None
        self._conn: SocketIOConnection | None = None
        self._task: asyncio.Task[None] | None = None
        self._listeners: list[CALLBACK_TYPE] = []
        self._status_event = asyncio.Event()
        self._webrtc_handler: Callable[[dict[str, Any]], None] | None = None
        self._entry_id: str | None = None
        self.pan_tilt_step = PAN_TILT_DEFAULT_STEP

    # -- public state -------------------------------------------------------

    @property
    def token(self) -> str:
        return str(self.camera.get("token") or "")

    @property
    def name(self) -> str:
        return (
            (self.status.get("system") or {}).get("camera_name")
            or self.camera.get("name")
            or "Prusa camera"
        )

    @property
    def available(self) -> bool:
        return self.connected and self.camera_online and bool(self.status)

    def has(self, feature: str) -> bool:
        return feature in self.features

    def value(self, *path: str) -> Any:
        node: Any = self.status
        for key in path:
            if not isinstance(node, dict):
                return None
            node = node.get(key)
        return node

    @property
    def has_webrtc(self) -> bool:
        return self.has("WebRtc") or isinstance(self.value("system", "webrtc"), dict)

    @property
    def stream_mode(self) -> str | None:
        if not self.status:
            return None
        if self.value("system", "webrtc", "mode") == WEBRTC_ON:
            return "webrtc"
        if self.value("system", "rtsp_server", "mode") == RTSP_ON:
            return "rtsp"
        return "off"

    @property
    def rtsp_url(self) -> str | None:
        rtsp = self.value("system", "rtsp_server") or {}
        url = rtsp.get("url")
        if rtsp.get("mode") == RTSP_ON and isinstance(url, str) and url.startswith("rtsp"):
            return url
        return None

    @property
    def device_info(self) -> DeviceInfo:
        system = self.status.get("system") or {}
        info = DeviceInfo(
            identifiers={(DOMAIN, f"camera_{self.camera_id}")},
            name=self.camera.get("name") or "Prusa camera",
            manufacturer=MANUFACTURER,
            model="Prusa camera",
            via_device=(DOMAIN, self.printer_id),
        )
        if sw := system.get("fw_version") or self.info.get("fw_version"):
            info["sw_version"] = sw
        if hw := system.get("hw_version") or self.info.get("hw_version"):
            info["hw_version"] = hw
        return info

    @callback
    def async_add_listener(self, update: CALLBACK_TYPE) -> CALLBACK_TYPE:
        self._listeners.append(update)

        @callback
        def remove() -> None:
            with contextlib.suppress(ValueError):
                self._listeners.remove(update)

        return remove

    @callback
    def _notify(self) -> None:
        for update in list(self._listeners):
            update()

    # -- lifecycle ----------------------------------------------------------

    @callback
    def start(self, entry: ConfigEntry) -> None:
        self._entry_id = entry.entry_id
        if self._task is None:
            self._task = entry.async_create_background_task(
                self.hass, self._run(), f"{DOMAIN} camera {self.camera_id}"
            )

    async def async_stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if self._conn is not None:
            await self._conn.close()
            self._conn = None
        self.connected = False

    @callback
    def update_camera(self, camera: dict[str, Any]) -> None:
        self.camera = camera
        if not self.info:
            self.features |= parse_features(camera.get("features"))

    async def _run(self) -> None:
        delay = RETRY_MIN
        while True:
            started = time.monotonic()
            try:
                await self._session()
            except asyncio.CancelledError:
                raise
            except (SocketIOError, PrusaConnectError) as err:
                self.last_error = str(err)
                _LOGGER.debug("Camera %s: %s", self.camera_id, err)
            except Exception:  # noqa: BLE001 - keep the loop alive
                _LOGGER.exception("Camera %s connection crashed", self.camera_id)
            finally:
                if self._conn is not None:
                    await self._conn.close()
                    self._conn = None
                if self.connected:
                    self.connected = False
                    self._notify()
            if time.monotonic() - started > 300:
                delay = RETRY_MIN
            await asyncio.sleep(delay)
            delay = min(delay * 2, RETRY_MAX)

    async def _session(self) -> None:
        if not self.token:
            raise SocketIOError("Camera has no token")
        session = async_get_clientsession(self.hass)
        conn = await SocketIOConnection.connect(
            session, CAMERA_SIGNALING_URL, {"token": self.token}
        )
        self._conn = conn
        events = conn.events()
        reader = asyncio.ensure_future(self._read(events))
        try:
            await self._authenticate(conn)
            self.connected = True
            self.last_error = None
            self._notify()
            if self.camera_online:
                await self._request_all()
            while not reader.done():
                done, _ = await asyncio.wait({reader}, timeout=STATUS_INTERVAL)
                if not done and self.camera_online:
                    await self._trigger("get_status")
            reader.result()
        finally:
            if not reader.done():
                reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await reader  # also retrieves a failed reader's exception
            with contextlib.suppress(Exception):
                await events.aclose()

    async def _authenticate(self, conn: SocketIOConnection) -> None:
        access_token = await self._client.async_get_access_token()
        payload = pb_encode(
            CLIENT_AUTHENTICATION,
            {
                "camera_token": self.token,
                "client_type": "client",
                "client_jwt_token": access_token,
            },
        )
        answer = await conn.emit("client_authentication", payload, ack=True)
        code = answer[0] if answer else None
        if code == AUTH_CAMERA_OFFLINE:
            self.camera_online = False
        elif code in (AUTH_OK, None, True):
            self.camera_online = True
        else:
            raise SocketIOError(f"Camera service rejected the login (code {code})")

    async def _read(self, events) -> None:  # noqa: ANN001
        async for event, args in events:
            data = args[0] if args else None
            try:
                await self._handle(event, data)
            except ValueError as err:
                _LOGGER.debug("Camera %s: cannot decode %s: %s", self.camera_id, event, err)

    async def _handle(self, event: str, data: Any) -> None:
        raw = _as_bytes(data)
        if event == "status" and raw is not None:
            status = pb_decode(CAMERA_TO_SERVER, raw)
            _LOGGER.debug("Camera %s status: %s", self.camera_id, status)
            _merge(self.status, status)
            self.camera_online = True
            self._status_event.set()
            self._status_event = asyncio.Event()
            self._update_device()
            self._notify()
        elif event == "features" and raw is not None:
            self.info = pb_decode(CAMERA_FEATURES, raw)
            _LOGGER.debug("Camera %s features: %s", self.camera_id, self.info)
            features = parse_features(self.info.get("features"))
            if features:
                self.features = features
            self._update_device()
            self._notify()
        elif event == "camera_ready":
            self.camera_online = True
            self._notify()
            await self._request_all()
        elif event == "camera_disconnected":
            self.camera_online = False
            self._notify()
        elif event == "client_trigger" and raw is not None:
            trigger = pb_decode(CLIENT_TRIGGER, raw)
            error = trigger.get("error_code")
            if error:
                self.last_error = CAMERA_ERRORS.get(error, f"Camera error {error}")
                _LOGGER.warning("Camera %s: %s", self.name, self.last_error)
                self._notify()
        elif event == "webrtc" and raw is not None:
            message = pb_decode(WEBRTC, raw)
            handler = self._webrtc_handler
            sid = self._conn.sid if self._conn else None
            if handler is not None and (not sid or message.get("request_id") in (None, sid)):
                handler(message)
        elif event == "error":
            self.last_error = str(data)
            _LOGGER.debug("Camera %s service error: %s", self.camera_id, data)

    @callback
    def _update_device(self) -> None:
        if self._entry_id is None:
            return
        registry = dr.async_get(self.hass)
        identifier = (DOMAIN, f"camera_{self.camera_id}")
        device = next(
            (
                d
                for d in dr.async_entries_for_config_entry(registry, self._entry_id)
                if identifier in d.identifiers
            ),
            None,
        )
        if device is None:
            return
        system = self.status.get("system") or {}
        sw = system.get("fw_version") or self.info.get("fw_version")
        hw = system.get("hw_version") or self.info.get("hw_version")
        changes = {}
        if sw and device.sw_version != sw:
            changes["sw_version"] = sw
        if hw and device.hw_version != hw:
            changes["hw_version"] = hw
        if changes:
            registry.async_update_device(device.id, **changes)

    # -- requests -----------------------------------------------------------

    async def _request_all(self) -> None:
        await self._trigger("get_status")
        await self._trigger("get_features")

    def _require(self) -> SocketIOConnection:
        if self._conn is None or not self.connected:
            raise HomeAssistantError(
                f"{self.name} is not connected to Prusa Connect"
                + (f" ({self.last_error})" if self.last_error else "")
            )
        if not self.camera_online:
            raise HomeAssistantError(f"{self.name} is offline")
        return self._conn

    async def _trigger(self, name: str, value: int = ENABLE) -> None:
        conn = self._conn
        if conn is None:
            return
        payload = pb_encode(CAMERA_TRIGGER, {"camera_token": self.token, name: value})
        await conn.emit("trigger", payload)

    async def _send(self, event: str, schema: Schema, message: dict[str, Any]) -> None:
        conn = self._require()
        try:
            await conn.emit(event, pb_encode(schema, {**message, "camera_token": self.token}))
        except SocketIOError as err:
            raise HomeAssistantError(f"Could not reach {self.name}: {err}") from err
        self.hass.async_create_background_task(self._refresh_soon(), "prusa camera status")

    async def _refresh_soon(self) -> None:
        await asyncio.sleep(2)
        with contextlib.suppress(SocketIOError, HomeAssistantError):
            await self._trigger("get_status")

    async def _configure(self, **message: Any) -> None:
        await self._send("configuration", SERVER_TO_CAMERA, message)

    async def _control(self, **control: Any) -> None:
        # The web app always sends an empty ``system`` message with ``control``.
        await self._configure(system={}, control=control)

    def _optimistic(self, update: dict[str, Any]) -> None:
        _merge(self.status, update)
        self._notify()

    async def async_set_mode(self, mode: str) -> None:
        await self._control(camera_mode=CAMERA_MODES[mode])
        self._optimistic({"control": {"camera_mode": CAMERA_MODES[mode]}})

    async def async_set_light(self, on: bool) -> None:
        await self._control(camera_light=ENABLE if on else DISABLE)
        self._optimistic({"control": {"camera_light": ENABLE if on else DISABLE}})

    async def async_set_snapshot_interval(self, seconds: int) -> None:
        await self._control(snapshot_interval=int(seconds))
        self._optimistic({"control": {"snapshot_interval": int(seconds)}})

    async def async_set_volume(self, volume: int) -> None:
        await self._control(volume=int(volume))
        self._optimistic({"control": {"volume": int(volume)}})

    async def async_set_video_quality(self, quality: str) -> None:
        await self._configure(system={}, video={"quality": VIDEO_QUALITIES[quality]})
        self._optimistic({"video": {"quality": VIDEO_QUALITIES[quality]}})

    async def async_set_stream_mode(self, mode: str) -> None:
        """off / rtsp / webrtc (the camera runs one stream at a time, like the web app)."""
        if mode not in STREAM_MODES:
            raise HomeAssistantError(f"Unknown stream mode {mode}")
        current = self.stream_mode
        control: dict[str, Any] = {}
        if mode == "rtsp":
            control["rtsp_server_mode"] = RTSP_ON
            if current == "webrtc":
                control["webrtc_mode"] = WEBRTC_OFF
        elif mode == "webrtc":
            control["webrtc_mode"] = WEBRTC_ON
            if current == "rtsp":
                control["rtsp_server_mode"] = RTSP_OFF
        else:
            if current == "rtsp":
                control["rtsp_server_mode"] = RTSP_OFF
            if current == "webrtc":
                control["webrtc_mode"] = WEBRTC_OFF
        if not control:
            return
        await self._control(**control)
        update: dict[str, Any] = {}
        if "rtsp_server_mode" in control:
            update["rtsp_server"] = {"mode": control["rtsp_server_mode"]}
        if "webrtc_mode" in control:
            update["webrtc"] = {"mode": control["webrtc_mode"]}
        self._optimistic({"system": update})

    async def async_set_rtsp(self, on: bool) -> None:
        await self.async_set_stream_mode("rtsp" if on else "off")

    # -- live view (WebRTC through the signalling server, like the web app) ----

    async def async_start_webrtc(
        self, handler: Callable[[dict[str, Any]], None]
    ) -> dict[str, Any]:
        """Ask the camera for a WebRTC offer; returns the browser's RTCConfiguration.

        The camera sends the offer (``handler`` gets ``{"type": "offer", "sdp": ...}``)
        and ICE candidates; the browser answers through :meth:`async_send_webrtc`.
        """
        conn = self._require()
        if not self.has_webrtc:
            raise HomeAssistantError(f"{self.name} does not support live video (WebRTC)")
        if self.stream_mode != "webrtc":
            await self.async_set_stream_mode("webrtc")
            # Give the camera time to start its WebRTC service.
            for _ in range(10):
                event = self._status_event
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(event.wait(), timeout=1.5)
                if self.value("system", "webrtc", "status") == ENABLE:
                    break
                await self._trigger("get_status")
        config = await self._client.get_camera_webrtc_config()
        servers = trim_ice_servers(config.get("iceServers") or [])
        rtc_config = {**config, "iceServers": servers}
        ice = {
            "ice_servers": [
                {
                    "endpoints": [
                        ice_endpoint(str(u))
                        for u in (srv["urls"] if isinstance(srv.get("urls"), list) else [srv.get("urls")])
                        if u
                    ],
                    "username": srv.get("username"),
                    "credential": srv.get("credential"),
                }
                for srv in servers
            ],
            "ice_transport_policy": 2 if config.get("iceTransportPolicy") == "relay" else 1,
            "ttl": int(config.get("_ttl") or 0) or None,
        }
        rtc_config.pop("_ttl", None)

        @callback
        def _on_message(message: dict[str, Any]) -> None:
            sdp = message.get("sdp") or {}
            kind = message.get("message_type")
            if kind == WEBRTC_OFFER and sdp.get("candidate"):
                handler({"type": "offer", "sdp": sdp["candidate"]})
            elif kind == WEBRTC_CANDIDATE and sdp.get("candidate"):
                candidate = sdp["candidate"]
                handler(
                    {
                        "type": "candidate",
                        "candidate": candidate[2:] if candidate.startswith("a=") else candidate,
                        "mid": sdp.get("mid") or "0",
                    }
                )

        self._webrtc_handler = _on_message
        await self._send_webrtc(conn, WEBRTC_REQUEST, ice_configuration=ice)
        return rtc_config

    @callback
    def stop_webrtc(self, handler_owner: Any = None) -> None:
        self._webrtc_handler = None

    async def async_send_webrtc(
        self, kind: str, sdp: str | None = None, candidate: str | None = None, mid: str | None = None
    ) -> None:
        conn = self._require()
        if kind == "answer" and sdp:
            await self._send_webrtc(conn, WEBRTC_ANSWER, sdp={"candidate": sdp})
        elif kind == "candidate" and candidate:
            value = candidate if candidate.startswith("a=") else f"a={candidate}"
            await self._send_webrtc(conn, WEBRTC_CANDIDATE, sdp={"candidate": value, "mid": mid or "0"})

    async def _send_webrtc(self, conn: SocketIOConnection, kind: int, **fields: Any) -> None:
        sid = conn.sid or "home-assistant"
        message = {
            "camera_token": self.token,
            "request_id": sid,
            "fingerprint": sid,
            "message_type": kind,
            "client_type": WEBRTC_CLIENT,
            **fields,
        }
        try:
            await conn.emit("webrtc", pb_encode(WEBRTC, message))
        except SocketIOError as err:
            raise HomeAssistantError(f"Could not reach {self.name}: {err}") from err

    async def async_set_timelapse(self, on: bool, job_name: str | None = None) -> None:
        self._require()
        await self._send(
            "trigger", CAMERA_TRIGGER, {"set_timelapse_enable": ENABLE if on else DISABLE}
        )
        if on:
            await self._control(printing_job_name=job_name or "unknown_timelapse")
        self._optimistic({"timelapse": {"enable": ENABLE if on else DISABLE}})

    async def async_set_timelapse_interval(self, seconds: int) -> None:
        await self._configure(system={}, timelapse_interval=int(seconds))
        self._optimistic({"timelapse": {"interval": int(seconds)}})

    @property
    def has_pan_tilt(self) -> bool:
        return self.has("RotationX") or self.has("RotationZ")

    def set_pan_tilt_step(self, degrees: int) -> None:
        self.pan_tilt_step = int(degrees)
        self._notify()

    async def async_move(self, direction: str, degrees: int | None = None) -> None:
        """Pan (left/right) or tilt (up/down) the camera by ``degrees``."""
        if direction not in PAN_TILT_DIRECTIONS:
            raise HomeAssistantError(f"Unknown direction {direction}")
        angle = int(degrees if degrees is not None else self.pan_tilt_step)
        await self._control(rotation={"direction": PAN_TILT_DIRECTIONS[direction], "angle": angle})

    async def async_set_name(self, name: str) -> None:
        await self._configure(system={"camera_name": name})
        self._optimistic({"system": {"camera_name": name}})

    async def async_reboot(self) -> None:
        self._require()
        await self._send("trigger", CAMERA_TRIGGER, {"start_device_reboot": ENABLE})

    async def async_take_snapshot(self) -> None:
        self._require()
        await self._send("trigger", CAMERA_TRIGGER, {"get_snapshot": ENABLE})


class CameraControlManager:
    """Creates one controller per Prusa camera of the entry's printers."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: PrusaConnectClient) -> None:
        self.hass = hass
        self.entry = entry
        self.client = client
        self.controllers: dict[str, CameraController] = {}
        self._listeners: list[CALLBACK_TYPE] = []

    @callback
    def async_add_listener(self, update: CALLBACK_TYPE) -> CALLBACK_TYPE:
        self._listeners.append(update)

        @callback
        def remove() -> None:
            with contextlib.suppress(ValueError):
                self._listeners.remove(update)

        return remove

    @callback
    def sync(self, printer_id: str, cameras: list[dict[str, Any]]) -> None:
        """Start controllers for (new) cameras that support remote settings."""
        added = False
        for camera in cameras:
            if camera.get("id") is None or not camera.get("token"):
                continue
            camera_id = str(camera["id"])
            controller = self.controllers.get(camera_id)
            if controller is not None:
                controller.update_camera(camera)
                continue
            if "SocketCom" not in parse_features(camera.get("features")):
                continue
            controller = CameraController(self.hass, self.client, printer_id, camera)
            controller.async_add_listener(self._notify)
            self.controllers[camera_id] = controller
            controller.start(self.entry)
            added = True
        if added:
            self._notify()

    def for_printer(self, printer_id: str) -> list[CameraController]:
        return [c for c in self.controllers.values() if c.printer_id == printer_id]

    def get(self, camera_id: str) -> CameraController | None:
        return self.controllers.get(str(camera_id))

    @callback
    def _notify(self) -> None:
        for update in list(self._listeners):
            update()

    async def async_stop(self) -> None:
        await asyncio.gather(*(c.async_stop() for c in self.controllers.values()))


@callback
def async_setup_camera_entities(
    entry: ConfigEntry,
    async_add_entities: Callable[[list[Any]], None],
    factory: Callable[[CameraController], list[Any]],
) -> None:
    """Add a platform's camera-setting entities once a camera's features are known."""
    manager: CameraControlManager | None = getattr(entry.runtime_data, "cameras", None)
    if manager is None:
        return
    done: set[str] = set()

    @callback
    def _check() -> None:
        new: list[Any] = []
        for controller in list(manager.controllers.values()):
            if not controller.features:
                continue
            for entity in factory(controller):
                if entity.unique_id not in done:
                    done.add(entity.unique_id)
                    new.append(entity)
        if new:
            async_add_entities(new)

    _check()
    entry.async_on_unload(manager.async_add_listener(_check))
