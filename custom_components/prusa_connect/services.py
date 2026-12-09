"""Actions (services) of the Prusa Connect integration."""
from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.util import dt as dt_util

from .const import DOMAIN

ATTR_DEVICE_ID = "device_id"

DEVICE = {vol.Required(ATTR_DEVICE_ID): cv.string}

SCHEMAS: dict[str, vol.Schema] = {
    "send_command": vol.Schema(
        {
            **DEVICE,
            vol.Required("command"): vol.All(cv.string, vol.Upper),
            vol.Optional("kwargs", default={}): vol.Any(dict, None),
        }
    ),
    "move": vol.Schema(
        {
            **DEVICE,
            vol.Optional("x"): vol.Coerce(float),
            vol.Optional("y"): vol.Coerce(float),
            vol.Optional("z"): vol.Coerce(float),
            vol.Optional("feedrate"): vol.All(vol.Coerce(int), vol.Range(min=1)),
        }
    ),
    "home": vol.Schema(
        {**DEVICE, vol.Optional("axis", default="XYZ"): vol.All(cv.string, vol.Upper, vol.Match(r"^[XYZ]{1,3}$"))}
    ),
    "extrude": vol.Schema(
        {
            **DEVICE,
            vol.Required("length"): vol.Coerce(float),
            vol.Optional("feedrate", default=100): vol.All(vol.Coerce(int), vol.Range(min=1)),
        }
    ),
    "print_file": vol.Schema({**DEVICE, vol.Required("path"): cv.string}),
    "queue_add": vol.Schema(
        {
            **DEVICE,
            vol.Required("path"): cv.string,
            vol.Optional("position", default=-1): vol.Coerce(int),
            vol.Optional("set_ready", default=False): cv.boolean,
            vol.Optional("start_at"): cv.datetime,
        }
    ),
    "queue_remove": vol.Schema({**DEVICE, vol.Required("job_id"): vol.Coerce(int)}),
    "queue_move": vol.Schema(
        {**DEVICE, vol.Required("job_id"): vol.Coerce(int), vol.Required("position"): vol.Coerce(int)}
    ),
    "queue_retry": vol.Schema({**DEVICE, vol.Required("job_id"): vol.Coerce(int)}),
    "queue_clear": vol.Schema(DEVICE),
    "cancel_object": vol.Schema({**DEVICE, vol.Required("object_id"): vol.Coerce(int)}),
    "dialog_action": vol.Schema({**DEVICE, vol.Required("button"): cv.string}),
    "list_files": vol.Schema({**DEVICE, vol.Optional("path"): cv.string}),
}


def _coordinator(hass: HomeAssistant, call: ServiceCall):
    from . import get_coordinator

    return get_coordinator(hass, call.data[ATTR_DEVICE_ID])


