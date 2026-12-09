"""Test helpers."""
from __future__ import annotations

from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import device_registry as dr, entity_registry as er

DOMAIN = "prusa_connect"


def entity_id(hass: HomeAssistant, platform: str, printer_id: str, key: str) -> str:
    eid = er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{printer_id}_{key}")
    assert eid, f"no {platform} entity for {printer_id}_{key}"
    return eid


def state(hass: HomeAssistant, platform: str, printer_id: str, key: str) -> State:
    st = hass.states.get(entity_id(hass, platform, printer_id, key))
    assert st is not None, f"{platform}.{key} has no state"
    return st


def device_id(hass: HomeAssistant, printer_id: str) -> str:
    return get_device(hass, printer_id).id


def get_device(hass: HomeAssistant, printer_id: str) -> dr.DeviceEntry:
    entity = next(
        e for e in er.async_get(hass).entities.values()
        if e.platform == DOMAIN and e.unique_id == f"{printer_id}_status"
    )
    device = dr.async_get(hass).async_get(entity.device_id)
    assert device is not None
    return device


def coordinator(entry, printer_id: str):
    return entry.runtime_data.coordinators[printer_id]
