"""API clients for Prusa Connect (cloud) and PrusaLink (local).

Cloud authentication mirrors the Prusa Connect web application:

1. ``GET {account}/o/authorize/`` (OAuth2 Authorization Code + PKCE, using the
   web app's public client id) redirects to the Prusa Account login form.
2. The login form is posted with e-mail + password (+ CSRF token).  Accounts
   with two-factor authentication are redirected to ``/login/totp/`` and the
   6-digit code is posted there.
3. With the authenticated session cookie the authorize URL redirects to
   ``https://connect.prusa3d.com/login/auth-callback?code=...``; the code is
   exchanged at ``{account}/o/token/`` for an access + refresh token.

Access tokens live ~1h.  Refresh tokens are single use (they rotate on every
refresh), so refreshing is serialised and every new pair is persisted.

The data API is ``https://connect.prusa3d.com/app/...`` (REST, Bearer token)
plus ``https://connect-api.prusa3d.com/graphql`` (cameras).
"""
from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import hashlib
import html
import json
import logging
import re
import secrets
import time
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlparse

import aiohttp
from yarl import URL

from .const import (
    ACCOUNT_URL,
    CAMERA_WEBRTC_CONFIG_URL,
    CONNECT_URL,
    FINISHED_JOB_STATES,
    GRAPHQL_URL,
    OAUTH_AUTHORIZE_URL,
    OAUTH_CLIENT_ID,
    OAUTH_REDIRECT_URI,
    OAUTH_TOKEN_URL,
    USER_AGENT,
)

_LOGGER = logging.getLogger(__name__)

TIMEOUT = aiohttp.ClientTimeout(total=30)
COMMAND_TIMEOUT = aiohttp.ClientTimeout(total=20)


class PrusaConnectError(Exception):
    """Generic Prusa Connect / PrusaLink error."""


class PrusaConnectAuthError(PrusaConnectError):
    """Credentials or tokens are invalid; the user has to log in again."""


class PrusaConnectCommandError(PrusaConnectError):
    """The printer (or Connect) rejected a command."""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def generate_pkce_pair() -> tuple[str, str]:
    """Return ``(code_verifier, code_challenge)`` for PKCE (S256)."""
    verifier = secrets.token_urlsafe(64)[:96]
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def build_authorize_url(code_challenge: str) -> str:
    """Return the OAuth2 authorize URL used by the Connect web app."""
    params = {
        "response_type": "code",
        "client_id": OAUTH_CLIENT_ID,
        "redirect_uri": OAUTH_REDIRECT_URI,
        "code_challenge_method": "S256",
        "code_challenge": code_challenge,
    }
    return f"{OAUTH_AUTHORIZE_URL}?{urlencode(params, quote_via=quote)}"


def jwt_claims(token: str | None) -> dict[str, Any]:
    """Decode (without verifying) the claims of a JWT."""
    if not token or token.count(".") < 2:
        return {}
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload.encode("ascii")))
        return data if isinstance(data, dict) else {}
    except (ValueError, json.JSONDecodeError):
        return {}


_INPUT_RE = re.compile(r"<input\b[^>]*>", re.IGNORECASE | re.DOTALL)
_FORM_RE = re.compile(r"<form\b([^>]*)>(.*?)</form>", re.IGNORECASE | re.DOTALL)
_ATTR_RE = re.compile(r"([\w:-]+)\s*=\s*(?:\"([^\"]*)\"|'([^']*)')", re.DOTALL)
_ERROR_RE = re.compile(
    r"<(?:div|span|li|p|ul)[^>]*class=\"[^\"]*(?:invalid-feedback|errorlist|alert-danger)"
    r"[^\"]*\"[^>]*>(.*?)</(?:div|span|li|p|ul)>",
    re.IGNORECASE | re.DOTALL,
)


def _attrs(tag: str) -> dict[str, str]:
    return {
        m.group(1).lower(): html.unescape(m.group(2) if m.group(2) is not None else m.group(3))
        for m in _ATTR_RE.finditer(tag)
    }


def _post_forms(page: str) -> list[tuple[dict[str, str], str]]:
    """Return ``(form_attributes, inner_html)`` of all POST forms on a page."""
    forms = []
    for match in _FORM_RE.finditer(page):
        attrs = _attrs(match.group(1))
        if attrs.get("method", "get").lower() == "post":
            forms.append((attrs, match.group(2)))
    return forms


