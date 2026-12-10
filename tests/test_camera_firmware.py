"""Camera settings (signalling server + protobuf) and printer firmware updates."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
import io
from unittest.mock import patch

from PIL import Image
import pytest

from homeassistant.components.camera import CameraEntityFeature, async_get_image
from homeassistant.components.update import UpdateEntityFeature
from homeassistant.const import ATTR_ENTITY_ID, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er

from conftest import cloud_entry, setup_entry
from custom_components.prusa_connect.camera_control import (
    CAMERA_TO_SERVER,
    CAMERA_TRIGGER,
    CLIENT_AUTHENTICATION,
    SERVER_TO_CAMERA,
    SocketIOConnection,
    parse_features,
    pb_decode,
    pb_encode,
)
from helpers import coordinator, get_device, state
from mock_prusa import UUID_CORE, UUID_MK4, MockPrusa

DOMAIN = "prusa_connect"


def cam_entity(hass: HomeAssistant, platform: str, key: str) -> str:
    eid = er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"camera_11_{key}")
    assert eid, f"no {platform} camera_11_{key}"
    return eid


async def wait_for(hass: HomeAssistant, predicate: Callable[[], bool], timeout: float = 5) -> None:
    for _ in range(int(timeout / 0.05)):
        await hass.async_block_till_done()
        if predicate():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("condition not met in time")


def _configs(mock: MockPrusa) -> list[dict]:
    return [m for k, m in mock.camera_messages if k == "configuration"]


def _available(hass: HomeAssistant, platform: str, key: str) -> Callable[[], bool]:
    def check() -> bool:
        eid = er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"camera_11_{key}")
        st = hass.states.get(eid) if eid else None
        return st is not None and st.state not in (STATE_UNAVAILABLE, "unknown")

    return check


# -- protobuf / Socket.IO framing ---------------------------------------------------


def test_protobuf_matches_web_app_encoding() -> None:
    """Byte layout produced by the Connect web app's encoders (field-number order)."""
    msg = {"system": {}, "camera_token": "tok", "control": {"camera_mode": 3}}
    assert pb_encode(SERVER_TO_CAMERA, msg) == bytes.fromhex("1a022003" "2200" "3203746f6b")
    assert pb_encode(CAMERA_TRIGGER, {"camera_token": "tok", "get_status": 1}) == bytes.fromhex(
        "0801" "5a03746f6b"
    )
    auth = pb_encode(
        CLIENT_AUTHENTICATION, {"camera_token": "t", "client_type": "client", "client_jwt_token": "j"}
    )
    assert auth == b"\x0a\x01t\x12\x06client\x1a\x01j"
    assert pb_decode(SERVER_TO_CAMERA, bytes.fromhex("1a022003" "2200" "3203746f6b")) == msg


def test_protobuf_status_roundtrip() -> None:
    status = {
        "timelapse": {"enable": 1, "video_fps": 24.0},
        "sensors": {"temperature": 23.5, "humidity": 40},
        "timestamp": 1_765_000_000_123,
        "system": {"sd_card": {"free": 8 * 1024**3}, "rtsp_server": {"url": "rtsp://x"}},
    }
    assert pb_decode(CAMERA_TO_SERVER, pb_encode(CAMERA_TO_SERVER, status)) == status
    # Unknown fields are skipped, truncated data raises.
    assert pb_decode(CAMERA_TRIGGER, bytes.fromhex("f00701" "0801")) == {"get_status": 1}
    with pytest.raises(ValueError):
        pb_decode(CAMERA_TO_SERVER, bytes.fromhex("5a05ab"))


def test_socketio_packet_parsing() -> None:
    parse = SocketIOConnection._parse
    assert parse('51-["status",{"_placeholder":true,"num":0}]') == (
        "5", None, ["status", {"_placeholder": True, "num": 0}], 1
    )
    assert parse("37[0]") == ("3", 7, [0], 0)
    assert parse('2/cams,["x"]') == ("2", None, ["x"], 0)
    assert parse_features("SocketCom, IrMode") == {"SocketCom", "IrMode"}
    assert parse_features('["LightEn"]') == {"LightEn"}
    assert parse_features(["WiFi"]) == {"WiFi"}


