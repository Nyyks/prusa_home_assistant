"""Buttons for Prusa Connect: job control, queue readiness and motion."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.button import (
    ButtonDeviceClass,
    ButtonEntity,
    ButtonEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .camera_control import CameraController, async_setup_camera_entities
from .const import STATE_READY
from .coordinator import CloudPrinterCoordinator, PrinterCoordinator, PrinterData
from .entity import PrusaCameraSettingEntity, PrusaPrinterEntity


@dataclass(frozen=True, kw_only=True)
class PrusaButtonDescription(ButtonEntityDescription):
    """Describes a printer command button."""

    command: str
    kwargs_fn: Callable[[PrinterCoordinator], dict[str, Any]] = lambda _c: {}
    available_fn: Callable[[PrinterData], bool] = lambda d: d.is_online
    local: bool = False
    optional: bool = False  # only create when the printer reports support


BUTTONS: tuple[PrusaButtonDescription, ...] = (
    PrusaButtonDescription(
        key="pause",
        translation_key="pause",
        icon="mdi:pause",
        command="PAUSE_PRINT",
        available_fn=lambda d: d.is_printing,
        local=True,
    ),
    PrusaButtonDescription(
        key="resume",
        translation_key="resume",
        icon="mdi:play",
        command="RESUME_PRINT",
        available_fn=lambda d: d.is_paused,
        local=True,
    ),
    PrusaButtonDescription(
        key="stop",
        translation_key="stop",
        icon="mdi:stop",
        command="STOP_PRINT",
        available_fn=lambda d: d.is_printing or d.is_paused,
        local=True,
    ),
    PrusaButtonDescription(
        key="set_ready",
        translation_key="set_ready",
        icon="mdi:check-circle-outline",
        command="SET_PRINTER_READY",
        available_fn=lambda d: d.is_online and d.state != STATE_READY,
    ),
    PrusaButtonDescription(
        key="cancel_ready",
        translation_key="cancel_ready",
        icon="mdi:close-circle-outline",
        command="CANCEL_PRINTER_READY",
        available_fn=lambda d: d.state == STATE_READY,
    ),
    PrusaButtonDescription(
        key="home_xy",
        translation_key="home_xy",
        icon="mdi:home-import-outline",
        command="HOME",
        kwargs_fn=lambda _c: {"axis": "XY"},
        available_fn=lambda d: d.is_online and not d.is_printing,
    ),
    PrusaButtonDescription(
        key="home_z",
        translation_key="home_z",
        icon="mdi:home-floor-0",
        command="HOME",
        kwargs_fn=lambda _c: {"axis": "Z"},
        available_fn=lambda d: d.is_online and not d.is_printing,
    ),
    PrusaButtonDescription(
        key="unload_filament",
        translation_key="unload_filament",
        icon="mdi:printer-3d-nozzle-off",
        command="UNLOAD_FILAMENT",
        kwargs_fn=lambda c: c.unload_kwargs() if isinstance(c, CloudPrinterCoordinator) else {},
        available_fn=lambda d: d.is_online and not d.is_printing,
    ),
    PrusaButtonDescription(
        key="disable_steppers",
        translation_key="disable_steppers",
        icon="mdi:engine-off-outline",
        command="DISABLE_STEPPERS",
        entity_category=EntityCategory.CONFIG,
        available_fn=lambda d: d.is_online and not d.is_printing,
        optional=True,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up buttons."""
    entities: list[PrusaButton] = []
    for coordinator in entry.runtime_data.coordinators.values():
        data = coordinator.data
        for description in BUTTONS:
            if coordinator.is_local:
                if description.local:
                    entities.append(PrusaButton(coordinator, description))
                continue
            if description.optional and description.command not in data.supported_commands:
                continue
            if data.command_supported(description.command):
                entities.append(PrusaButton(coordinator, description))
    async_add_entities(entities)

    async_setup_camera_entities(
        entry,
        async_add_entities,
        lambda controller: [
            PrusaCameraButton(controller, description)
            for description in CAMERA_BUTTONS
            if controller.has(description.feature)
        ],
    )


class PrusaButton(PrusaPrinterEntity, ButtonEntity):
    """A button sending a command to the printer."""

    entity_description: PrusaButtonDescription

    def __init__(
        self, coordinator: PrinterCoordinator, description: PrusaButtonDescription
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def available(self) -> bool:
        data = self.printer
        return (
            super().available
            and self.entity_description.available_fn(data)
            and data.command_available(self.entity_description.command)
        )

    async def async_press(self) -> None:
        await self.coordinator.async_command(
            self.entity_description.command,
            self.entity_description.kwargs_fn(self.coordinator),
        )


@dataclass(frozen=True, kw_only=True)
class CameraButtonDescription(ButtonEntityDescription):
    """A camera action."""

    feature: str
    press_fn: Callable[[CameraController], Awaitable[None]]


CAMERA_BUTTONS: tuple[CameraButtonDescription, ...] = (
    CameraButtonDescription(
        key="take_snapshot",
        translation_key="take_snapshot",
        icon="mdi:camera-iris",
        feature="GetSnapshot",
        press_fn=lambda c: c.async_take_snapshot(),
    ),
    CameraButtonDescription(
        key="reboot",
        translation_key="camera_reboot",
        device_class=ButtonDeviceClass.RESTART,
        entity_category=EntityCategory.CONFIG,
        feature="CameraReboot",
        press_fn=lambda c: c.async_reboot(),
    ),
    # Pan & tilt: RotationZ turns the camera left/right, RotationX up/down.
    *(
        CameraButtonDescription(
            key=f"{kind}_{direction}",
            translation_key=f"{kind}_{direction}",
            icon=icon,
            feature=feature,
            press_fn=lambda c, d=direction: c.async_move(d),
        )
        for kind, direction, icon, feature in (
            ("pan", "left", "mdi:pan-left", "RotationZ"),
            ("pan", "right", "mdi:pan-right", "RotationZ"),
            ("tilt", "up", "mdi:pan-up", "RotationX"),
            ("tilt", "down", "mdi:pan-down", "RotationX"),
        )
    ),
)


class PrusaCameraButton(PrusaCameraSettingEntity, ButtonEntity):
    """A camera action button."""

    entity_description: CameraButtonDescription

    def __init__(self, controller: CameraController, description: CameraButtonDescription) -> None:
        super().__init__(controller, description.key)
        self.entity_description = description

    async def async_press(self) -> None:
        await self.entity_description.press_fn(self.controller)
