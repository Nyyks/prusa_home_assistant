"""Number entities for Prusa Connect: temperatures, speed, flow, chamber."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import time
from typing import Any

from homeassistant.components.number import (
    NumberDeviceClass,
    NumberEntity,
    NumberEntityDescription,
    NumberMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfTemperature, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .camera_control import CameraController, async_setup_camera_entities
from .coordinator import PrinterCoordinator, PrinterData
from .entity import PrusaCameraSettingEntity, PrusaPrinterEntity

PENDING_SECONDS = 45


@dataclass(frozen=True, kw_only=True)
class PrusaNumberDescription(NumberEntityDescription):
    """Describes a settable printer value."""

    command: str
    argument: str
    value_fn: Callable[[PrinterData], float | None]
    type_param: str | None = None
    exists_fn: Callable[[PrinterData], bool] = lambda _d: True


NUMBERS: tuple[PrusaNumberDescription, ...] = (
    PrusaNumberDescription(
        key="set_nozzle_temperature",
        translation_key="set_nozzle_temperature",
        icon="mdi:printer-3d-nozzle-heat",
        device_class=NumberDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        native_min_value=0,
        native_max_value=300,
        native_step=1,
        mode=NumberMode.BOX,
        command="SET_NOZZLE_TEMPERATURE",
        argument="nozzle_temperature",
        type_param="temp_nozzle",
        value_fn=lambda d: d.nozzle_target,
    ),
    PrusaNumberDescription(
        key="set_bed_temperature",
        translation_key="set_bed_temperature",
        icon="mdi:radiator",
        device_class=NumberDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        native_min_value=0,
        native_max_value=120,
        native_step=1,
        mode=NumberMode.BOX,
        command="SET_HEATBED_TEMPERATURE",
        argument="bed_temperature",
        type_param="temp_bed",
        value_fn=lambda d: d.bed_target,
    ),
    PrusaNumberDescription(
        key="set_print_speed",
        translation_key="set_print_speed",
        icon="mdi:speedometer",
        native_unit_of_measurement=PERCENTAGE,
        native_min_value=10,
        native_max_value=200,
        native_step=1,
        mode=NumberMode.SLIDER,
        command="SET_SPEED",
        argument="speed",
        type_param="print_speed",
        value_fn=lambda d: d.speed,
    ),
    PrusaNumberDescription(
        key="set_flow",
        translation_key="set_flow",
        icon="mdi:water-percent",
        native_unit_of_measurement=PERCENTAGE,
        native_min_value=10,
        native_max_value=150,
        native_step=1,
        mode=NumberMode.SLIDER,
        command="SET_FLOW",
        argument="flow",
        type_param="print_flow",
        value_fn=lambda d: d.flow,
    ),
    PrusaNumberDescription(
        key="set_chamber_temperature",
        translation_key="set_chamber_temperature",
        icon="mdi:thermometer",
        device_class=NumberDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        native_min_value=0,
        native_max_value=90,
        native_step=1,
        mode=NumberMode.BOX,
        command="SET_CHAMBER_TARGET_TEMP",
        argument="chamber_target_temp",
        value_fn=lambda d: d.chamber_target,
        exists_fn=lambda d: bool(d.chamber),
    ),
    PrusaNumberDescription(
        key="set_chamber_light",
        translation_key="set_chamber_light",
        icon="mdi:led-on",
        native_unit_of_measurement=PERCENTAGE,
        native_min_value=0,
        native_max_value=100,
        native_step=1,
        mode=NumberMode.SLIDER,
        command="SET_CHAMBER_LED_INTENSITY",
        argument="chamber.led_intensity",
        value_fn=lambda d: d.chamber_led,
        exists_fn=lambda d: d.chamber_led is not None,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up number entities (cloud printers only)."""
    entities: list[PrusaNumber] = []
    for coordinator in entry.runtime_data.coordinators.values():
        if coordinator.is_local:
            continue
        data = coordinator.data
        for description in NUMBERS:
            if not data.command_supported(description.command):
                continue
            if not description.exists_fn(data) and description.command not in data.supported_commands:
                continue
            entities.append(PrusaNumber(coordinator, description))
    async_add_entities(entities)

    async_setup_camera_entities(
        entry,
        async_add_entities,
        lambda controller: [
            PrusaCameraNumber(controller, description)
            for description in CAMERA_NUMBERS
            if controller.has(description.feature)
        ],
    )