def _cloud(hass: HomeAssistant, call: ServiceCall):
    coordinator = _coordinator(hass, call)
    if coordinator.is_local:
        raise ServiceValidationError(
            f"{call.service} needs a Prusa Connect (cloud) connection"
        )
    return coordinator


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the integration's actions."""
    if hass.services.has_service(DOMAIN, "send_command"):
        return

    async def send_command(call: ServiceCall) -> ServiceResponse:
        result = await _coordinator(hass, call).async_command(
            call.data["command"], call.data.get("kwargs") or {}
        )
        return {"result": result} if call.return_response else None

    async def move(call: ServiceCall) -> None:
        coordinator = _cloud(hass, call)
        x, y, z = call.data.get("x"), call.data.get("y"), call.data.get("z")
        if x is None and y is None and z is None:
            raise ServiceValidationError("Give at least one of x, y or z (relative mm)")
        data = coordinator.data
        if x is not None or y is not None:
            default = data.type_param("feedrate_x").get("default") or 3000
            kwargs: dict[str, Any] = {"feedrate": call.data.get("feedrate", default)}
            if x is not None:
                kwargs["x"] = x
            if y is not None:
                kwargs["y"] = y
            await coordinator.async_command("MOVE", kwargs)
        if z is not None:
            default = data.type_param("feedrate_z").get("default") or 600
            await coordinator.async_command(
                "MOVE_Z", {"feedrate": call.data.get("feedrate", default), "distance": z}
            )

    async def home(call: ServiceCall) -> None:
        await _cloud(hass, call).async_command("HOME", {"axis": call.data["axis"]})

    async def extrude(call: ServiceCall) -> None:
        await _cloud(hass, call).async_command(
            "MOVE_E", {"length": call.data["length"], "feedrate": call.data["feedrate"]}
        )

    async def print_file(call: ServiceCall) -> None:
        await _coordinator(hass, call).async_print_file(call.data["path"])

    async def queue_add(call: ServiceCall) -> None:
        start_at = call.data.get("start_at")
        wait_until = None
        if start_at is not None:
            if start_at.tzinfo is None:
                start_at = start_at.replace(tzinfo=dt_util.get_default_time_zone())
            wait_until = int(dt_util.as_timestamp(start_at))
        await _cloud(hass, call).async_queue(
            "add",
            path=call.data["path"],
            position=call.data["position"],
            set_ready=call.data["set_ready"],
            wait_until=wait_until,
        )

    async def queue_remove(call: ServiceCall) -> None:
        await _cloud(hass, call).async_queue("remove", job_id=call.data["job_id"])

    async def queue_move(call: ServiceCall) -> None:
        await _cloud(hass, call).async_queue(
            "move", job_id=call.data["job_id"], position=call.data["position"]
        )

    async def queue_retry(call: ServiceCall) -> None:
        await _cloud(hass, call).async_queue("retry", job_id=call.data["job_id"])

    async def queue_clear(call: ServiceCall) -> None:
        await _cloud(hass, call).async_queue("clear")

    async def cancel_object(call: ServiceCall) -> None:
        await _cloud(hass, call).async_command(
            "CANCEL_OBJECT", {"object_id": call.data["object_id"]}
        )

    async def dialog_action(call: ServiceCall) -> None:
        coordinator = _cloud(hass, call)
        dialog = coordinator.data.dialog
        if not dialog:
            raise ServiceValidationError("The printer is not showing a dialog")
        buttons = [str(b) for b in dialog.get("buttons") or []]
        button = call.data["button"]
        match = next((b for b in buttons if b.lower() == button.lower()), None)
        if buttons and match is None:
            raise ServiceValidationError(
                f"Unknown button {button!r}; available: {', '.join(buttons)}"
            )
        await coordinator.async_command(
            "DIALOG_ACTION", {"dialog_id": dialog.get("id"), "button": match or button}
        )

    async def list_files(call: ServiceCall) -> ServiceResponse:
        return await _coordinator(hass, call).async_list_files(call.data.get("path"))

    handlers = {
        "send_command": (send_command, SupportsResponse.OPTIONAL),
        "move": (move, SupportsResponse.NONE),
        "home": (home, SupportsResponse.NONE),
        "extrude": (extrude, SupportsResponse.NONE),
        "print_file": (print_file, SupportsResponse.NONE),
        "queue_add": (queue_add, SupportsResponse.NONE),
        "queue_remove": (queue_remove, SupportsResponse.NONE),
        "queue_move": (queue_move, SupportsResponse.NONE),
        "queue_retry": (queue_retry, SupportsResponse.NONE),
        "queue_clear": (queue_clear, SupportsResponse.NONE),
        "cancel_object": (cancel_object, SupportsResponse.NONE),
        "dialog_action": (dialog_action, SupportsResponse.NONE),
        "list_files": (list_files, SupportsResponse.ONLY),
    }
    for name, (handler, supports) in handlers.items():
        hass.services.async_register(
            DOMAIN, name, handler, schema=SCHEMAS[name], supports_response=supports
        )

