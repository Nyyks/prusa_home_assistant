"""Binary sensors for Prusa Connect."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .camera_control import CameraController, async_setup_camera_entities
from .const import STATE_ATTENTION, STATE_ERROR, STATE_READY
from .coordinator import PrinterCoordinator, PrinterData
from .entity import PrusaCameraSettingEntity, PrusaPrinterEntity


@dataclass(frozen=True, kw_only=True)
class PrusaBinaryDescription(BinarySensorEntityDescription):
    """Describes a Prusa binary sensor."""

    value_fn: Callable[[PrinterData], bool]
    exists_fn: Callable[[PrinterCoordinator], bool] = lambda _c: True


BINARY_SENSORS: tuple[PrusaBinaryDescription, ...] = (
    PrusaBinaryDescription(
        key="online",
        translation_key="online",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        value_fn=lambda d: d.is_online,
    ),
    PrusaBinaryDescription(
        key="printing",
        translation_key="printing",
        device_class=BinarySensorDeviceClass.RUNNING,
        value_fn=lambda d: d.is_printing,
    ),
    PrusaBinaryDescription(
        key="attention_required",
        translation_key="attention_required",
        device_class=BinarySensorDeviceClass.PROBLEM,
        value_fn=lambda d: d.state in (STATE_ATTENTION, STATE_ERROR) or d.dialog is not None,
    ),
    PrusaBinaryDescription(
        key="ready",
        translation_key="ready",
        value_fn=lambda d: d.state == STATE_READY,
        exists_fn=lambda c: not c.is_local,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up binary sensors."""
    async_add_entities(
        PrusaBinarySensor(coordinator, description)
        for coordinator in entry.runtime_data.coordinators.values()
        for description in BINARY_SENSORS
        if description.exists_fn(coordinator)
    )
    async_setup_camera_entities(
        entry, async_add_entities, lambda controller: [PrusaCameraConnection(controller)]
    )


class PrusaBinarySensor(PrusaPrinterEntity, BinarySensorEntity):
    """A Prusa printer binary sensor."""

    entity_description: PrusaBinaryDescription

    def __init__(
        self, coordinator: PrinterCoordinator, description: PrusaBinaryDescription
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def is_on(self) -> bool:
        return self.entity_description.value_fn(self.printer)


class PrusaCameraConnection(PrusaCameraSettingEntity, BinarySensorEntity):
    """Whether Home Assistant reaches the camera for settings and live view."""

    _attr_translation_key = "camera_connection"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, controller: CameraController) -> None:
        super().__init__(controller, "connection")

    @property
    def available(self) -> bool:
        return True

    @property
    def is_on(self) -> bool:
        return self.controller.connected and self.controller.camera_online

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            **super().extra_state_attributes,
            "signalling_connected": self.controller.connected,
            "camera_online": self.controller.camera_online,
            "last_error": self.controller.last_error,
            "features": sorted(self.controller.features),
        }
