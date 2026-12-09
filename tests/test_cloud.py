"""Cloud (Prusa Connect) setup, entities, commands and token handling."""
from __future__ import annotations

from homeassistant.components.camera import async_get_image
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_ENTITY_ID, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant

from conftest import cloud_entry, setup_entry
from helpers import coordinator, entity_id, get_device, state
from mock_prusa import JPEG, PNG, UUID_CORE, UUID_MK4, MockPrusa


async def test_setup_creates_devices_and_sensors(hass: HomeAssistant, mock_prusa: MockPrusa, cloud) -> None:
    assert cloud.state is ConfigEntryState.LOADED
    device = get_device(hass, UUID_MK4)
    assert device.name == "Workshop MK4"
    assert device.model == "MK4"
    assert device.sw_version == "6.2.0"
    assert device.serial_number == "SN-MK4-0001"

    assert state(hass, "sensor", UUID_MK4, "status").state == "printing"
    assert float(state(hass, "sensor", UUID_MK4, "nozzle_temperature").state) == 214.6
    assert float(state(hass, "sensor", UUID_MK4, "bed_target_temperature").state) == 60
    assert float(state(hass, "sensor", UUID_MK4, "progress").state) == 42
    project = state(hass, "sensor", UUID_MK4, "project_name")
    assert project.state == "benchy.bgcode"
    assert project.attributes["job_id"] == 77
    assert project.attributes["cancelable_objects"] == [
        {"id": 0, "name": "Benchy 1", "canceled": False},
        {"id": 1, "name": "Benchy 2", "canceled": True},
    ]
    assert state(hass, "sensor", UUID_MK4, "material").state == "PETG"
    assert float(state(hass, "sensor", UUID_MK4, "z_height").state) == 2.4
    assert float(state(hass, "sensor", UUID_MK4, "flow").state) == 95

    queue = state(hass, "sensor", UUID_MK4, "queue")
    assert queue.state == "2"
    assert [j["id"] for j in queue.attributes["jobs"]] == [501, 502]
    assert queue.attributes["jobs"][0]["material"] == "PETG"

    last = state(hass, "sensor", UUID_MK4, "last_job")
    assert last.state == "completed"
    assert last.attributes["jobs"][1]["state"] == "stopped"

    assert state(hass, "binary_sensor", UUID_MK4, "online").state == "on"
    assert state(hass, "binary_sensor", UUID_MK4, "printing").state == "on"
    assert state(hass, "binary_sensor", UUID_MK4, "attention_required").state == "off"
    assert state(hass, "sensor", UUID_MK4, "time_remaining").state not in ("unknown", STATE_UNAVAILABLE)
    assert state(hass, "sensor", UUID_MK4, "print_end").state not in ("unknown", STATE_UNAVAILABLE)

    # Idle CORE One with a chamber
    assert state(hass, "sensor", UUID_CORE, "status").state == "idle"
    assert float(state(hass, "sensor", UUID_CORE, "chamber_temperature").state) == 28
    assert state(hass, "sensor", UUID_CORE, "project_name").state == "unknown"
    assert state(hass, "sensor", UUID_CORE, "progress").state == "unknown"


async def test_buttons_availability_and_commands(hass: HomeAssistant, mock_prusa: MockPrusa, cloud) -> None:
    # MK4 printing: pause/stop available, resume/home not
    assert state(hass, "button", UUID_MK4, "pause").state != STATE_UNAVAILABLE
    assert state(hass, "button", UUID_MK4, "stop").state != STATE_UNAVAILABLE
    assert state(hass, "button", UUID_MK4, "resume").state == STATE_UNAVAILABLE
    assert state(hass, "button", UUID_MK4, "home_xy").state == STATE_UNAVAILABLE

    await hass.services.async_call(
        "button", "press", {ATTR_ENTITY_ID: entity_id(hass, "button", UUID_MK4, "pause")}, blocking=True
    )
    await hass.async_block_till_done()
    assert mock_prusa.commands[-1] == (UUID_MK4, "PAUSE_PRINT", {})
    assert state(hass, "sensor", UUID_MK4, "status").state == "paused"
    assert state(hass, "button", UUID_MK4, "resume").state != STATE_UNAVAILABLE
    assert state(hass, "button", UUID_MK4, "pause").state == STATE_UNAVAILABLE

    # CORE One idle: home / unload / set ready
    for key, command, kwargs in (
        ("home_xy", "HOME", {"axis": "XY"}),
        ("home_z", "HOME", {"axis": "Z"}),
        ("unload_filament", "UNLOAD_FILAMENT", {"filament": "PLA", "nozzle_temperature": 215, "bed_temperature": 60}),
        ("disable_steppers", "DISABLE_STEPPERS", {}),
        ("set_ready", "SET_PRINTER_READY", {}),
    ):
        await hass.services.async_call(
            "button", "press", {ATTR_ENTITY_ID: entity_id(hass, "button", UUID_CORE, key)}, blocking=True
        )
        await hass.async_block_till_done()
        assert mock_prusa.commands[-1] == (UUID_CORE, command, kwargs)
    # refreshes after commands are debounced; force one
    await coordinator(cloud, UUID_CORE).async_refresh()
    await hass.async_block_till_done()
    assert state(hass, "binary_sensor", UUID_CORE, "ready").state == "on"
    assert state(hass, "button", UUID_CORE, "cancel_ready").state != STATE_UNAVAILABLE


