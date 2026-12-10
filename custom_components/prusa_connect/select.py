"""Selects for Prusa Connect cameras: day/night mode, video quality, rotation."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.select import SelectEntity, SelectEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import PrusaConnectError
from .camera_control import (
    CAMERA_MODES,
    PAN_TILT_STEPS,
    STREAM_MODES,
    VIDEO_QUALITIES,
    CameraController,
    async_setup_camera_entities,
)
from .const import DOMAIN, MANUFACTURER
from .coordinator import CloudPrinterCoordinator
from .entity import PrusaCameraSettingEntity

ROTATIONS = ["0", "90", "180", "270"]


@dataclass(frozen=True, kw_only=True)
class CameraSelectDescription(SelectEntityDescription):
    """A camera setting with a fixed set of values."""

    feature: str
    values: dict[str, int]
    path: tuple[str, ...]
    set_fn: Callable[[CameraController, str], Awaitable[None]]


CAMERA_SELECTS: tuple[CameraSelectDescription, ...] = (
    CameraSelectDescription(
        key="camera_mode",
        translation_key="camera_mode",
        icon="mdi:theme-light-dark",
        feature="IrMode",
        values=CAMERA_MODES,
        options=list(CAMERA_MODES),
        path=("control", "camera_mode"),
        set_fn=lambda c, v: c.async_set_mode(v),
    ),
    CameraSelectDescription(
        key="video_quality",
        translation_key="video_quality",
        icon="mdi:high-definition-box",
        entity_category=EntityCategory.CONFIG,
        feature="VideoQuality",
        values=VIDEO_QUALITIES,
        options=list(VIDEO_QUALITIES),
        path=("video", "quality"),
        set_fn=lambda c, v: c.async_set_video_quality(v),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up camera selects."""

    def _camera_selects(controller: CameraController) -> list[Any]:
        entities: list[Any] = [
            PrusaCameraSelect(controller, description)
            for description in CAMERA_SELECTS
            if controller.has(description.feature)
        ]
        if controller.has("RtspStream") or controller.has_webrtc:
            entities.append(PrusaCameraStreamSelect(controller))
        if controller.has_pan_tilt:
            entities.append(PrusaCameraPanTiltStepSelect(controller))
        return entities

    async_setup_camera_entities(entry, async_add_entities, _camera_selects)

    # Image rotation is stored by Prusa Connect for every camera.
    for coordinator in entry.runtime_data.coordinators.values():
        if not isinstance(coordinator, CloudPrinterCoordinator):
            continue
        known: set[str] = set()

        @callback
        def _add_rotation(
            coordinator: CloudPrinterCoordinator = coordinator, known: set[str] = known
        ) -> None:
            new = []
            for cam in coordinator.data.cameras:
                if cam.get("id") is None or str(cam["id"]) in known:
                    continue
                known.add(str(cam["id"]))
                new.append(PrusaCameraRotationSelect(coordinator, str(cam["id"])))
            if new:
                async_add_entities(new)

        _add_rotation()
        entry.async_on_unload(coordinator.async_add_listener(_add_rotation))


class PrusaCameraSelect(PrusaCameraSettingEntity, SelectEntity):
    """A camera setting chosen from a list."""

    entity_description: CameraSelectDescription

    def __init__(self, controller: CameraController, description: CameraSelectDescription) -> None:
        super().__init__(controller, description.key)
        self.entity_description = description

    @property
    def current_option(self) -> str | None:
        value = self.controller.value(*self.entity_description.path)
        for option, number in self.entity_description.values.items():
            if number == value:
                return option
        return None

    async def async_select_option(self, option: str) -> None:
        await self.entity_description.set_fn(self.controller, option)


class PrusaCameraStreamSelect(PrusaCameraSettingEntity, SelectEntity):
    """Which stream the camera runs: none, RTSP (LAN) or WebRTC (live view via Prusa)."""

    _attr_translation_key = "stream_mode"
    _attr_icon = "mdi:video-wireless"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, controller: CameraController) -> None:
        super().__init__(controller, "stream_mode")

    @property
    def options(self) -> list[str]:
        options = ["off"]
        if self.controller.has("RtspStream"):
            options.append("rtsp")
        if self.controller.has_webrtc:
            options.append("webrtc")
        return options

    @property
    def current_option(self) -> str | None:
        return self.controller.stream_mode

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {**super().extra_state_attributes, "rtsp_url": self.controller.rtsp_url}

    async def async_select_option(self, option: str) -> None:
        if option not in STREAM_MODES:
            raise HomeAssistantError(f"Unknown stream mode {option}")
        await self.controller.async_set_stream_mode(option)


class PrusaCameraPanTiltStepSelect(PrusaCameraSettingEntity, RestoreEntity, SelectEntity):
    """How far the pan & tilt buttons move the camera (kept in Home Assistant)."""

    _attr_translation_key = "pan_tilt_step"
    _attr_icon = "mdi:angle-acute"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_options = [str(step) for step in PAN_TILT_STEPS]

    def __init__(self, controller: CameraController) -> None:
        super().__init__(controller, "pan_tilt_step")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last and last.state in self._attr_options:
            self.controller.set_pan_tilt_step(int(last.state))

    @property
    def available(self) -> bool:
        return True

    @property
    def current_option(self) -> str | None:
        return str(self.controller.pan_tilt_step)

    async def async_select_option(self, option: str) -> None:
        self.controller.set_pan_tilt_step(int(option))


class PrusaCameraRotationSelect(CoordinatorEntity[CloudPrinterCoordinator], SelectEntity):
    """Rotation of a camera image as stored in Prusa Connect (also applied to snapshots)."""

    _attr_has_entity_name = True
    _attr_translation_key = "camera_rotation"
    _attr_icon = "mdi:rotate-right"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_options = ROTATIONS

    def __init__(self, coordinator: CloudPrinterCoordinator, camera_id: str) -> None:
        super().__init__(coordinator)
        self.camera_id = camera_id
        self._attr_unique_id = f"camera_{camera_id}_rotation"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"camera_{camera_id}")},
            name=self._camera.get("name") or "Prusa camera",
            manufacturer=MANUFACTURER,
            via_device=(DOMAIN, coordinator.printer_id),
        )

    @property
    def _camera(self) -> dict[str, Any]:
        for cam in self.coordinator.data.cameras:
            if str(cam.get("id")) == self.camera_id:
                return cam
        return {}

    @property
    def available(self) -> bool:
        return super().available and bool(self._camera)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"camera_id": self.camera_id}

    @property
    def current_option(self) -> str | None:
        rotation = self._camera.get("rotation")
        try:
            value = str(int(rotation or 0) % 360)
        except (TypeError, ValueError):
            return None
        return value if value in ROTATIONS else None

    async def async_select_option(self, option: str) -> None:
        try:
            await self.coordinator.client.set_camera_rotation(self.camera_id, int(option))
        except PrusaConnectError as err:
            raise HomeAssistantError(f"Could not rotate the camera: {err}") from err
        self._camera["rotation"] = int(option)
        self.async_write_ha_state()
        self.coordinator.async_update_listeners()