def _hidden_fields(fragment: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for tag in _INPUT_RE.findall(fragment):
        attrs = _attrs(tag)
        if attrs.get("type", "").lower() == "hidden" and attrs.get("name"):
            fields[attrs["name"]] = attrs.get("value", "")
    return fields


def _find_form(page: str, must_contain: str) -> tuple[dict[str, str], str] | None:
    for attrs, inner in _post_forms(page):
        if must_contain in inner:
            return attrs, inner
    return None


def _form_error(page: str) -> str | None:
    for match in _ERROR_RE.finditer(page):
        text = re.sub(r"<[^>]+>", " ", match.group(1))
        text = " ".join(html.unescape(text).split())
        if text:
            return text
    return None


def _is_callback(url: str) -> bool:
    return url.split("?", 1)[0].rstrip("/") == OAUTH_REDIRECT_URI.rstrip("/")


def _is_prusa_host(url: str) -> bool:
    host = urlparse(url).hostname or ""
    trusted = {
        urlparse(CONNECT_URL).hostname,
        urlparse(GRAPHQL_URL).hostname,
        urlparse(ACCOUNT_URL).hostname,
    }
    return host in trusted or host == "prusa3d.com" or host.endswith(".prusa3d.com")


@dataclass
class TokenSet:
    """OAuth tokens for the Prusa account."""

    access_token: str
    refresh_token: str | None = None

    @property
    def expires_at(self) -> float | None:
        exp = jwt_claims(self.access_token).get("exp")
        return float(exp) if isinstance(exp, (int, float)) else None

    @property
    def user_id(self) -> str | None:
        claims = jwt_claims(self.access_token)
        sub = claims.get("sub") or claims.get("connect_id")
        return str(sub) if sub is not None else None


async def async_request_token(
    session: aiohttp.ClientSession, data: dict[str, str]
) -> TokenSet:
    """Call the OAuth token endpoint and return the token pair."""
    try:
        async with session.post(
            OAUTH_TOKEN_URL,
            data=data,
            headers={"Accept": "application/json", "User-Agent": USER_AGENT},
            timeout=TIMEOUT,
        ) as resp:
            text = await resp.text()
            if resp.status in (400, 401, 403):
                try:
                    body = json.loads(text)
                    detail = body.get("error_description") or body.get("error") or text
                except json.JSONDecodeError:
                    detail = text[:200]
                raise PrusaConnectAuthError(f"Token request rejected: {detail}")
            if resp.status >= 400:
                raise PrusaConnectError(f"Token endpoint returned HTTP {resp.status}")
            body = json.loads(text)
    except aiohttp.ClientError as err:
        raise PrusaConnectError(f"Cannot reach Prusa Account: {err}") from err
    except json.JSONDecodeError as err:
        raise PrusaConnectError("Invalid response from Prusa Account token endpoint") from err

    access = body.get("access_token")
    if not access:
        raise PrusaConnectAuthError("Token response did not contain an access token")
    return TokenSet(access, body.get("refresh_token") or data.get("refresh_token"))


# ---------------------------------------------------------------------------
# Login (Prusa Account web form + PKCE)
# ---------------------------------------------------------------------------


_CODE_INPUT_TYPES = {"text", "number", "tel"}
_NOT_CODE_NAMES = {"email", "username", "login", "password", "q", "search"}


def _code_form(page: str) -> tuple[dict[str, str], str, str] | None:
    """Find a form asking for a verification code.

    Covers the authenticator (TOTP) step as well as e-mail / new-device
    verification: any POST form without a password field that has a visible
    text input which is not an e-mail / user name. Returns
    ``(form_attributes, inner_html, code_field_name)``.
    """
    for attrs, inner in _post_forms(page):
        if 'name="password"' in inner:
            continue
        inputs = [_attrs(tag) for tag in _INPUT_RE.findall(inner)]
        for a in inputs:
            if "one-time-code" in a.get("autocomplete", "") and a.get("name"):
                return attrs, inner, a["name"]
        for a in inputs:
            name = a.get("name", "")
            if (
                name
                and a.get("type", "text").lower() in _CODE_INPUT_TYPES
                and name.lower() not in _NOT_CODE_NAMES
            ):
                return attrs, inner, name
    return None


def _form_fields(fragment: str) -> list[str]:
    """Names and types of the inputs of a page (for debug logs, no values)."""
    out = []
    for tag in _INPUT_RE.findall(fragment):
        a = _attrs(tag)
        if a.get("name"):
            out.append(f"{a['name']}:{a.get('type', 'text')}")
    return out


_SKIP_RE = re.compile(
    r"\b(skip|not now|later|no,? thanks|dismiss|remind me|continue without|"
    r"přeskočit|později|teď ne|nyní ne|jetzt nicht|später|überspringen)\b",
    re.IGNORECASE,
)
_LINK_RE = re.compile(r"<a\b([^>]*)>(.*?)</a>", re.IGNORECASE | re.DOTALL)
_BUTTON_RE = re.compile(
    r"<button\b([^>]*)>(.*?)</button>|<input\b([^>]*type=[\"']submit[\"'][^>]*)>",
    re.IGNORECASE | re.DOTALL,
)
_DONE_URL_RE = re.compile(r"data-(?:done|skip|next|continue)-url\s*=\s*[\"']([^\"']+)[\"']", re.IGNORECASE)


def _consent_form(page: str) -> tuple[dict[str, str], str] | None:
    """The OAuth consent form (has a ``client_id`` field, not just a URL mentioning it)."""
    for attrs, inner in _post_forms(page):
        fields = _hidden_fields(inner)
        if "client_id" in fields and "password" not in inner:
            return attrs, inner
    return None


def _text(fragment: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", fragment)).split())


def _interstitial_target(
    url: str, page: str
) -> tuple[str, str, dict[str, str] | None] | None:
    """How to get past an optional page shown after logging in.

    The passkey offer (``/passkeys/offer/``) carries ``data-done-url``, which
    the page itself follows when the browser cannot create passkeys. Other
    pages are passed with a "Skip" / "Not now" button or link.
    """
    if (match := _DONE_URL_RE.search(page)) is not None:
        return "GET", urljoin(url, html.unescape(match.group(1))), None
    for attrs, inner in _post_forms(page):
        if 'name="password"' in inner or "<select" in inner.lower():
            continue
        for button in _BUTTON_RE.finditer(inner):
            battrs = _attrs(button.group(1) or button.group(3) or "")
            label = _text(button.group(2) or "") or battrs.get("value", "")
            if _SKIP_RE.search(label):
                fields = _hidden_fields(inner)
                if battrs.get("name"):
                    fields[battrs["name"]] = battrs.get("value", "")
                return "POST", urljoin(url, attrs.get("action") or url), fields
    for link in _LINK_RE.finditer(page):
        href = _attrs(link.group(1)).get("href", "")
        if href and not href.startswith(("#", "javascript:", "mailto:")) and _SKIP_RE.search(
            _text(link.group(2))
        ):
            return "GET", urljoin(url, href), None
    return None


def _page_actions(url: str, page: str) -> str:
    """Forms, buttons and data-*-url attributes of a page (no values), for reports."""
    parts = []
    for attrs, inner in _post_forms(page):
        buttons = [
            _text(b.group(2) or "") or _attrs(b.group(1) or b.group(3) or "").get("value", "")
            for b in _BUTTON_RE.finditer(inner)
        ]
        parts.append(
            f"form {urlparse(urljoin(url, attrs.get('action') or url)).path} "
            f"inputs={_form_fields(inner)} buttons={buttons}"
        )
    data_urls = sorted(set(re.findall(r"(data-[\w-]*url)=", page)))
    if data_urls:
        parts.append(f"data={data_urls}")
    buttons = [_text(b.group(2) or "") for b in _BUTTON_RE.finditer(page)][:12]
    parts.append(f"page buttons={[b for b in buttons if b]}")
    return "; ".join(parts)[:600]


class PrusaAccountLogin:
    """Interactive login against the Prusa Account, incl. 2FA / verification codes.

    Mirrors the account web page: the e-mail is resolved first
    (``/login/resolve/``), then e-mail + password are posted together with the
    CSRF token. A following code step (authenticator app or e-mail
    verification) is answered with :meth:`async_submit_otp`.

    ``session`` must be a dedicated session with its own cookie jar.
    """

    def __init__(self, session: aiohttp.ClientSession) -> None:
        self._session = session
        self._verifier = ""
        self._authorize_url = ""
        self._code_url = ""
        self._code_form: tuple[dict[str, str], str, str] | None = None

    @property
    def needs_otp(self) -> bool:
        return bool(self._code_url)

    @property
    def code_kind(self) -> str:
        """``totp`` for the authenticator step, otherwise ``email``."""
        return "totp" if "totp" in urlparse(self._code_url).path else "email"

    def _csrf_cookie(self) -> str | None:
        cookie = self._session.cookie_jar.filter_cookies(URL(ACCOUNT_URL)).get("csrftoken")
        return cookie.value if cookie else None

    def _with_csrf(self, fields: dict[str, str]) -> dict[str, str]:
        # The web page replaces the form token with the CSRF cookie on submit.
        if "csrfmiddlewaretoken" in fields and (token := self._csrf_cookie()):
            fields["csrfmiddlewaretoken"] = token
        return fields

    async def _fetch(
        self,
        method: str,
        url: str,
        *,
        data: dict[str, str] | None = None,
        referer: str | None = None,
    ) -> tuple[str, int, str]:
        """Request ``url`` following redirects, stopping at the OAuth callback."""
        for _ in range(15):
            headers = {
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml",
                "Accept-Language": "en",
            }
            if referer:
                headers["Referer"] = referer
                headers["Origin"] = ACCOUNT_URL
            try:
                async with self._session.request(
                    method,
                    url,
                    data=data,
                    headers=headers,
                    allow_redirects=False,
                    timeout=TIMEOUT,
                ) as resp:
                    _LOGGER.debug("Prusa login %s %s -> %s", method, urlparse(url).path, resp.status)
                    if resp.status in (301, 302, 303, 307, 308):
                        location = resp.headers.get("Location", "")
                        next_url = urljoin(str(resp.url), location)
                        if _is_callback(next_url):
                            return next_url, resp.status, ""
                        if resp.status in (301, 302, 303):
                            method, data = "GET", None
                        referer = None
                        url = next_url
                        continue
                    return str(resp.url), resp.status, await resp.text()
            except aiohttp.ClientError as err:
                raise PrusaConnectError(f"Cannot reach Prusa Account: {err}") from err
        raise PrusaConnectError("Too many redirects during the Prusa login")

    async def _resolve_email(self, page_url: str, attrs: dict[str, str], inner: str, email: str) -> None:
        """Step 1 of the web login: ask the account which login method the e-mail uses."""
        resolve = attrs.get("data-resolve-url")
        if not resolve:
            return
        hidden = _hidden_fields(inner)
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "X-Requested-With": "XMLHttpRequest",
            "X-CSRFToken": hidden.get("csrfmiddlewaretoken", "") or (self._csrf_cookie() or ""),
            "Referer": page_url,
            "Origin": ACCOUNT_URL,
        }
        try:
            async with self._session.post(
                urljoin(page_url, resolve),
                data={"email": email, "next": hidden.get("next", "")},
                headers=headers,
                timeout=TIMEOUT,
            ) as resp:
                if resp.status != 200:
                    _LOGGER.debug("Login resolve returned HTTP %s", resp.status)
                    return  # The web page falls back to the password step, too.
                body = await resp.json(content_type=None)
        except (aiohttp.ClientError, json.JSONDecodeError, ValueError) as err:
            _LOGGER.debug("Login resolve failed: %s", err)
            return
        if not isinstance(body, dict):
            return
        _LOGGER.debug("Login resolve action: %s", body.get("action"))
        errors = body.get("errors") if isinstance(body.get("errors"), dict) else {}
        if errors.get("email"):
            raise PrusaConnectAuthError(str(errors["email"][0]))
        if body.get("action") == "register":
            raise PrusaConnectAuthError("There is no Prusa account with this e-mail address.")
        if body.get("action") == "redirect":
            raise PrusaConnectAuthError(
                "This Prusa account signs in through an external provider (single sign-on) "
                "and has no password. Use the refresh token setup option instead."
            )

    async def async_login(self, email: str, password: str) -> TokenSet | None:
        """Log in. Returns tokens, or ``None`` when a code (2FA / e-mail) is required."""
        self._code_url, self._code_form = "", None
        self._verifier, challenge = generate_pkce_pair()
        self._authorize_url = build_authorize_url(challenge)

        url, status, page = await self._fetch("GET", self._authorize_url)
        if _is_callback(url):
            return await self._exchange(url)
        if status >= 400:
            raise PrusaConnectError(f"Prusa login page returned HTTP {status}")

        form = _find_form(page, 'name="password"')
        if form is None:
            _LOGGER.warning(
                "Unexpected Prusa login page %s, inputs: %s", urlparse(url).path, _form_fields(page)
            )
            raise PrusaConnectError(
                "The Prusa login page has an unexpected format (no login form found)"
            )
        attrs, inner = form
        await self._resolve_email(url, attrs, inner, email)

        fields = self._with_csrf(_hidden_fields(inner))
        fields["email"] = email
        fields["password"] = password
        action = urljoin(url, attrs.get("action") or url)

        url, status, page = await self._fetch("POST", action, data=fields, referer=url)
        return await self._after_submit(url, status, page)

    async def async_submit_otp(self, code: str) -> TokenSet | None:
        """Submit a 2FA / verification code.

        Returns tokens, or ``None`` if Prusa asks for a further code.
        """
        if not self._code_url or self._code_form is None:
            raise PrusaConnectError("No verification code was requested")
        attrs, inner, field_name = self._code_form
        fields = self._with_csrf(_hidden_fields(inner))
        fields[field_name] = code.strip().replace(" ", "")
        previous = self._code_url
        action = urljoin(previous, attrs.get("action") or previous)

        url, status, page = await self._fetch("POST", action, data=fields, referer=previous)
        if _is_callback(url):
            self._code_url, self._code_form = "", None
            return await self._exchange(url)
        if (code_form := _code_form(page)) is not None:
            self._code_url, self._code_form = url, code_form
            if urlparse(url).path == urlparse(previous).path:
                raise PrusaConnectAuthError(_form_error(page) or "The code was not accepted")
            return None  # A further verification step.
        if status >= 400:
            raise PrusaConnectError(f"Code verification returned HTTP {status}")
        self._code_url, self._code_form = "", None
        if _find_form(page, 'name="password"') is not None:
            raise PrusaConnectAuthError(
                _form_error(page) or "The login expired, please log in again"
            )
        return await self._proceed(url, status, page)

    async def _after_submit(self, url: str, status: int, page: str) -> TokenSet | None:
        return await self._proceed(url, status, page)

    async def _proceed(
        self, url: str, status: int, page: str, *, authorized: bool = False
    ) -> TokenSet | None:
        """Walk from a page after logging in to the OAuth callback.

        Handles: the callback itself, a rejected login, code steps (2FA / e-mail),
        interstitials such as the passkey offer (skipped like a browser without
        passkey support does), the consent screen, and a landing page (dashboard),
        after which the authorize request is repeated once.
        """
        skipped = 0
        consented = False
        for _ in range(10):
            if _is_callback(url):
                return await self._exchange(url)
            if _find_form(page, 'name="password"') is not None:
                if authorized:
                    raise PrusaConnectError(
                        "Prusa showed the login form again after logging in; "
                        "the login session was not kept. Please try again."
                    )
                # Back on the login form: Prusa rejected the credentials.
                raise PrusaConnectAuthError(
                    _form_error(page) or "Prusa did not accept the e-mail or password"
                )
            if (code_form := _code_form(page)) is not None:
                _LOGGER.debug("Prusa asks for a verification code at %s", urlparse(url).path)
                self._code_url, self._code_form = url, code_form
                return None
            if status >= 400:
                raise PrusaConnectError(
                    f"Prusa login returned HTTP {status} at {urlparse(url).path}"
                )
            if not consented and (consent := _consent_form(page)) is not None:
                # Consent screen: approve it (Connect is a first-party app).
                consented = True
                attrs, inner = consent
                fields = self._with_csrf(_hidden_fields(inner))
                fields["allow"] = "Authorize"
                action = urljoin(url, attrs.get("action") or url)
                url, status, page = await self._fetch("POST", action, data=fields, referer=url)
                continue
            if skipped < 3 and (target := _interstitial_target(url, page)) is not None:
                skipped += 1
                method, target_url, data = target
                _LOGGER.debug(
                    "Skipping Prusa page %s via %s %s",
                    urlparse(url).path,
                    method,
                    urlparse(target_url).path,
                )
                if data is not None:
                    data = self._with_csrf(data)
                url, status, page = await self._fetch(method, target_url, data=data, referer=url)
                continue
            if authorized:
                break
            authorized = True
            url, status, page = await self._fetch("GET", self._authorize_url)

        details = _page_actions(url, page)
        _LOGGER.warning(
            "Prusa login did not finish: ended at %s (HTTP %s); %s",
            urlparse(url).path,
            status,
            details,
        )
        raise PrusaConnectError(
            f"Prusa accepted the login but did not hand out an authorization "
            f"(ended at {urlparse(url).path}, HTTP {status}; {details}). Please report this."
        )

    async def _exchange(self, callback_url: str) -> TokenSet:
        query = parse_qs(urlparse(callback_url).query)
        if "error" in query:
            raise PrusaConnectAuthError(f"Authorization denied: {query['error'][0]}")
        code = (query.get("code") or [""])[0]
        if not code:
            raise PrusaConnectError("The login redirect did not contain an authorization code")
        return await async_request_token(
            self._session,
            {
                "grant_type": "authorization_code",
                "client_id": OAUTH_CLIENT_ID,
                "code": code,
                "code_verifier": self._verifier,
                "redirect_uri": OAUTH_REDIRECT_URI,
            },
        )


async def async_refresh_tokens(session: aiohttp.ClientSession, refresh_token: str) -> TokenSet:
    """Exchange a refresh token for a new token pair."""
    return await async_request_token(
        session,
        {
            "grant_type": "refresh_token",
            "client_id": OAUTH_CLIENT_ID,
            "refresh_token": refresh_token,
        },
    )


# ---------------------------------------------------------------------------
# Cloud client
# ---------------------------------------------------------------------------

CAMERA_FIELDS = """
fragment CameraFields on Camera {
  id
  name
  type
  token
  snapshots { lastSnapshotUrl }
  features
  capabilities
  rotation
  webcamUrl
}
"""

CAMERAS_BY_PRINTER = (
    """
query CamerasByPrinter($printerUuid: UUID!, $first: Int!) {
  camera {
    camerasConnection(printerUuid: $printerUuid, first: $first) {
      __typename
      ... on CameraConnection { edges { node { ...CameraFields } } totalCount }
      ... on CameraServiceError { errorCode message }
    }
  }
}
"""
    + CAMERA_FIELDS
)

SET_CAMERA_ROTATION = """
mutation SetCameraRotation($cameraUuid: UUID!, $rotation: Int!) {
  camera {
    setRotation(cameraUuid: $cameraUuid, rotation: $rotation) {
      __typename
      ... on Camera { id rotation }
    }
  }
}
"""


def _unwrap_list(data: Any, *keys: str) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return [d for d in data if isinstance(d, dict)]
    if isinstance(data, dict):
        for key in keys:
            if isinstance(data.get(key), list):
                return [d for d in data[key] if isinstance(d, dict)]
    return []


class PrusaConnectClient:
    """Bearer-authenticated client for connect.prusa3d.com."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        tokens: TokenSet,
        *,
        on_tokens: Callable[[TokenSet], Awaitable[None] | None] | None = None,
        relogin: Callable[[], Awaitable[TokenSet]] | None = None,
    ) -> None:
        self._session = session
        self._tokens = tokens
        self._on_tokens = on_tokens
        self._relogin = relogin
        self._lock = asyncio.Lock()

    @property
    def tokens(self) -> TokenSet:
        return self._tokens

    @property
    def user_id(self) -> str | None:
        return self._tokens.user_id

    # -- tokens -------------------------------------------------------------

    async def _set_tokens(self, tokens: TokenSet) -> None:
        self._tokens = tokens
        if self._on_tokens is not None:
            result = self._on_tokens(tokens)
            if asyncio.iscoroutine(result):
                await result

    async def async_refresh(self, failed_access_token: str | None = None) -> None:
        """Refresh the access token (serialised; refresh tokens are single use)."""
        async with self._lock:
            if failed_access_token and failed_access_token != self._tokens.access_token:
                return  # Another request already refreshed it.
            if not failed_access_token and not self._needs_refresh():
                return
            new_tokens: TokenSet | None = None
            auth_error: PrusaConnectAuthError | None = None
            if self._tokens.refresh_token:
                try:
                    new_tokens = await async_refresh_tokens(
                        self._session, self._tokens.refresh_token
                    )
                except PrusaConnectAuthError as err:
                    auth_error = err
            else:
                auth_error = PrusaConnectAuthError("No refresh token stored")
            if new_tokens is None and self._relogin is not None:
                _LOGGER.info("Prusa Connect session expired, logging in again")
                new_tokens = await self._relogin()
            if new_tokens is None:
                raise auth_error or PrusaConnectAuthError("Session expired")
            await self._set_tokens(new_tokens)

    def _needs_refresh(self) -> bool:
        exp = self._tokens.expires_at
        return exp is not None and exp - time.time() < 120

    async def _auth_header(self) -> str:
        if self._needs_refresh():
            await self.async_refresh()
        return f"Bearer {self._tokens.access_token}"

    async def async_get_access_token(self) -> str:
        """A valid access token (refreshed when it is about to expire)."""
        if self._needs_refresh():
            await self.async_refresh()
        return self._tokens.access_token

    # -- low level ------------------------------------------------------------

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: Any = None,
        json_body: Any = None,
        timeout: aiohttp.ClientTimeout = TIMEOUT,
        _retry: bool = True,
    ) -> Any:
        url = path if path.startswith("http") else f"{CONNECT_URL}{path}"
        auth = await self._auth_header()
        token_used = self._tokens.access_token
        headers = {
            "Authorization": auth,
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }
        try:
            async with self._session.request(
                method,
                url,
                params=params,
                json=json_body,
                headers=headers,
                timeout=timeout,
            ) as resp:
                text = await resp.text()
                status = resp.status
        except asyncio.TimeoutError as err:
            raise PrusaConnectError(f"Timeout talking to Prusa Connect ({method} {path})") from err
        except aiohttp.ClientError as err:
            raise PrusaConnectError(f"Cannot reach Prusa Connect: {err}") from err

        if status == 401 and _retry:
            await self.async_refresh(failed_access_token=token_used)
            return await self.request(
                method, path, params=params, json_body=json_body, timeout=timeout, _retry=False
            )
        if status == 401:
            raise PrusaConnectAuthError("Prusa Connect rejected the access token")
        if status >= 400:
            message = text[:300]
            try:
                body = json.loads(text)
                if isinstance(body, dict):
                    message = body.get("message") or body.get("code") or message
            except json.JSONDecodeError:
                pass
            raise PrusaConnectCommandError(
                f"{message} (HTTP {status} for {method} {path})"
            ) if status in (400, 409, 422) else PrusaConnectError(
                f"{message} (HTTP {status} for {method} {path})"
            )
        if not text.strip():
            return None
        try:
            return json.loads(text)
        except json.JSONDecodeError as err:
            raise PrusaConnectError(f"Invalid JSON from {path}") from err

    async def graphql(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        data = await self.request(
            "POST", GRAPHQL_URL, json_body={"query": query, "variables": variables}
        )
        if not isinstance(data, dict):
            raise PrusaConnectError("Invalid GraphQL response")
        if data.get("errors") and not data.get("data"):
            raise PrusaConnectError(f"GraphQL error: {data['errors'][0].get('message')}")
        return data.get("data") or {}

    async def get_bytes(self, url: str, _retry: bool = True) -> tuple[bytes | None, str | None]:
        """Fetch an image (snapshot / preview). Returns ``(bytes, content_type)``."""
        full = urljoin(f"{CONNECT_URL}/", url)
        headers = {"User-Agent": USER_AGENT}
        token_used = self._tokens.access_token
        if _is_prusa_host(full):
            headers["Authorization"] = await self._auth_header()
        try:
            async with self._session.get(full, headers=headers, timeout=TIMEOUT) as resp:
                if resp.status == 401 and _retry and "Authorization" in headers:
                    await self.async_refresh(failed_access_token=token_used)
                    return await self.get_bytes(url, _retry=False)
                if resp.status != 200:
                    _LOGGER.debug("Image %s -> HTTP %s", full, resp.status)
                    return None, None
                body = await resp.read()
                return (body or None), resp.headers.get("Content-Type")
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            _LOGGER.debug("Image fetch %s failed: %s", full, err)
            return None, None

    # -- endpoints ------------------------------------------------------------

    async def get_printers(self) -> list[dict[str, Any]]:
        data = await self.request("GET", "/app/printers", params={"limit": 100, "offset": 0})
        return _unwrap_list(data, "printers")

    async def get_printer(self, uuid: str) -> dict[str, Any]:
        data = await self.request("GET", f"/app/printers/{uuid}")
        if not isinstance(data, dict):
            raise PrusaConnectError("Unexpected printer payload")
        return data

    async def get_queue(self, uuid: str, limit: int = 50) -> tuple[list[dict[str, Any]], int]:
        data = await self.request(
            "GET", f"/app/printers/{uuid}/queue", params={"limit": limit, "offset": 0}
        )
        jobs = _unwrap_list(data, "planned_jobs", "jobs", "queue")
        total = len(jobs)
        if isinstance(data, dict) and isinstance(data.get("pager"), dict):
            total = int(data["pager"].get("total") or total)
        return jobs, total

    async def get_history(self, uuid: str, limit: int = 10) -> list[dict[str, Any]]:
        params = [("limit", str(limit)), ("offset", "0")]
        params += [("state", s) for s in FINISHED_JOB_STATES]
        data = await self.request("GET", f"/app/printers/{uuid}/jobs", params=params)
        return _unwrap_list(data, "jobs")

    async def get_job(self, uuid: str, job_id: int) -> dict[str, Any] | None:
        data = await self.request("GET", f"/app/printers/{uuid}/jobs/{job_id}")
        return data if isinstance(data, dict) else None

    async def get_supported_commands(self, uuid: str) -> list[dict[str, Any]]:
        data = await self.request("GET", f"/app/printers/{uuid}/supported-commands")
        return _unwrap_list(data, "commands")

    async def get_storages(self, uuid: str) -> list[dict[str, Any]]:
        data = await self.request("GET", f"/app/printers/{uuid}/storages")
        return _unwrap_list(data, "storages")

    async def get_files(
        self, uuid: str, path: str | None = None, limit: int = 200
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"limit": limit, "offset": 0}
        if path:
            params["path"] = path
        data = await self.request("GET", f"/app/printers/{uuid}/files", params=params)
        return _unwrap_list(data, "files")

    async def get_printer_types(self) -> list[dict[str, Any]]:
        data = await self.request("GET", "/app/printer-types")
        return _unwrap_list(data, "printer_types")

    async def get_cameras(self, uuid: str) -> list[dict[str, Any]]:
        data = await self.graphql(CAMERAS_BY_PRINTER, {"printerUuid": uuid, "first": 20})
        conn = ((data.get("camera") or {}).get("camerasConnection")) or {}
        if conn.get("__typename") == "CameraServiceError":
            _LOGGER.debug("Camera service error: %s", conn.get("message"))
            return []
        edges = conn.get("edges") or []
        return [e["node"] for e in edges if isinstance(e, dict) and isinstance(e.get("node"), dict)]

    async def get_camera_webrtc_config(self) -> dict[str, Any]:
        """RTCConfiguration (ICE servers) for camera live view; ``_ttl`` in seconds."""
        data = await self.request("GET", CAMERA_WEBRTC_CONFIG_URL)
        if not isinstance(data, dict):
            raise PrusaConnectError("Invalid WebRTC configuration")
        config = data.get("configuration") if isinstance(data.get("configuration"), dict) else data
        return {**config, "_ttl": data.get("ttl") or 0}

    async def set_camera_rotation(self, camera_id: str, rotation: int) -> None:
        data = await self.graphql(
            SET_CAMERA_ROTATION, {"cameraUuid": camera_id, "rotation": rotation}
        )
        result = (data.get("camera") or {}).get("setRotation") or {}
        if result.get("__typename") not in (None, "Camera"):
            raise PrusaConnectCommandError(
                f"Prusa Connect refused the rotation ({result.get('__typename')})"
            )

    async def get_printer_firmware(
        self, uuid: str, version: str | None = None, file_hash: str | None = None,
        team_id: int | None = None,
    ) -> dict[str, Any] | None:
        """Firmware file for the printer, with its transfer state (web app: useFirmware)."""
        params: dict[str, Any] = {}
        if file_hash:
            params["hash"] = file_hash
            if team_id is not None:
                params["team_id"] = team_id
        elif version:
            params["version"] = version
        try:
            data = await self.request("GET", f"/app/printers/{uuid}/firmware", params=params)
        except PrusaConnectCommandError:
            return None
        except PrusaConnectError as err:
            if "HTTP 404" in str(err):
                return None
            raise
        return data if isinstance(data, dict) and data else None

    async def download_to_printer(
        self, uuid: str, team_id: Any, file_hash: str, path: str
    ) -> Any:
        """Queue a Connect file (e.g. firmware) for transfer to the printer storage."""
        return await self.request(
            "POST",
            f"/app/printers/{uuid}/download-queue",
            json_body={"team_id": team_id, "hash": file_hash, "path": path},
        )

    async def cancel_download(self, uuid: str, file_id: Any) -> None:
        await self.request("DELETE", f"/app/printers/{uuid}/download-queue/{file_id}")

    async def send_command(
        self, uuid: str, command: str, kwargs: dict[str, Any] | None = None
    ) -> Any:
        body: dict[str, Any] = {"command": command, "kwargs": kwargs or {}}
        result = await self.request(
            "POST",
            f"/app/printers/{uuid}/commands/sync",
            json_body=body,
            timeout=COMMAND_TIMEOUT,
        )
        if isinstance(result, dict):
            event = result.get("event") or {}
            if isinstance(event, dict) and event.get("event") in ("REJECTED", "FAILED"):
                reason = (
                    (event.get("data") or {}).get("reason")
                    if isinstance(event.get("data"), dict)
                    else None
                ) or event.get("reason") or event.get("event")
                raise PrusaConnectCommandError(f"Printer rejected {command}: {reason}")
        return result

    async def queue_add(
        self,
        uuid: str,
        path: str,
        *,
        position: int = -1,
        set_ready: bool = False,
        wait_until: int | None = None,
    ) -> Any:
        body: dict[str, Any] = {"path": path, "position": position, "set_ready": set_ready}
        if wait_until is not None:
            body["wait_until"] = wait_until
        return await self.request("POST", f"/app/printers/{uuid}/queue", json_body=body)

    async def queue_remove(self, uuid: str, job_id: int) -> None:
        await self.request("DELETE", f"/app/printers/{uuid}/queue/{job_id}")

    async def queue_move(self, uuid: str, job_id: int, position: int) -> None:
        await self.request(
            "PATCH", f"/app/printers/{uuid}/queue/{job_id}", json_body={"position": position}
        )

    async def queue_clear(self, uuid: str) -> None:
        await self.request("DELETE", f"/app/printers/{uuid}/queue")

    async def queue_retry(self, uuid: str, job_id: int) -> None:
        await self.request("POST", f"/app/printers/{uuid}/queue/{job_id}/retry")


# ---------------------------------------------------------------------------
# Local client (PrusaLink, X-Api-Key)
# ---------------------------------------------------------------------------


class PrusaLinkClient:
    """Client for the PrusaLink v1 API on the printer (LAN)."""

    def __init__(self, host: str, api_key: str, session: aiohttp.ClientSession) -> None:
        host = host.strip().rstrip("/")
        if not host.startswith("http"):
            host = f"http://{host}"
        self.host = host
        self._api_key = api_key
        self._session = session

    @property
    def _headers(self) -> dict[str, str]:
        return {"X-Api-Key": self._api_key, "Accept": "application/json"}

    async def _request(self, method: str, path: str, *, raw: bool = False) -> Any:
        url = f"{self.host}{path}"
        try:
            async with self._session.request(
                method, url, headers=self._headers, timeout=aiohttp.ClientTimeout(total=15)
            ) as resp:
                if resp.status in (401, 403):
                    raise PrusaConnectAuthError(f"PrusaLink rejected the API key (HTTP {resp.status})")
                if resp.status == 204:
                    return None
                if resp.status == 404 and method == "GET":
                    return None
                if resp.status >= 400:
                    body = await resp.text()
                    error = PrusaConnectCommandError if resp.status in (400, 409) else PrusaConnectError
                    raise error(f"PrusaLink {method} {path} failed (HTTP {resp.status}): {body[:200]}")
                if raw:
                    return await resp.read()
                text = await resp.text()
                return json.loads(text) if text.strip() else None
        except asyncio.TimeoutError as err:
            raise PrusaConnectError(f"Timeout talking to the printer at {self.host}") from err
        except aiohttp.ClientError as err:
            raise PrusaConnectError(f"Cannot reach the printer at {self.host}: {err}") from err
        except json.JSONDecodeError as err:
            raise PrusaConnectError(f"Invalid JSON from the printer ({path})") from err

    async def get_version(self) -> dict[str, Any]:
        return await self._request("GET", "/api/version") or {}

    async def get_info(self) -> dict[str, Any]:
        return await self._request("GET", "/api/v1/info") or {}

    async def get_status(self) -> dict[str, Any]:
        return await self._request("GET", "/api/v1/status") or {}

    async def get_job(self) -> dict[str, Any] | None:
        return await self._request("GET", "/api/v1/job")

    async def get_storages(self) -> list[dict[str, Any]]:
        data = await self._request("GET", "/api/v1/storage")
        return _unwrap_list(data, "storage_list")

    async def get_folder(self, path: str) -> dict[str, Any] | None:
        return await self._request("GET", f"/api/v1/files{quote(path)}")

    async def start_print(self, path: str) -> None:
        await self._request("POST", f"/api/v1/files{quote(path)}")

    async def delete_file(self, path: str) -> None:
        await self._request("DELETE", f"/api/v1/files{quote(path)}")

    async def get_bytes(self, path: str) -> bytes | None:
        try:
            return await self._request("GET", path, raw=True)
        except PrusaConnectError as err:
            _LOGGER.debug("PrusaLink image %s failed: %s", path, err)
            return None

    async def pause_job(self, job_id: int) -> None:
        await self._request("PUT", f"/api/v1/job/{job_id}/pause")

    async def resume_job(self, job_id: int) -> None:
        await self._request("PUT", f"/api/v1/job/{job_id}/resume")

    async def stop_job(self, job_id: int) -> None:
        await self._request("DELETE", f"/api/v1/job/{job_id}")

    async def validate(self) -> dict[str, Any]:
        """Check the connection; returns /api/v1/info (or /api/version)."""
        version = await self.get_version()
        try:
            info = await self.get_info()
        except PrusaConnectError:
            info = {}
        return {**version, **info}
