"""PrusaLink (local) entries, migration, diagnostics and the bundled card."""
from __future__ import annotations

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.components.camera import async_get_image
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_ENTITY_ID, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er

from conftest import cloud_entry, local_entry, setup_entry
from helpers import device_id, entity_id, state
from mock_prusa import JPEG, PNG, UUID_MK4, MockPrusa

DOMAIN = "prusa_connect"
MINI = "SN-MINI-9"


async def test_local_printer(hass: HomeAssistant, mock_prusa: MockPrusa) -> None:
    entry = await setup_entry(hass, local_entry(mock_prusa))
    assert entry.state is ConfigEntryState.LOADED
    assert state(hass, "sensor", MINI, "status").state == "printing"
    assert float(state(hass, "sensor", MINI, "nozzle_temperature").state) == 210
    assert float(state(hass, "sensor", MINI, "progress").state) == 12
    assert state(hass, "sensor", MINI, "project_name").state == "clip.bgcode"
    assert state(hass, "sensor", MINI, "material").state == "PLA"

    reg = er.async_get(hass)
    unique_ids = {e.unique_id for e in reg.entities.values() if e.config_entry_id == entry.entry_id}
    assert f"{MINI}_queue" not in unique_ids  # cloud-only
    assert f"{MINI}_set_nozzle_temperature" not in unique_ids
    assert f"{MINI}_home_xy" not in unique_ids

    assert (await async_get_image(hass, entity_id(hass, "camera", MINI, "camera"))).content == JPEG
    assert (await async_get_image(hass, entity_id(hass, "camera", MINI, "job_preview"))).content == PNG

    await hass.services.async_call(
        "button", "press", {ATTR_ENTITY_ID: entity_id(hass, "button", MINI, "pause")}, blocking=True
    )
    await hass.async_block_till_done()
    assert ("PUT", "/api/v1/job/9/pause") in mock_prusa.link_calls
    assert state(hass, "sensor", MINI, "status").state == "paused"

    files = await hass.services.async_call(
        DOMAIN, "list_files", {"device_id": device_id(hass, MINI)}, blocking=True, return_response=True
    )
    assert files["files"][0]["path"] == "/usb/CLIP~1.BGC"
    await hass.services.async_call(
        DOMAIN, "print_file", {"device_id": device_id(hass, MINI), "path": "/usb/CLIP~1.BGC"}, blocking=True
    )
    assert ("POST", "/api/v1/files/usb/CLIP~1.BGC") in mock_prusa.link_calls
    with pytest.raises(ServiceValidationError, match="cloud"):
        await hass.services.async_call(DOMAIN, "home", {"device_id": device_id(hass, MINI)}, blocking=True)


async def test_local_bad_key_starts_reauth(hass: HomeAssistant, mock_prusa: MockPrusa) -> None:
    entry = local_entry(mock_prusa)
    entry = MockConfigEntry(domain=DOMAIN, version=2, unique_id=MINI, data={**entry.data, "api_key": "old"})
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert [f["step_id"] for f in hass.config_entries.flow.async_progress()] == ["reauth_local"]


async def test_migrate_v1_cloud_entry(hass: HomeAssistant, mock_prusa: MockPrusa) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=1,
        unique_id=UUID_MK4,
        title="Workshop MK4",
        data={"connection_type": "cloud", "printer_uuid": UUID_MK4, "access_token": "old-slicer-token", "refresh_token": "old"},
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.version == 2
    assert entry.data == {"connection_type": "cloud", "printers": [UUID_MK4], "email": ""}
    flows = hass.config_entries.flow.async_progress()
    assert [f["step_id"] for f in flows] == ["reauth_confirm"]


async def test_migrate_v1_local_entry(hass: HomeAssistant, mock_prusa: MockPrusa) -> None:
    data = dict(local_entry(mock_prusa).data)
    data.pop("connection_type")
    entry = MockConfigEntry(domain=DOMAIN, version=1, unique_id=MINI, data=data)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.version == 2
    assert entry.state is ConfigEntryState.LOADED


async def test_diagnostics_redacts_secrets(hass: HomeAssistant, mock_prusa: MockPrusa) -> None:
    from custom_components.prusa_connect.diagnostics import async_get_config_entry_diagnostics

    entry = await setup_entry(hass, cloud_entry(mock_prusa, password=True))
    diag = await async_get_config_entry_diagnostics(hass, entry)
    text = repr(diag)
    for secret in (entry.data["access_token"], entry.data["refresh_token"], "correct horse", "SN-MK4-0001", "camtoken", "192.168.1.50"):
        assert secret not in text, secret
    assert "Workshop MK4" in text


async def test_card_is_served(hass: HomeAssistant, mock_prusa: MockPrusa, hass_client) -> None:
    from homeassistant.components.frontend import DATA_EXTRA_MODULE_URL

    await setup_entry(hass, cloud_entry(mock_prusa))
    urls = list(hass.data[DATA_EXTRA_MODULE_URL].urls)
    assert any(u.startswith("/prusa_connect/prusa-connect-card.js?v=") for u in urls)
    client = await hass_client()
    resp = await client.get("/prusa_connect/prusa-connect-card.js")
    assert resp.status == 200
    assert "customElements.define" in await resp.text()


async def test_offline_printer(hass: HomeAssistant, mock_prusa: MockPrusa) -> None:
    mock_prusa.printers[UUID_MK4].update(connect_state="OFFLINE", printer_state="OFFLINE")
    await setup_entry(hass, cloud_entry(mock_prusa, printers=[UUID_MK4]))
    assert state(hass, "sensor", UUID_MK4, "status").state == "offline"
    assert state(hass, "binary_sensor", UUID_MK4, "online").state == "off"
    assert state(hass, "sensor", UUID_MK4, "project_name").state == "unknown"
    assert state(hass, "button", UUID_MK4, "pause").state == STATE_UNAVAILABLE
    assert state(hass, "number", UUID_MK4, "set_nozzle_temperature").state == STATE_UNAVAILABLE
