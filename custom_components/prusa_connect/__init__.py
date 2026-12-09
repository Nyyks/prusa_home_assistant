"""The Prusa Connect integration.

One config entry is either a Prusa *account* (cloud, any number of printers) or
a single printer reached over the LAN through PrusaLink.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import logging
import pathlib
from typing import Any

import aiohttp

from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_create_clientsession, async_get_clientsession
from homeassistant.helpers.typing import ConfigType

from .api import (
    PrusaAccountLogin,
    PrusaConnectAuthError,
    PrusaConnectClient,
    PrusaConnectError,
    PrusaLinkClient,
    TokenSet,
)
from .camera_control import CameraControlManager
from .const import (
    CARD_FILENAME,
    CARD_VERSION,
    CONF_ACCESS_TOKEN,
    CONF_API_KEY,
    CONF_CONNECTION_TYPE,
    CONF_EMAIL,
    CONF_HOST,
    CONF_PASSWORD,
    CONF_PRINTER_UUID,
    CONF_PRINTERS,
    CONF_REFRESH_TOKEN,
    CONF_SCAN_INTERVAL,
    CONNECTION_TYPE_CLOUD,
    CONNECTION_TYPE_LOCAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    PLATFORMS,
    URL_BASE,
)
from .coordinator import (
    CloudPrinterCoordinator,
    LocalPrinterCoordinator,
    PrinterCoordinator,
)
from .services import async_setup_services
from .websocket import async_register_websocket

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


@dataclass
class PrusaRuntimeData:
    """Runtime objects of a config entry."""

    coordinators: dict[str, PrinterCoordinator] = field(default_factory=dict)
    client: PrusaConnectClient | None = None
    cameras: CameraControlManager | None = None


type PrusaConfigEntry = ConfigEntry[PrusaRuntimeData]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the integration (services + frontend card)."""
    async_setup_services(hass)
    async_register_websocket(hass)
    await _async_register_frontend(hass)
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate v1 entries.

    v1 cloud entries used PrusaSlicer's OAuth client, whose tokens do not work
    for the Connect API. They are converted to account entries without tokens,
    which makes Home Assistant ask the user to log in again (reauth).
    """
    if entry.version > 2:
        return False
    if entry.version == 1:
        data = dict(entry.data)
        if data.get(CONF_CONNECTION_TYPE) == CONNECTION_TYPE_CLOUD:
            uuid = data.get(CONF_PRINTER_UUID)
            data = {
                CONF_CONNECTION_TYPE: CONNECTION_TYPE_CLOUD,
                CONF_PRINTERS: [uuid] if uuid else [],
                CONF_EMAIL: "",
            }
        else:
            data[CONF_CONNECTION_TYPE] = CONNECTION_TYPE_LOCAL
        hass.config_entries.async_update_entry(entry, data=data, version=2)
        _LOGGER.info("Migrated Prusa Connect entry %s to version 2", entry.title)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: PrusaConfigEntry) -> bool:
    """Set up a config entry."""
    interval = max(10, int(entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)))
    runtime = PrusaRuntimeData()

    if entry.data.get(CONF_CONNECTION_TYPE) == CONNECTION_TYPE_LOCAL:
        client = PrusaLinkClient(
            entry.data[CONF_HOST], entry.data[CONF_API_KEY], async_get_clientsession(hass)
        )
        printer_id = entry.data.get(CONF_PRINTER_UUID) or entry.unique_id or entry.entry_id
        coordinator = LocalPrinterCoordinator(hass, entry, client, printer_id, interval)
        await coordinator.async_config_entry_first_refresh()
        runtime.coordinators[printer_id] = coordinator
    else:
        runtime.client = client = _create_cloud_client(hass, entry)
        try:
            printer_types = {
                str(t.get("id")): t for t in await client.get_printer_types() if t.get("id")
            }
        except PrusaConnectAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except PrusaConnectError as err:
            raise ConfigEntryNotReady(f"Prusa Connect is not reachable: {err}") from err

        uuids: list[str] = list(entry.data.get(CONF_PRINTERS) or [])
        if not uuids:
            try:
                uuids = [str(p["uuid"]) for p in await client.get_printers() if p.get("uuid")]
            except PrusaConnectAuthError as err:
                raise ConfigEntryAuthFailed(str(err)) from err
            except PrusaConnectError as err:
                raise ConfigEntryNotReady(str(err)) from err
        for uuid in uuids:
            runtime.coordinators[uuid] = CloudPrinterCoordinator(
                hass, entry, client, uuid, interval, printer_types
            )
        await asyncio.gather(
            *(c.async_config_entry_first_refresh() for c in runtime.coordinators.values())
        )

        # Remote settings of Prusa cameras (day/night mode, light, ...).
        runtime.cameras = manager = CameraControlManager(hass, entry, client)
        entry.async_on_unload(manager.async_stop)
        for uuid, coordinator in runtime.coordinators.items():

            def _sync_cameras(uuid: str = uuid, coordinator: PrinterCoordinator = coordinator) -> None:
                manager.sync(uuid, coordinator.data.cameras)

            _sync_cameras()
            entry.async_on_unload(coordinator.async_add_listener(_sync_cameras))

    # No update listener: token rotation updates the entry data and must not
    # reload it. The options flow schedules a reload itself.
    entry.runtime_data = runtime
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


def _create_cloud_client(hass: HomeAssistant, entry: ConfigEntry) -> PrusaConnectClient:
    """Build the cloud client; persists rotated tokens and re-logs in if possible."""
    access = entry.data.get(CONF_ACCESS_TOKEN)
    refresh = entry.data.get(CONF_REFRESH_TOKEN)
    if not access and not refresh:
        raise ConfigEntryAuthFailed("Please log in to your Prusa account")

    async def _save_tokens(tokens: TokenSet) -> None:
        hass.config_entries.async_update_entry(
            entry,
            data={
                **entry.data,
                CONF_ACCESS_TOKEN: tokens.access_token,
                CONF_REFRESH_TOKEN: tokens.refresh_token,
            },
        )

    relogin = None
    email, password = entry.data.get(CONF_EMAIL), entry.data.get(CONF_PASSWORD)
    if email and password:

        async def relogin() -> TokenSet:
            session = async_create_clientsession(
                hass, auto_cleanup=False, cookie_jar=aiohttp.CookieJar()
            )
            try:
                tokens = await PrusaAccountLogin(session).async_login(email, password)
            finally:
                session.detach()
            if tokens is None:
                raise PrusaConnectAuthError(
                    "Two-factor authentication is required; please log in again"
                )
            return tokens

    return PrusaConnectClient(
        async_get_clientsession(hass),
        TokenSet(access or "", refresh),
        on_tokens=_save_tokens,
        relogin=relogin,
    )


async def async_unload_entry(hass: HomeAssistant, entry: PrusaConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def _async_register_frontend(hass: HomeAssistant) -> None:
    """Serve the bundled Lovelace card and load it on every dashboard."""
    if hass.data.get(f"{DOMAIN}_frontend"):
        return
    hass.data[f"{DOMAIN}_frontend"] = True
    frontend_dir = pathlib.Path(__file__).parent / "frontend"
    try:
        await hass.http.async_register_static_paths(
            [StaticPathConfig(URL_BASE, str(frontend_dir), True)]
        )
    except RuntimeError:
        _LOGGER.debug("Static path %s already registered", URL_BASE)
    add_extra_js_url(hass, f"{URL_BASE}/{CARD_FILENAME}?v={CARD_VERSION}")


def get_coordinator(hass: HomeAssistant, device_id: str) -> PrinterCoordinator:
    """Return the coordinator of a printer device."""
    from homeassistant.exceptions import ServiceValidationError
    from homeassistant.helpers import device_registry as dr

    device = dr.async_get(hass).async_get(device_id)
    if device is None:
        raise ServiceValidationError(f"Unknown device {device_id}")
    printer_id = next((i[1] for i in device.identifiers if i[0] == DOMAIN), None)
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is not ConfigEntryState.LOADED:
            continue
        runtime: Any = getattr(entry, "runtime_data", None)
        if runtime and printer_id in runtime.coordinators:
            return runtime.coordinators[printer_id]
    raise ServiceValidationError("This device is not a loaded Prusa Connect printer")
