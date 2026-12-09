"""Base entity for Prusa Connect."""
from __future__ import annotations

from typing import Any

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .camera_control import CameraController
from .const import DOMAIN, MANUFACTURER
from .coordinator import PrinterCoordinator, PrinterData


class PrusaPrinterEntity(CoordinatorEntity[PrinterCoordinator]):
    """An entity belonging to one printer device."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: PrinterCoordinator, key: str) -> None:
        super().__init__(coordinator)
        self._printer_id = coordinator.printer_id
        self._attr_unique_id = f"{self._printer_id}_{key}"
        data = coordinator.data
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self._printer_id)},
            name=data.name or coordinator.config_entry.title or "Prusa printer",
            manufacturer=MANUFACTURER,
            model=data.model,
            sw_version=data.firmware,
            serial_number=data.serial,
            configuration_url=coordinator.configuration_url,
        )

    @property
    def printer(self) -> PrinterData:
        return self.coordinator.data


class PrusaCameraSettingEntity(Entity):
    """An entity of a Prusa camera, controlled through the camera signalling server."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, controller: CameraController, key: str) -> None:
        self.controller = controller
        self._attr_unique_id = f"camera_{controller.camera_id}_{key}"
        self._attr_device_info = controller.device_info

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self.controller.async_add_listener(self.async_write_ha_state))

    @property
    def available(self) -> bool:
        return self.controller.available

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"camera_id": self.controller.camera_id}