# -- camera settings ----------------------------------------------------------------------


async def test_camera_settings(hass: HomeAssistant, mock_prusa: MockPrusa, cloud) -> None:
    await wait_for(hass, _available(hass, "select", "camera_mode"))

    # The client authenticated with the camera token + the account's access token.
    auth = mock_prusa.camera_auths[0]
    assert auth["camera_token"] == "camtoken" and auth["client_type"] == "client"
    assert auth["client_jwt_token"] in mock_prusa.access_tokens

    # Separate camera device below the printer, firmware from the camera.
    device = next(
        d for d in dr.async_entries_for_config_entry(dr.async_get(hass), cloud.entry_id)
        if (DOMAIN, "camera_11") in d.identifiers
    )
    assert device.via_device_id == get_device(hass, UUID_MK4).id
    assert device.sw_version == "1.4.2"

    mode = cam_entity(hass, "select", "camera_mode")
    assert hass.states.get(mode).state == "auto"
    assert hass.states.get(mode).attributes["options"] == ["auto", "day", "night"]
    assert hass.states.get(cam_entity(hass, "select", "video_quality")).state == "hd"
    assert hass.states.get(cam_entity(hass, "switch", "camera_light")).state == "off"
    assert hass.states.get(cam_entity(hass, "switch", "timelapse")).state == "off"
    stream = cam_entity(hass, "select", "stream_mode")
    assert hass.states.get(stream).state == "off"
    assert hass.states.get(stream).attributes["options"] == ["off", "rtsp", "webrtc"]
    assert hass.states.get(cam_entity(hass, "binary_sensor", "connection")).state == "on"
    assert float(hass.states.get(cam_entity(hass, "number", "snapshot_interval")).state) == 30
    assert float(hass.states.get(cam_entity(hass, "number", "speaker_volume")).state) == 50
    assert float(hass.states.get(cam_entity(hass, "sensor", "wifi_signal")).state) == 76
    assert float(hass.states.get(cam_entity(hass, "sensor", "sd_free")).state) == 8.0
    assert float(hass.states.get(cam_entity(hass, "sensor", "mcu_temperature")).state) == 41.5

    await hass.services.async_call(
        "select", "select_option", {ATTR_ENTITY_ID: mode, "option": "night"}, blocking=True
    )
    await wait_for(hass, lambda: len(_configs(mock_prusa)) == 1)
    config = _configs(mock_prusa)[-1]
    assert config == {"control": {"camera_mode": 3}, "system": {}, "camera_token": "camtoken"}
    assert hass.states.get(mode).state == "night"
    assert mock_prusa.camera_state["control"]["camera_mode"] == 3

    await hass.services.async_call(
        "switch", "turn_on", {ATTR_ENTITY_ID: cam_entity(hass, "switch", "camera_light")}, blocking=True
    )
    await wait_for(hass, lambda: len(_configs(mock_prusa)) == 2)
    assert mock_prusa.camera_state["control"]["camera_light"] == 1
    await hass.services.async_call(
        "number",
        "set_value",
        {ATTR_ENTITY_ID: cam_entity(hass, "number", "snapshot_interval"), "value": 15},
        blocking=True,
    )
    await wait_for(hass, lambda: len(_configs(mock_prusa)) == 3)
    assert mock_prusa.camera_state["control"]["snapshot_interval"] == 15
    await hass.services.async_call(
        "select",
        "select_option",
        {ATTR_ENTITY_ID: cam_entity(hass, "select", "video_quality"), "option": "fhd"},
        blocking=True,
    )
    await wait_for(hass, lambda: len(_configs(mock_prusa)) == 4)
    assert mock_prusa.camera_state["video"]["quality"] == 3

    # Timelapse: trigger + project name of the running job (like the web app).
    await hass.services.async_call(
        "switch", "turn_on", {ATTR_ENTITY_ID: cam_entity(hass, "switch", "timelapse")}, blocking=True
    )
    await wait_for(hass, lambda: len(_configs(mock_prusa)) == 5)
    triggers = [m for k, m in mock_prusa.camera_messages if k == "trigger" and "set_timelapse_enable" in m]
    assert triggers[-1]["set_timelapse_enable"] == 1
    names = [m["control"]["printing_job_name"] for k, m in mock_prusa.camera_messages
             if k == "configuration" and "printing_job_name" in (m.get("control") or {})]
    assert names[-1].startswith("benchy_")

    # RTSP on -> the HA camera can stream it.
    camera_eid = state(hass, "camera", UUID_MK4, "camera_11").entity_id
    assert not hass.states.get(camera_eid).attributes["supported_features"] & CameraEntityFeature.STREAM
    await hass.services.async_call(
        "select", "select_option", {ATTR_ENTITY_ID: stream, "option": "rtsp"}, blocking=True
    )
    await wait_for(hass, lambda: len(_configs(mock_prusa)) == 6)
    assert _configs(mock_prusa)[-1]["control"] == {"rtsp_server_mode": 2}
    await wait_for(hass, lambda: hass.states.get(stream).attributes["rtsp_url"] == "rtsp://192.168.1.60:554/live")
    assert hass.states.get(stream).state == "rtsp"
    assert hass.states.get(camera_eid).attributes["supported_features"] & CameraEntityFeature.STREAM
    assert hass.states.get(camera_eid).attributes["settings"] is True

    await hass.services.async_call(
        "button", "press", {ATTR_ENTITY_ID: cam_entity(hass, "button", "reboot")}, blocking=True
    )
    await wait_for(hass, lambda: any("start_device_reboot" in m for _k, m in mock_prusa.camera_messages))
    assert ("trigger", {"start_device_reboot": 1, "camera_token": "camtoken"}) in mock_prusa.camera_messages
    await hass.services.async_call(
        "button", "press", {ATTR_ENTITY_ID: cam_entity(hass, "button", "take_snapshot")}, blocking=True
    )
    await wait_for(hass, lambda: any("get_snapshot" in m for _k, m in mock_prusa.camera_messages))
    assert ("trigger", {"get_snapshot": 1, "camera_token": "camtoken"}) in mock_prusa.camera_messages