async def test_rejected_command_raises(hass: HomeAssistant, mock_prusa: MockPrusa, cloud) -> None:
    import pytest
    from homeassistant.exceptions import HomeAssistantError

    mock_prusa.reject_next_command = "PAUSE_PRINT"
    with pytest.raises(HomeAssistantError, match="Printer busy"):
        await hass.services.async_call(
            "button", "press", {ATTR_ENTITY_ID: entity_id(hass, "button", UUID_MK4, "pause")}, blocking=True
        )


async def test_numbers(hass: HomeAssistant, mock_prusa: MockPrusa, cloud) -> None:
    nozzle = state(hass, "number", UUID_MK4, "set_nozzle_temperature")
    assert float(nozzle.state) == 215
    assert nozzle.attributes["max"] == 290  # from printer type parameters
    assert state(hass, "number", UUID_MK4, "set_print_speed").attributes["max"] == 255

    async def set_value(printer, key, value):
        await hass.services.async_call(
            "number", "set_value",
            {ATTR_ENTITY_ID: entity_id(hass, "number", printer, key), "value": value},
            blocking=True,
        )
        await hass.async_block_till_done()

    await set_value(UUID_MK4, "set_nozzle_temperature", 230)
    assert mock_prusa.commands[-1] == (UUID_MK4, "SET_NOZZLE_TEMPERATURE", {"nozzle_temperature": 230})
    assert float(state(hass, "number", UUID_MK4, "set_nozzle_temperature").state) == 230
    await set_value(UUID_MK4, "set_bed_temperature", 70)
    assert mock_prusa.commands[-1] == (UUID_MK4, "SET_HEATBED_TEMPERATURE", {"bed_temperature": 70})
    await set_value(UUID_MK4, "set_print_speed", 150)
    assert mock_prusa.commands[-1] == (UUID_MK4, "SET_SPEED", {"speed": 150})
    await set_value(UUID_MK4, "set_flow", 105)
    assert mock_prusa.commands[-1] == (UUID_MK4, "SET_FLOW", {"flow": 105})

    # chamber controls only on the CORE One
    await set_value(UUID_CORE, "set_chamber_light", 30)
    assert mock_prusa.commands[-1] == (UUID_CORE, "SET_CHAMBER_LED_INTENSITY", {"chamber.led_intensity": 30})
    await set_value(UUID_CORE, "set_chamber_temperature", 40)
    assert mock_prusa.commands[-1] == (UUID_CORE, "SET_CHAMBER_TARGET_TEMP", {"chamber_target_temp": 40})
    from homeassistant.helpers import entity_registry as er

    reg = er.async_get(hass)
    assert reg.async_get_entity_id("number", "prusa_connect", f"{UUID_MK4}_set_chamber_light") is None
    # speed/flow are only executable while printing
    assert state(hass, "number", UUID_CORE, "set_print_speed").state == STATE_UNAVAILABLE


async def test_cameras(hass: HomeAssistant, mock_prusa: MockPrusa, cloud) -> None:
    cam = entity_id(hass, "camera", UUID_MK4, "camera_11")
    assert hass.states.get(cam).name.endswith("Buddy3D cam")
    image = await async_get_image(hass, cam)
    assert image.content == JPEG

    preview = entity_id(hass, "camera", UUID_MK4, "job_preview")
    assert (await async_get_image(hass, preview)).content == PNG
    assert hass.states.get(entity_id(hass, "camera", UUID_CORE, "job_preview")).state == STATE_UNAVAILABLE

    # A camera added later in Connect shows up after the next camera refresh.
    mock_prusa.cameras_extra.append(
        {"id": 12, "name": "Side cam", "snapshots": {"lastSnapshotUrl": f"{mock_prusa.connect}/media/snap/12.jpg"}}
    )
    coord = coordinator(cloud, UUID_MK4)
    coord.force_refresh("cameras")
    await coord.async_refresh()
    await hass.async_block_till_done()
    assert entity_id(hass, "camera", UUID_MK4, "camera_12")


