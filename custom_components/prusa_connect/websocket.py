"""WebSocket commands for the card: camera live view (WebRTC signalling relay).

Prusa cameras stream WebRTC like in the Connect web app: the camera makes the
offer, the browser answers. Home Assistant relays the signalling through the
camera signalling connection it already holds; the video itself flows
directly (or through Prusa's TURN servers) between camera and browser.
"""
from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError

from .camera_control import CameraController
from .const import DOMAIN


@callback
def async_register_websocket(hass: HomeAssistant) -> None:
    websocket_api.async_register_command(hass, ws_camera_live)
    websocket_api.async_register_command(hass, ws_camera_live_signal)


def _controller(hass: HomeAssistant, camera_id: str) -> CameraController:
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is not ConfigEntryState.LOADED:
            continue
        manager = getattr(getattr(entry, "runtime_data", None), "cameras", None)
        controller = manager.get(camera_id) if manager else None
        if controller is not None:
            return controller
    raise HomeAssistantError("This camera has no live view through Prusa Connect")


@websocket_api.websocket_command(
    {vol.Required("type"): "prusa_connect/camera_live", vol.Required("camera_id"): str}
)
@websocket_api.async_response
async def ws_camera_live(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """Start a live session; streams ``config``, ``offer`` and ``candidate`` events."""
    try:
        controller = _controller(hass, msg["camera_id"])
    except HomeAssistantError as err:
        connection.send_error(msg["id"], "not_found", str(err))
        return

    pending: list[dict[str, Any]] | None = []

    @callback
    def forward(event: dict[str, Any]) -> None:
        if pending is not None:
            pending.append(event)
        else:
            connection.send_message(websocket_api.event_message(msg["id"], event))

    try:
        config = await controller.async_start_webrtc(forward)
    except HomeAssistantError as err:
        connection.send_error(msg["id"], "live_failed", str(err))
        return

    @callback
    def unsubscribe() -> None:
        if controller._webrtc_handler is not None:  # noqa: SLF001
            controller.stop_webrtc()

    connection.subscriptions[msg["id"]] = unsubscribe
    connection.send_result(msg["id"])
    events, pending = [{"type": "config", "configuration": config}, *pending], None
    for event in events:
        connection.send_message(websocket_api.event_message(msg["id"], event))


@websocket_api.websocket_command(
    {
        vol.Required("type"): "prusa_connect/camera_live_signal",
        vol.Required("camera_id"): str,
        vol.Required("kind"): vol.In(["answer", "candidate"]),
        vol.Optional("sdp"): str,
        vol.Optional("candidate"): str,
        vol.Optional("mid"): vol.Any(str, None),
    }
)
@websocket_api.async_response
async def ws_camera_live_signal(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """Send the browser's answer / ICE candidates to the camera."""
    try:
        controller = _controller(hass, msg["camera_id"])
        await controller.async_send_webrtc(
            msg["kind"], sdp=msg.get("sdp"), candidate=msg.get("candidate"), mid=msg.get("mid")
        )
    except HomeAssistantError as err:
        connection.send_error(msg["id"], "signal_failed", str(err))
        return
    connection.send_result(msg["id"])
