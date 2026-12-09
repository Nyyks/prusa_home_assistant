"""Diagnostics for Prusa Connect (raw API payloads, secrets redacted)."""
from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import CONF_ACCESS_TOKEN, CONF_API_KEY, CONF_EMAIL, CONF_PASSWORD, CONF_REFRESH_TOKEN

TO_REDACT = {
    CONF_ACCESS_TOKEN,
    CONF_REFRESH_TOKEN,
    CONF_PASSWORD,
    CONF_EMAIL,
    CONF_API_KEY,
    "api_key",
    "prusalink_api_key",
    "prusaconnect_api_key",
    "slicer_token",
    "token",
    "sn",
    "serial",
    "network_info",
    "owner",
    "lastSnapshotUrl",
    "webcamUrl",
    "digest",
    "username",
    "camera_token",
    "fingerprint",
    "ssid",
    "mac",
    "ipv4",
    "ipv6",
    "url",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    runtime = getattr(entry, "runtime_data", None)
    printers: dict[str, Any] = {}
    for index, coordinator in enumerate((runtime.coordinators if runtime else {}).values()):
        data = coordinator.data
        printers[f"printer_{index + 1}"] = {
            "last_update_success": coordinator.last_update_success,
            "printer": data.printer,
            "job": data.job,
            "job_detail": data.job_detail,
            "queue": data.queue,
            "history": data.history[:3],
            "cameras": data.cameras,
            "supported_commands": data.supported_commands,
        }
    cameras: dict[str, Any] = {}
    manager = getattr(runtime, "cameras", None) if runtime else None
    for index, controller in enumerate((manager.controllers if manager else {}).values()):
        cameras[f"camera_{index + 1}"] = {
            "connected": controller.connected,
            "camera_online": controller.camera_online,
            "last_error": controller.last_error,
            "features": sorted(controller.features),
            "info": controller.info,
            "status": controller.status,
        }
    return async_redact_data(
        {
            "entry": dict(entry.data),
            "options": dict(entry.options),
            "printers": printers,
            "camera_settings": cameras,
        },
        TO_REDACT,
    )