async def test_attention_dialog(hass: HomeAssistant, mock_prusa: MockPrusa, cloud) -> None:
    mock_prusa.printers[UUID_MK4]["connect_state"] = "ATTENTION"
    mock_prusa.printers[UUID_MK4]["dialog_info"] = {
        "id": 3, "code": "12345", "title": "Filament runout", "text": "Load new filament", "buttons": ["Continue", "Abort"],
    }
    await coordinator(cloud, UUID_MK4).async_refresh()
    await hass.async_block_till_done()
    attention = state(hass, "sensor", UUID_MK4, "attention")
    assert attention.state == "Filament runout"
    assert attention.attributes["buttons"] == ["Continue", "Abort"]
    assert state(hass, "binary_sensor", UUID_MK4, "attention_required").state == "on"
    assert state(hass, "sensor", UUID_MK4, "status").state == "attention"


async def test_token_refresh_rotates_and_persists(hass: HomeAssistant, mock_prusa: MockPrusa, cloud) -> None:
    old_refresh = cloud.data["refresh_token"]
    mock_prusa.expire_access_tokens()  # server-side expiry -> 401 -> refresh
    coord = coordinator(cloud, UUID_MK4)
    await coord.async_refresh()
    await hass.async_block_till_done()
    assert coord.last_update_success
    assert cloud.data["refresh_token"] != old_refresh
    assert mock_prusa.refresh_tokens[cloud.data["refresh_token"]] is True
    assert mock_prusa.refresh_tokens[old_refresh] is False
    grants = [r["grant_type"] for r in mock_prusa.token_requests]
    assert grants == ["refresh_token"]
    # Persisting the rotated tokens must not reload the entry
    assert cloud.state is ConfigEntryState.LOADED
    assert coordinator(cloud, UUID_MK4) is coord

    # Both printers share one client: the second coordinator uses the new token
    await coordinator(cloud, UUID_CORE).async_refresh()
    assert coordinator(cloud, UUID_CORE).last_update_success
    assert len(mock_prusa.token_requests) == 1


async def test_expired_session_relogin_with_stored_password(hass: HomeAssistant, mock_prusa: MockPrusa) -> None:
    entry = await setup_entry(hass, cloud_entry(mock_prusa, password=True))
    mock_prusa.revoke_all()
    coord = coordinator(entry, UUID_MK4)
    await coord.async_refresh()
    await hass.async_block_till_done()
    assert coord.last_update_success
    assert mock_prusa.login_posts == 1
    assert mock_prusa.refresh_tokens[entry.data["refresh_token"]] is True
    assert not hass.config_entries.flow.async_progress()


async def test_expired_session_starts_reauth(hass: HomeAssistant, mock_prusa: MockPrusa, cloud) -> None:
    mock_prusa.revoke_all()
    await coordinator(cloud, UUID_MK4).async_refresh()
    await hass.async_block_till_done()
    flows = hass.config_entries.flow.async_progress()
    assert len(flows) == 1
    assert flows[0]["context"]["source"] == "reauth"
    assert flows[0]["step_id"] == "reauth_confirm"


async def test_setup_without_tokens_requires_login(hass: HomeAssistant, mock_prusa: MockPrusa) -> None:
    entry = cloud_entry(mock_prusa)
    entry = entry.__class__(
        domain=entry.domain, version=2, unique_id=entry.unique_id, title=entry.title,
        data={**entry.data, "access_token": None, "refresh_token": None},
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert any(f["context"]["source"] == "reauth" for f in hass.config_entries.flow.async_progress())


async def test_unreachable_is_retried(hass: HomeAssistant) -> None:
    from conftest import BASE_URL  # nothing listens without the mock_prusa fixture

    from pytest_homeassistant_custom_component.common import MockConfigEntry

    entry = MockConfigEntry(
        domain="prusa_connect", version=2, data={"connection_type": "cloud", "access_token": "x", "refresh_token": "y", "printers": []}
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert BASE_URL


async def test_unload(hass: HomeAssistant, mock_prusa: MockPrusa, cloud) -> None:
    assert await hass.config_entries.async_unload(cloud.entry_id)
    await hass.async_block_till_done()
    assert cloud.state is ConfigEntryState.NOT_LOADED