async def test_camera_pan_tilt(hass: HomeAssistant, mock_prusa: MockPrusa, cloud) -> None:
    """Pan & tilt buttons move the camera by the chosen step, like Connect's PAN & TILT pad."""
    await wait_for(hass, _available(hass, "select", "pan_tilt_step"))
    await wait_for(hass, _available(hass, "select", "camera_mode"))  # camera connected
    step = cam_entity(hass, "select", "pan_tilt_step")
    assert hass.states.get(step).state == "30"
    assert "90" in hass.states.get(step).attributes["options"]

    await hass.services.async_call("button", "press", {ATTR_ENTITY_ID: cam_entity(hass, "button", "pan_left")}, blocking=True)
    await wait_for(hass, lambda: len(_configs(mock_prusa)) == 1)
    assert _configs(mock_prusa)[-1] == {
        "control": {"rotation": {"direction": 1, "angle": 30}},
        "system": {},
        "camera_token": "camtoken",
    }

    await hass.services.async_call("select", "select_option", {ATTR_ENTITY_ID: step, "option": "5"}, blocking=True)
    assert hass.states.get(step).state == "5"
    for key, direction in (("pan_right", 2), ("tilt_up", 3), ("tilt_down", 4)):
        await hass.services.async_call("button", "press", {ATTR_ENTITY_ID: cam_entity(hass, "button", key)}, blocking=True)
        await wait_for(hass, lambda d=direction: _configs(mock_prusa)[-1]["control"].get("rotation", {}).get("direction") == d)
        assert _configs(mock_prusa)[-1]["control"]["rotation"]["angle"] == 5


