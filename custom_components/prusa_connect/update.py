"""Printer firmware update entity (Prusa Connect "Update firmware")."""
from __future__ import annotations

from typing import Any

from homeassistant.components.update import (
    UpdateDeviceClass,
    UpdateEntity,
    UpdateEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import CloudPrinterCoordinator
from .entity import PrusaPrinterEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up firmware update entities (cloud printers only)."""
    async_add_entities(
        PrusaFirmwareUpdate(coordinator)
        for coordinator in entry.runtime_data.coordinators.values()
        if isinstance(coordinator, CloudPrinterCoordinator)
    )


class PrusaFirmwareUpdate(PrusaPrinterEntity, UpdateEntity):
    """Installed vs. latest printer firmware, installable through Prusa Connect."""

    coordinator: CloudPrinterCoordinator
    _attr_translation_key = "firmware"
    _attr_device_class = UpdateDeviceClass.FIRMWARE

    def __init__(self, coordinator: CloudPrinterCoordinator) -> None:
        super().__init__(coordinator, "firmware_update")

    @property
    def supported_features(self) -> UpdateEntityFeature:
        if self.printer.firmware_update_allowed:
            return UpdateEntityFeature.INSTALL | UpdateEntityFeature.PROGRESS
        return UpdateEntityFeature(0)

    @property
    def installed_version(self) -> str | None:
        return self.printer.firmware_installed

    @property
    def latest_version(self) -> str | None:
        return self.printer.firmware_latest or self.installed_version

    @property
    def release_url(self) -> str | None:
        return self.printer.firmware_release_url

    @property
    def release_summary(self) -> str | None:
        state = self.printer.firmware_support.get("state")
        if state == "unsupported":
            return "The installed firmware is no longer supported by Prusa Connect."
        return None

    @property
    def in_progress(self) -> bool:
        return self.coordinator.firmware_in_progress()

    @property
    def update_percentage(self) -> int | None:
        if self.coordinator.firmware_phase == "transfer" and self.coordinator.firmware_progress is not None:
            return int(self.coordinator.firmware_progress)
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "support_state": self.printer.firmware_support.get("state"),
            "update_phase": self.coordinator.firmware_phase,
        }

    async def async_install(self, version: str | None, backup: bool, **kwargs: Any) -> None:
        await self.coordinator.async_install_firmware(version)
