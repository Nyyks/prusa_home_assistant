"""Actions: motion, queue, files, cancel object, dialogs, raw commands."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from helpers import coordinator, device_id, state
from mock_prusa import UUID_CORE, UUID_MK4, MockPrusa

DOMAIN = "prusa_connect"


async def call(hass, service, data, response=False):
    result = await hass.services.async_call(DOMAIN, service, data, blocking=True, return_response=response)
    await hass.async_block_till_done()
    return result


async def test_motion(hass: HomeAssistant, mock_prusa: MockPrusa, cloud) -> None:
    core = device_id(hass, UUID_CORE)
    await call(hass, "move", {"device_id": core, "x": 10, "y": -5})
    assert mock_prusa.commands[-1] == (UUID_CORE, "MOVE", {"feedrate": 3000, "x": 10.0, "y": -5.0})
    await call(hass, "move", {"device_id": core, "z": 1.5, "feedrate": 300})
    assert mock_prusa.commands[-1] == (UUID_CORE, "MOVE_Z", {"feedrate": 300, "distance": 1.5})
    await call(hass, "home", {"device_id": core, "axis": "z"})
    assert mock_prusa.commands[-1] == (UUID_CORE, "HOME", {"axis": "Z"})
    await call(hass, "extrude", {"device_id": core, "length": -2})
    assert mock_prusa.commands[-1] == (UUID_CORE, "MOVE_E", {"length": -2.0, "feedrate": 100})
    with pytest.raises(ServiceValidationError):
        await call(hass, "move", {"device_id": core})

    # MK4 printer type defines its own default feedrates
    mk4 = device_id(hass, UUID_MK4)
    await call(hass, "move", {"device_id": mk4, "x": 1, "z": 1})
    assert mock_prusa.commands[-2:] == [
        (UUID_MK4, "MOVE", {"feedrate": 2400, "x": 1.0}),
        (UUID_MK4, "MOVE_Z", {"feedrate": 480, "distance": 1.0}),
    ]


async def test_queue(hass: HomeAssistant, mock_prusa: MockPrusa, cloud) -> None:
    mk4 = device_id(hass, UUID_MK4)
    start = datetime(2026, 12, 24, 8, 0, tzinfo=timezone.utc)
    await call(hass, "queue_add", {"device_id": mk4, "path": "/usb/gear.bgcode", "start_at": start.isoformat()})
    assert mock_prusa.queue_calls[-1] == (
        "add", UUID_MK4, {"path": "/usb/gear.bgcode", "position": -1, "set_ready": False, "wait_until": int(start.timestamp())},
    )
    assert state(hass, "sensor", UUID_MK4, "queue").state == "3"

    await call(hass, "queue_move", {"device_id": mk4, "job_id": 502, "position": 0})
    assert mock_prusa.queue_calls[-1] == ("move", UUID_MK4, (502, 0))
    assert [j["id"] for j in state(hass, "sensor", UUID_MK4, "queue").attributes["jobs"]][:2] == [502, 501]

    await call(hass, "queue_retry", {"device_id": mk4, "job_id": 501})
    assert mock_prusa.queue_calls[-1] == ("retry", UUID_MK4, 501)
    await call(hass, "queue_remove", {"device_id": mk4, "job_id": 501})
    assert mock_prusa.queue_calls[-1] == ("remove", UUID_MK4, 501)
    assert state(hass, "sensor", UUID_MK4, "queue").state == "2"

    with pytest.raises(HomeAssistantError, match="Job not found"):
        await call(hass, "queue_remove", {"device_id": mk4, "job_id": 9999})

    await call(hass, "queue_clear", {"device_id": mk4})
    assert state(hass, "sensor", UUID_MK4, "queue").state == "0"


async def test_files_and_print(hass: HomeAssistant, mock_prusa: MockPrusa, cloud) -> None:
    core = device_id(hass, UUID_CORE)
    result = await call(hass, "list_files", {"device_id": core}, response=True)
    assert result["storages"] == [{"name": "USB", "path": "/usb", "type": "USB", "read_only": False, "free_space": 1000}]
    assert [f["type"] for f in result["files"]] == ["FOLDER", "PRINT_FILE"]
    benchy = result["files"][1]
    assert benchy["path"] == "/usb/benchy.bgcode"
    assert benchy["material"] == "PLA"
    assert benchy["estimated_print_time"] == 3600
    sub = await call(hass, "list_files", {"device_id": core, "path": "/usb/parts"}, response=True)
    assert sub["files"][0]["path"] == "/usb/parts/gear.bgcode"

    await call(hass, "print_file", {"device_id": core, "path": "/usb/benchy.bgcode"})
    assert mock_prusa.queue_calls[-1] == ("add", UUID_CORE, {"path": "/usb/benchy.bgcode", "position": 0, "set_ready": True})


async def test_cancel_object(hass: HomeAssistant, mock_prusa: MockPrusa, cloud) -> None:
    await call(hass, "cancel_object", {"device_id": device_id(hass, UUID_MK4), "object_id": 0})
    assert mock_prusa.commands[-1] == (UUID_MK4, "CANCEL_OBJECT", {"object_id": 0})


async def test_dialog_action(hass: HomeAssistant, mock_prusa: MockPrusa, cloud) -> None:
    mk4 = device_id(hass, UUID_MK4)
    with pytest.raises(ServiceValidationError):
        await call(hass, "dialog_action", {"device_id": mk4, "button": "Continue"})
    mock_prusa.printers[UUID_MK4]["dialog_info"] = {"id": 3, "title": "Runout", "buttons": ["Continue", "Abort"]}
    await coordinator(cloud, UUID_MK4).async_refresh()
    with pytest.raises(ServiceValidationError, match="Continue, Abort"):
        await call(hass, "dialog_action", {"device_id": mk4, "button": "Retry"})
    await call(hass, "dialog_action", {"device_id": mk4, "button": "continue"})
    assert mock_prusa.commands[-1] == (UUID_MK4, "DIALOG_ACTION", {"dialog_id": 3, "button": "Continue"})


async def test_send_command(hass: HomeAssistant, mock_prusa: MockPrusa, cloud) -> None:
    core = device_id(hass, UUID_CORE)
    result = await call(
        hass, "send_command", {"device_id": core, "command": "set_nozzle_temperature", "kwargs": {"nozzle_temperature": 200}}, response=True
    )
    assert result == {"result": {"event": {"event": "FINISHED"}}}
    assert mock_prusa.commands[-1] == (UUID_CORE, "SET_NOZZLE_TEMPERATURE", {"nozzle_temperature": 200})
    with pytest.raises(HomeAssistantError, match="requires the argument"):
        await call(hass, "send_command", {"device_id": core, "command": "SET_SPEED"})
    with pytest.raises(HomeAssistantError, match="does not support"):
        await call(hass, "send_command", {"device_id": core, "command": "SELF_DESTRUCT"})


async def test_unknown_device(hass: HomeAssistant, mock_prusa: MockPrusa, cloud) -> None:
    with pytest.raises(ServiceValidationError):
        await call(hass, "home", {"device_id": "nope"})
