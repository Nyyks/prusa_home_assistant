"""Config flow for Prusa Connect.

* Cloud: log in with the Prusa account (e-mail + password, optional 2FA code).
  All printers of the account (or a selection) become devices of one entry.
* Cloud (advanced): paste a refresh token taken from the Connect web app.
* Local: a single printer through PrusaLink (IP + API key).
"""
from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

import aiohttp
import voluptuous as vol

from homeassistant.config_entries import (
    SOURCE_REAUTH,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_create_clientsession, async_get_clientsession
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import (
    PrusaAccountLogin,
    PrusaConnectAuthError,
    PrusaConnectClient,
    PrusaConnectError,
    PrusaLinkClient,
    TokenSet,
    async_refresh_tokens,
)
from .const import (
    CONF_ACCESS_TOKEN,
    CONF_API_KEY,
    CONF_CONNECTION_TYPE,
    CONF_EMAIL,
    CONF_HOST,
    CONF_OTP,
    CONF_PASSWORD,
    CONF_PRINTER_NAME,
    CONF_PRINTER_TYPE,
    CONF_PRINTERS,
    CONF_REFRESH_TOKEN,
    CONF_REMEMBER,
    CONF_SCAN_INTERVAL,
    CONNECTION_TYPE_CLOUD,
    CONNECTION_TYPE_LOCAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MIN_SCAN_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)

PASSWORD = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
EMAIL = TextSelector(TextSelectorConfig(type=TextSelectorType.EMAIL, autocomplete="username"))


def _printer_label(printer: dict[str, Any]) -> str:
    name = printer.get("name") or "Printer"
    model = printer.get("printer_type_name") or printer.get("printer_model")
    return f"{name} ({model})" if model else name


class PrusaConnectConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Prusa Connect."""

    VERSION = 2

    def __init__(self) -> None:
        self._session: aiohttp.ClientSession | None = None
        self._login: PrusaAccountLogin | None = None
        self._email = ""
        self._password = ""
        self._remember = True
        self._tokens: TokenSet | None = None
        self._printers: list[dict[str, Any]] = []

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> PrusaConnectOptionsFlow:
        return PrusaConnectOptionsFlow()

    @callback
    def async_remove(self) -> None:
        self._close_session()

    def _close_session(self) -> None:
        # Sessions from async_create_clientsession share HA's connector:
        # release them with detach() (close() is intentionally disabled).
        if self._session is not None:
            self._session.detach()
        self._session = None
        self._login = None

    # -- entry point ------------------------------------------------------------

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(step_id="user", menu_options=["cloud", "local", "token"])

    # -- cloud login --------------------------------------------------------------

    async def _do_login(self) -> TokenSet | None:
        self._close_session()
        self._session = async_create_clientsession(
            self.hass, auto_cleanup=False, cookie_jar=aiohttp.CookieJar()
        )
        self._login = PrusaAccountLogin(self._session)
        return await self._login.async_login(self._email, self._password)

    async def _login_form(
        self, step_id: str, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        detail = ""
        if user_input is not None:
            self._email = user_input[CONF_EMAIL].strip()
            self._password = user_input[CONF_PASSWORD]
            self._remember = user_input.get(CONF_REMEMBER, True)
            try:
                tokens = await self._do_login()
            except PrusaConnectAuthError as err:
                errors["base"], detail = "invalid_auth", str(err)
            except PrusaConnectError as err:
                errors["base"], detail = "cannot_connect", str(err)
            except Exception as err:  # noqa: BLE001
                _LOGGER.exception("Unexpected error during Prusa login")
                errors["base"], detail = "unknown", str(err)
            else:
                if tokens is None:
                    return await self.async_step_otp()
                return await self._async_logged_in(tokens)

        schema = vol.Schema(
            {
                vol.Required(CONF_EMAIL, default=self._email): EMAIL,
                vol.Required(CONF_PASSWORD): PASSWORD,
                vol.Optional(CONF_REMEMBER, default=self._remember): bool,
            }
        )
        return self.async_show_form(
            step_id=step_id,
            data_schema=schema,
            errors=errors,
            description_placeholders={"error": detail},
        )

    async def async_step_cloud(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._login_form("cloud", user_input)

    async def async_step_otp(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        detail = ""
        if user_input is not None and self._login is not None:
            try:
                tokens = await self._login.async_submit_otp(user_input[CONF_OTP])
            except PrusaConnectAuthError as err:
                errors["base"], detail = "invalid_otp", str(err)
            except PrusaConnectError as err:
                errors["base"], detail = "cannot_connect", str(err)
            else:
                if tokens is not None:
                    return await self._async_logged_in(tokens)
                # Prusa asks for another code (e.g. e-mail verification after 2FA).
        kind = self._login.code_kind if self._login is not None else "totp"
        hint = (
            "the 6-digit code from your authenticator app"
            if kind == "totp"
            else "the code Prusa has just sent to your e-mail address"
        )
        return self.async_show_form(
            step_id="otp",
            data_schema=vol.Schema({vol.Required(CONF_OTP): str}),
            errors=errors,
            description_placeholders={"error": detail, "code_hint": hint},
        )

    async def async_step_token(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        detail = ""
        if user_input is not None:
            try:
                tokens = await async_refresh_tokens(
                    async_get_clientsession(self.hass), user_input[CONF_REFRESH_TOKEN].strip()
                )
            except PrusaConnectAuthError as err:
                errors["base"], detail = "invalid_auth", str(err)
            except PrusaConnectError as err:
                errors["base"], detail = "cannot_connect", str(err)
            else:
                self._password = ""
                return await self._async_logged_in(tokens)
        return self.async_show_form(
            step_id="token",
            data_schema=vol.Schema({vol.Required(CONF_REFRESH_TOKEN): PASSWORD}),
            errors=errors,
            description_placeholders={"error": detail},
        )

    def _cloud_data(self, tokens: TokenSet) -> dict[str, Any]:
        data: dict[str, Any] = {
            CONF_CONNECTION_TYPE: CONNECTION_TYPE_CLOUD,
            CONF_ACCESS_TOKEN: tokens.access_token,
            CONF_REFRESH_TOKEN: tokens.refresh_token,
            CONF_EMAIL: self._email,
        }
        if self._remember and self._password:
            data[CONF_PASSWORD] = self._password
        return data

    async def _async_logged_in(self, tokens: TokenSet) -> ConfigFlowResult:
        self._close_session()
        client = PrusaConnectClient(async_get_clientsession(self.hass), tokens)
        try:
            printers = await client.get_printers()
        except PrusaConnectError as err:
            return self.async_abort(reason="cannot_connect", description_placeholders={"error": str(err)})
        tokens = client.tokens
        user_id = tokens.user_id or self._email.lower() or None

        if self.source == SOURCE_REAUTH:
            entry = self._get_reauth_entry()
            data = {**entry.data, **self._cloud_data(tokens)}
            if not (self._remember and self._password):
                data.pop(CONF_PASSWORD, None)
            if not data.get(CONF_PRINTERS):
                data[CONF_PRINTERS] = [str(p["uuid"]) for p in printers if p.get("uuid")]
            unique_id = entry.unique_id
            if user_id and not any(
                e.unique_id == user_id and e.entry_id != entry.entry_id
                for e in self._async_current_entries()
            ):
                unique_id = user_id
            return self.async_update_reload_and_abort(entry, unique_id=unique_id, data=data)

        if user_id:
            await self.async_set_unique_id(user_id)
            self._abort_if_unique_id_configured()
        self._tokens = tokens
        self._printers = [p for p in printers if p.get("uuid")]
        if not self._printers:
            return self.async_abort(reason="no_printers")
        return await self.async_step_printers()

    async def async_step_printers(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        choices = {str(p["uuid"]): _printer_label(p) for p in self._printers}
        if user_input is not None:
            selected = user_input[CONF_PRINTERS]
            if not selected:
                errors["base"] = "no_printers_selected"
            else:
                assert self._tokens is not None
                title = f"Prusa Connect ({self._email})" if self._email else "Prusa Connect"
                return self.async_create_entry(
                    title=title,
                    data={**self._cloud_data(self._tokens), CONF_PRINTERS: selected},
                )
        return self.async_show_form(
            step_id="printers",
            data_schema=vol.Schema(
                {vol.Required(CONF_PRINTERS, default=list(choices)): cv.multi_select(choices)}
            ),
            errors=errors,
        )

    # -- reauth -------------------------------------------------------------------

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        self._email = entry_data.get(CONF_EMAIL) or ""
        if entry_data.get(CONF_CONNECTION_TYPE) == CONNECTION_TYPE_LOCAL:
            return await self.async_step_reauth_local()
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._login_form("reauth_confirm", user_input)

    async def async_step_reauth_local(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            client = PrusaLinkClient(
                entry.data[CONF_HOST], user_input[CONF_API_KEY], async_get_clientsession(self.hass)
            )
            try:
                await client.validate()
            except PrusaConnectAuthError:
                errors["base"] = "invalid_auth"
            except PrusaConnectError:
                errors["base"] = "cannot_connect"
            else:
                return self.async_update_reload_and_abort(
                    entry, data={**entry.data, CONF_API_KEY: user_input[CONF_API_KEY]}
                )
        return self.async_show_form(
            step_id="reauth_local",
            data_schema=vol.Schema({vol.Required(CONF_API_KEY): str}),
            errors=errors,
        )

    # -- local (PrusaLink) ------------------------------------------------------------

    async def async_step_local(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        detail = ""
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            client = PrusaLinkClient(host, user_input[CONF_API_KEY], async_get_clientsession(self.hass))
            try:
                info = await client.validate()
            except PrusaConnectAuthError as err:
                errors["base"], detail = "invalid_auth", str(err)
            except PrusaConnectError as err:
                errors["base"], detail = "cannot_connect", str(err)
            else:
                await self.async_set_unique_id(info.get("serial") or host)
                self._abort_if_unique_id_configured(updates={CONF_HOST: host})
                name = (
                    user_input.get(CONF_PRINTER_NAME)
                    or info.get("name")
                    or info.get("hostname")
                    or "Prusa printer"
                )
                return self.async_create_entry(
                    title=name,
                    data={
                        CONF_CONNECTION_TYPE: CONNECTION_TYPE_LOCAL,
                        CONF_HOST: host,
                        CONF_API_KEY: user_input[CONF_API_KEY],
                        CONF_PRINTER_NAME: name,
                        CONF_PRINTER_TYPE: info.get("printer_type") or info.get("text") or "",
                    },
                )
        return self.async_show_form(
            step_id="local",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST, default=(user_input or {}).get(CONF_HOST, "")): str,
                    vol.Required(CONF_API_KEY): str,
                    vol.Optional(CONF_PRINTER_NAME): str,
                }
            ),
            errors=errors,
            description_placeholders={"error": detail},
        )


class PrusaConnectOptionsFlow(OptionsFlow):
    """Options: polling interval and (cloud) printer selection."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self.config_entry
        cloud = entry.data.get(CONF_CONNECTION_TYPE) != CONNECTION_TYPE_LOCAL
        choices: dict[str, str] = {}
        if cloud:
            runtime = getattr(entry, "runtime_data", None)
            client = getattr(runtime, "client", None)
            if client is not None:
                try:
                    choices = {
                        str(p["uuid"]): _printer_label(p)
                        for p in await client.get_printers()
                        if p.get("uuid")
                    }
                except PrusaConnectError:
                    choices = {}
            for uuid in entry.data.get(CONF_PRINTERS) or []:
                choices.setdefault(uuid, uuid)

        if user_input is not None:
            options = {**entry.options, CONF_SCAN_INTERVAL: user_input[CONF_SCAN_INTERVAL]}
            data = dict(entry.data)
            if cloud and choices and user_input.get(CONF_PRINTERS):
                data[CONF_PRINTERS] = user_input[CONF_PRINTERS]
            # Apply data + options together and reload once. (The integration
            # has no update listener: token rotation must not reload it.)
            if self.hass.config_entries.async_update_entry(entry, data=data, options=options):
                self.hass.config_entries.async_schedule_reload(entry.entry_id)
            return self.async_create_entry(data=options)

        fields: dict[Any, Any] = {
            vol.Required(
                CONF_SCAN_INTERVAL,
                default=entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
            ): vol.All(vol.Coerce(int), vol.Range(min=MIN_SCAN_INTERVAL, max=600)),
        }
        if cloud and choices:
            fields[
                vol.Required(CONF_PRINTERS, default=list(entry.data.get(CONF_PRINTERS) or choices))
            ] = cv.multi_select(choices)
        return self.async_show_form(step_id="init", data_schema=vol.Schema(fields))