class PrusaNumber(PrusaPrinterEntity, NumberEntity):
    """A printer value that can be changed through Prusa Connect."""

    entity_description: PrusaNumberDescription

    def __init__(
        self, coordinator: PrinterCoordinator, description: PrusaNumberDescription
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description
        self._pending: tuple[float, float] | None = None

    def _range(self) -> dict:
        if self.entity_description.type_param:
            return self.printer.type_param(self.entity_description.type_param)
        return {}

    @property
    def native_min_value(self) -> float:
        value = self._range().get("min")
        return float(value) if isinstance(value, (int, float)) else self.entity_description.native_min_value

    @property
    def native_max_value(self) -> float:
        value = self._range().get("max")
        return float(value) if isinstance(value, (int, float)) else self.entity_description.native_max_value

    @property
    def available(self) -> bool:
        return super().available and self.printer.command_available(
            self.entity_description.command
        )

    @property
    def native_value(self) -> float | None:
        actual = self.entity_description.value_fn(self.printer)
        if self._pending is not None:
            value, since = self._pending
            if actual == value or time.monotonic() - since > PENDING_SECONDS:
                self._pending = None
            else:
                return value
        return actual

    async def async_set_native_value(self, value: float) -> None:
        number = int(value) if float(value).is_integer() else value
        await self.coordinator.async_command(
            self.entity_description.command, {self.entity_description.argument: number}
        )
        self._pending = (float(value), time.monotonic())
        self.async_write_ha_state()


@dataclass(frozen=True, kw_only=True)
class CameraNumberDescription(NumberEntityDescription):
    """A numeric camera setting."""

    feature: str
    path: tuple[str, ...]
    set_fn: Callable[[CameraController, int], Awaitable[None]]


CAMERA_NUMBERS: tuple[CameraNumberDescription, ...] = (
    CameraNumberDescription(
        key="snapshot_interval",
        translation_key="snapshot_interval",
        icon="mdi:camera-timer",
        entity_category=EntityCategory.CONFIG,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        native_min_value=10,
        native_max_value=90,
        native_step=5,
        mode=NumberMode.SLIDER,
        feature="UploadInterval",
        path=("control", "snapshot_interval"),
        set_fn=lambda c, v: c.async_set_snapshot_interval(v),
    ),
    CameraNumberDescription(
        key="timelapse_interval",
        translation_key="timelapse_interval",
        icon="mdi:timer-cog-outline",
        entity_category=EntityCategory.CONFIG,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        native_min_value=1,
        native_max_value=600,
        native_step=1,
        mode=NumberMode.BOX,
        feature="TimelapseInterval",
        path=("timelapse", "interval"),
        set_fn=lambda c, v: c.async_set_timelapse_interval(v),
    ),
    CameraNumberDescription(
        key="speaker_volume",
        translation_key="speaker_volume",
        icon="mdi:volume-high",
        entity_category=EntityCategory.CONFIG,
        native_unit_of_measurement=PERCENTAGE,
        native_min_value=5,
        native_max_value=100,
        native_step=1,
        mode=NumberMode.SLIDER,
        feature="SpeakerVolume",
        path=("control", "volume"),
        set_fn=lambda c, v: c.async_set_volume(v),
    ),
)


class PrusaCameraNumber(PrusaCameraSettingEntity, NumberEntity):
    """A numeric camera setting."""

    entity_description: CameraNumberDescription

    def __init__(self, controller: CameraController, description: CameraNumberDescription) -> None:
        super().__init__(controller, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> float | None:
        value: Any = self.controller.value(*self.entity_description.path)
        return float(value) if isinstance(value, (int, float)) else None

    async def async_set_native_value(self, value: float) -> None:
        await self.entity_description.set_fn(self.controller, int(value))