async def test_camera_offline_and_unload(hass: HomeAssistant, mock_prusa: MockPrusa) -> None:
    mock_prusa.camera_online = False
    entry = await setup_entry(hass, cloud_entry(mock_prusa))
    manager = entry.runtime_data.cameras
    controller = manager.get("11")
    await wait_for(hass, lambda: controller.connected)
    assert not controller.camera_online
    # Only the GraphQL feature list (SocketCom) is known: no setting entities yet.
    assert er.async_get(hass).async_get_entity_id("select", DOMAIN, "camera_11_camera_mode") is None
    with pytest.raises(Exception, match="offline"):
        await controller.async_set_mode("day")

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert not controller.connected


async def test_camera_without_socket_support(hass: HomeAssistant, mock_prusa: MockPrusa) -> None:
    mock_prusa.cameras[UUID_MK4][0]["features"] = []
    entry = await setup_entry(hass, cloud_entry(mock_prusa))
    assert entry.runtime_data.cameras.controllers == {}
    assert mock_prusa.sio_connections == 0
    # Rotation (stored by Connect) still exists.
    assert er.async_get(hass).async_get_entity_id("select", DOMAIN, "camera_11_rotation")


async def test_camera_rotation(hass: HomeAssistant, mock_prusa: MockPrusa, cloud) -> None:
    buffer = io.BytesIO()
    Image.new("RGB", (4, 2), "red").save(buffer, format="JPEG")
    mock_prusa.snapshot = buffer.getvalue()
    rotation = cam_entity(hass, "select", "rotation")
    assert hass.states.get(rotation).state == "0"

    await hass.services.async_call(
        "select", "select_option", {ATTR_ENTITY_ID: rotation, "option": "90"}, blocking=True
    )
    assert mock_prusa.rotations == [("11", 90)]
    assert hass.states.get(rotation).state == "90"

    camera_eid = state(hass, "camera", UUID_MK4, "camera_11").entity_id
    image = await async_get_image(hass, camera_eid)
    with Image.open(io.BytesIO(image.content)) as img:
        assert img.size == (2, 4)


# -- firmware --------------------------------------------------------------------------


async def test_firmware_update_entity(hass: HomeAssistant, mock_prusa: MockPrusa, cloud) -> None:
    core = state(hass, "update", UUID_CORE, "firmware_update")
    assert core.state == "on"
    assert core.attributes["installed_version"] == "6.4.0+11974"
    assert core.attributes["latest_version"] == "6.5.0"
    assert core.attributes["release_url"] == "https://help.prusa3d.com/downloads/core-one"
    assert core.attributes["supported_features"] & UpdateEntityFeature.INSTALL
    assert core.attributes["support_state"] == "outdated"

    mk4 = state(hass, "update", UUID_MK4, "firmware_update")
    assert mk4.state == "off"
    assert not mk4.attributes["supported_features"] & UpdateEntityFeature.INSTALL  # no fw_update


async def test_firmware_install(hass: HomeAssistant, mock_prusa: MockPrusa, cloud) -> None:
    eid = state(hass, "update", UUID_CORE, "firmware_update").entity_id
    with patch("custom_components.prusa_connect.coordinator.FIRMWARE_POLL_SECONDS", 0):
        await hass.services.async_call("update", "install", {ATTR_ENTITY_ID: eid}, blocking=True)

    assert mock_prusa.firmware_downloads == [
        {"team_id": 9, "hash": "fwhash65", "path": "/usb/COREONE_firmware_6.5.0.bbf"}
    ]
    assert (UUID_CORE, "FLASH", {"path": "/usb/COREONE_firmware_6.5.0.bbf"}) in mock_prusa.commands
    await coordinator(cloud, UUID_CORE).async_refresh()
    await hass.async_block_till_done()
    st = hass.states.get(eid)
    assert st.state == "off"
    assert st.attributes["installed_version"] == "6.5.0+12000"
    assert st.attributes["in_progress"] is False


