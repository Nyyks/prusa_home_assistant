"""Switches for Prusa cameras: light, continuous timelapse."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .camera_control import ENABLE, CameraController, async_setup_camera_entities
from .entity import PrusaCameraSettingEntity


@dataclass(frozen=True, kw_only=True)
class CameraSwitchDescription(SwitchEntityDescription):
    """An on/off camera setting."""

    feature: str
    is_on_fn: Callable[[CameraController], bool | None]
    set_fn: Callable[[CameraController, bool, Any], Awaitable[None]]


def _flag(value: Any, on: int = ENABLE) -> bool | None:
    return None if value is None else value == on


CAMERA_SWITCHES: tuple[CameraSwitchDescription, ...] = (
    CameraSwitchDescription(
        key="camera_light",
        translation_key="camera_light",
        icon="mdi:lightbulb",
        feature="LightEn",
        is_on_fn=lambda c: _flag(c.value("control", "camera_light")),
        set_fn=lambda c, on, _job: c.async_set_light(on),
    ),
    CameraSwitchDescription(
        key="timelapse",
        translation_key="timelapse",
        icon="mdi:timelapse",
        feature="TimelapseEn",
        is_on_fn=lambda c: _flag(c.value("timelapse", "enable")),
        set_fn=lambda c, on, job: c.async_set_timelapse(on, job),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up camera switches."""
    coordinators = entry.runtime_data.coordinators
    # 3.1.0 had an "RTSP stream" switch; the Stream select replaces it.
    registry = er.async_get(hass)
    for reg in er.async_entries_for_config_entry(registry, entry.entry_id):
        if reg.domain == "switch" and reg.unique_id.endswith("_rtsp_stream"):
            registry.async_remove(reg.entity_id)

    def _factory(controller: CameraController) -> list[Any]:
        coordinator = coordinators.get(controller.printer_id)
        return [
            PrusaCameraSwitch(controller, description, coordinator)
            for description in CAMERA_SWITCHES
            if controller.has(description.feature)
        ]

    async_setup_camera_entities(entry, async_add_entities, _factory)


class PrusaCameraSwitch(PrusaCameraSettingEntity, SwitchEntity):
    """An on/off camera setting."""

    entity_description: CameraSwitchDescription

    def __init__(
        self,
        controller: CameraController,
        description: CameraSwitchDescription,
        coordinator: Any,
    ) -> None:
        super().__init__(controller, description.key)
        self.entity_description = description
        self._coordinator = coordinator

    @property
    def is_on(self) -> bool | None:
        return self.entity_description.is_on_fn(self.controller)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs = super().extra_state_attributes
        if self.entity_description.key == "timelapse":
            timelapse = self.controller.value("timelapse") or {}
            attrs["photos"] = timelapse.get("file_count")
            attrs["videos"] = timelapse.get("video_file_count")
            attrs["project"] = timelapse.get("project_name")
        return attrs

    def _job_name(self) -> str | None:
        data = getattr(self._coordinator, "data", None)
        if data is None or not data.is_printing or not data.job_name:
            return None
        # Same project name format as the web app: <job>_<YYYYMMDD_HHMMSS>.
        stamp = dt_util.utcnow().strftime("%Y%m%d_%H%M%S")
        return f"{str(data.job_name).rsplit('.', 1)[0]}_{stamp}"

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.entity_description.set_fn(self.controller, True, self._job_name())

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.entity_description.set_fn(self.controller, False, None)