async def test_firmware_install_needs_idle_printer(hass: HomeAssistant, mock_prusa: MockPrusa, cloud) -> None:
    mock_prusa.printers[UUID_CORE]["connect_state"] = mock_prusa.printers[UUID_CORE]["printer_state"] = "PRINTING"
    eid = state(hass, "update", UUID_CORE, "firmware_update").entity_id
    with (
        patch("custom_components.prusa_connect.coordinator.FIRMWARE_POLL_SECONDS", 0),
        pytest.raises(Exception, match="once the printer is idle"),
    ):
        await hass.services.async_call("update", "install", {ATTR_ENTITY_ID: eid}, blocking=True)
    assert mock_prusa.firmware_downloads  # transferred ...
    assert not [c for c in mock_prusa.commands if c[1] == "FLASH"]  # ... but not flashed
    assert hass.states.get(eid).attributes["in_progress"] is False


async def test_camera_live_view_relay(hass: HomeAssistant, mock_prusa: MockPrusa, cloud, hass_ws_client) -> None:
    await wait_for(hass, _available(hass, "select", "stream_mode"))
    camera = state(hass, "camera", UUID_MK4, "camera_11")
    assert camera.attributes["live"] is True

    client = await hass_ws_client(hass)
    await client.send_json({"id": 1, "type": "prusa_connect/camera_live", "camera_id": "11"})
    result = await client.receive_json()
    assert result["success"], result

    # WebRTC mode was switched on first (the camera runs one stream at a time).
    assert {"webrtc_mode": 1} in [c.get("control") for c in _configs(mock_prusa)]
    request = mock_prusa.webrtc_messages[0]
    assert request["message_type"] == 1 and request["client_type"] == 2 and request["fingerprint"] == "sio"
    servers = request["ice_configuration"]["ice_servers"]
    assert servers[0] == {
        "endpoints": [{"scheme_type": 2, "address": "turn.example.com", "port": 3478, "transport_protocol": 1}],
        "username": "u1",
        "credential": "secret",
    }
    assert [e["address"] for srv in servers[1:] for e in srv["endpoints"]] == ["stun1.example.com", "stun2.example.com"]

    events = [(await client.receive_json())["event"] for _ in range(3)]
    assert events[0]["type"] == "config"
    assert len(events[0]["configuration"]["iceServers"]) == 2  # TURN + trimmed STUN
    assert events[1] == {"type": "offer", "sdp": "v=0 camera-offer"}
    assert events[2] == {"type": "candidate", "candidate": "candidate:1 1 udp 1 10.0.0.5 5000 typ host", "mid": "0"}

    await client.send_json(
        {"id": 2, "type": "prusa_connect/camera_live_signal", "camera_id": "11", "kind": "answer", "sdp": "v=0 browser-answer"}
    )
    assert (await client.receive_json())["success"]
    await client.send_json(
        {"id": 3, "type": "prusa_connect/camera_live_signal", "camera_id": "11", "kind": "candidate",
         "candidate": "candidate:2 1 udp 1 192.168.1.9 6000 typ host", "mid": "0"}
    )
    assert (await client.receive_json())["success"]
    await wait_for(hass, lambda: len(mock_prusa.webrtc_messages) == 3)
    answer, candidate = mock_prusa.webrtc_messages[1:]
    assert answer["message_type"] == 2 and answer["sdp"] == {"candidate": "v=0 browser-answer"}
    assert candidate["message_type"] == 4
    assert candidate["sdp"] == {"candidate": "a=candidate:2 1 udp 1 192.168.1.9 6000 typ host", "mid": "0"}

    await client.send_json({"id": 4, "type": "prusa_connect/camera_live", "camera_id": "nope"})
    assert not (await client.receive_json())["success"]


async def test_old_rtsp_switch_is_removed(hass: HomeAssistant, mock_prusa: MockPrusa) -> None:
    entry = cloud_entry(mock_prusa)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    registry.async_get_or_create("switch", DOMAIN, "camera_11_rtsp_stream", config_entry=entry)
    assert registry.async_get_entity_id("switch", DOMAIN, "camera_11_rtsp_stream")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert registry.async_get_entity_id("switch", DOMAIN, "camera_11_rtsp_stream") is None
