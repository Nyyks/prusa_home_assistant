"""Sensor platform for Prusa Connect."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    PERCENTAGE,
    REVOLUTIONS_PER_MINUTE,
    EntityCategory,
    UnitOfInformation,
    UnitOfLength,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .camera_control import CameraController, async_setup_camera_entities
from .const import PRINTER_STATES
from .coordinator import PrinterCoordinator, PrinterData
from .entity import PrusaCameraSettingEntity, PrusaPrinterEntity

JOB_STATE_MAP = {
    "FIN_OK": "completed",
    "FIN_ERROR": "failed",
    "FIN_STOPPED": "stopped",
    "FIN_HANDLED": "completed",
    "UNKNOWN": "unknown",
}


def _status(data: PrinterData) -> str:
    state = data.state.lower()
    return state if state in PRINTER_STATES else "unknown"


def _print_end(data: PrinterData) -> datetime | None:
    remaining = data.time_remaining
    if remaining is None or not (data.is_printing or data.is_paused):
        return None
    now = dt_util.utcnow().replace(second=0, microsecond=0)
    return now + timedelta(seconds=round(remaining / 60) * 60)


def _print_start(data: PrinterData) -> datetime | None:
    start = data.job_start
    return dt_util.utc_from_timestamp(start) if start else None


def _job_attrs(data: PrinterData) -> dict[str, Any]:
    job = data.job or {}
    if not data.has_job:
        return {}
    return {
        "job_id": data.job_id,
        "path": job.get("path"),
        "model_weight": job.get("model_weight"),
        "weight_remaining": job.get("weight_remaining"),
        "print_height": job.get("print_height"),
        "total_height": job.get("total_height"),
        "filament_change_in": job.get("filament_change_in"),
        "cancelable_objects": data.cancelable_objects,
    }


def _queue_item(job: dict[str, Any]) -> dict[str, Any]:
    file = job.get("file") if isinstance(job.get("file"), dict) else {}
    meta = file.get("meta") if isinstance(file.get("meta"), dict) else {}
    planned = job.get("planned") if isinstance(job.get("planned"), dict) else {}
    return {
        "id": job.get("id"),
        "name": file.get("display_name") or file.get("name") or job.get("path"),
        "path": job.get("path") or file.get("path"),
        "state": job.get("state"),
        "preview_url": file.get("preview_url"),
        "material": meta.get("filament_type"),
        "estimated_print_time": meta.get("estimated_print_time"),
        "set_ready": planned.get("set_ready", job.get("set_ready")),
        "start_at": planned.get("start", job.get("wait_until")),
        "rejected": bool(job.get("rejected")),
    }


def _queue_attrs(data: PrinterData) -> dict[str, Any]:
    return {"jobs": [_queue_item(j) for j in data.queue[:25]]}


def _history_item(job: dict[str, Any]) -> dict[str, Any]:
    file = job.get("file") if isinstance(job.get("file"), dict) else {}
    files = job.get("files") if isinstance(job.get("files"), list) else []
    if not file and files and isinstance(files[0], dict):
        file = files[0]
    state = job.get("state")
    return {
        "id": job.get("id"),
        "name": file.get("display_name") or file.get("name") or job.get("path"),
        "state": JOB_STATE_MAP.get(str(state), str(state).lower() if state else None),
        "start": job.get("start") or job.get("ts_started"),
        "end": job.get("end") or job.get("ts_ended"),
        "time_printing": job.get("time_printing"),
        "progress": job.get("progress"),
        "preview_url": file.get("preview_url"),
    }


def _last_job(data: PrinterData) -> str | None:
    job = data.last_job
    if job is None:
        return None
    state = _history_item(job)["state"]
    return state if state in ("completed", "failed", "stopped") else "unknown"


def _history_attrs(data: PrinterData) -> dict[str, Any]:
    items = [_history_item(j) for j in data.history[:10]]
    attrs: dict[str, Any] = {"jobs": items}
    if items:
        attrs["name"] = items[0]["name"]
        attrs["end"] = items[0]["end"]
    return attrs


def _dialog_text(data: PrinterData) -> str | None:
    dialog = data.dialog
    if not dialog:
        return None
    text = dialog.get("title") or dialog.get("text") or "Attention required"
    return str(text)[:250]


def _dialog_attrs(data: PrinterData) -> dict[str, Any]:
    dialog = data.dialog or {}
    return {
        "dialog_id": dialog.get("id"),
        "code": dialog.get("code"),
        "title": dialog.get("title"),
        "text": dialog.get("text"),
        "buttons": dialog.get("buttons") or [],
    }


@dataclass(frozen=True, kw_only=True)
class PrusaSensorDescription(SensorEntityDescription):
    """Describes a Prusa sensor."""

    value_fn: Callable[[PrinterData], Any]
    attrs_fn: Callable[[PrinterData], dict[str, Any]] | None = None
    exists_fn: Callable[[PrinterCoordinator], bool] = lambda _c: True


TEMP = {
    "device_class": SensorDeviceClass.TEMPERATURE,
    "state_class": SensorStateClass.MEASUREMENT,
    "native_unit_of_measurement": UnitOfTemperature.CELSIUS,
    "suggested_display_precision": 1,
}

SENSORS: tuple[PrusaSensorDescription, ...] = (
    PrusaSensorDescription(
        key="status",
        translation_key="status",
        device_class=SensorDeviceClass.ENUM,
        options=PRINTER_STATES,
        value_fn=_status,
        attrs_fn=lambda d: {"state_reason": d.printer.get("state_reason")},
    ),
    PrusaSensorDescription(
        key="nozzle_temperature",
        translation_key="nozzle_temperature",
        value_fn=lambda d: d.nozzle_temp,
        **TEMP,
    ),
    PrusaSensorDescription(
        key="nozzle_target_temperature",
        translation_key="nozzle_target_temperature",
        value_fn=lambda d: d.nozzle_target,
        **TEMP,
    ),
    PrusaSensorDescription(
        key="bed_temperature",
        translation_key="bed_temperature",
        value_fn=lambda d: d.bed_temp,
        **TEMP,
    ),
    PrusaSensorDescription(
        key="bed_target_temperature",
        translation_key="bed_target_temperature",
        value_fn=lambda d: d.bed_target,
        **TEMP,
    ),
    PrusaSensorDescription(
        key="chamber_temperature",
        translation_key="chamber_temperature",
        value_fn=lambda d: d.chamber_temp,
        exists_fn=lambda c: c.data.chamber_temp is not None,
        **TEMP,
    ),
    PrusaSensorDescription(
        key="progress",
        translation_key="progress",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=lambda d: d.progress,
    ),
    PrusaSensorDescription(
        key="project_name",
        translation_key="project_name",
        value_fn=lambda d: d.job_name,
        attrs_fn=_job_attrs,
    ),
    PrusaSensorDescription(
        key="time_remaining",
        translation_key="time_remaining",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        suggested_unit_of_measurement=UnitOfTime.MINUTES,
        value_fn=lambda d: d.time_remaining,
    ),
    PrusaSensorDescription(
        key="time_printing",
        translation_key="time_printing",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        suggested_unit_of_measurement=UnitOfTime.MINUTES,
        value_fn=lambda d: d.time_printing,
    ),
    PrusaSensorDescription(
        key="print_end",
        translation_key="print_end",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=_print_end,
    ),
    PrusaSensorDescription(
        key="print_start",
        translation_key="print_start",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=_print_start,
    ),
    PrusaSensorDescription(
        key="material",
        translation_key="material",
        value_fn=lambda d: d.material,
    ),
    PrusaSensorDescription(
        key="z_height",
        translation_key="z_height",
        native_unit_of_measurement=UnitOfLength.MILLIMETERS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        value_fn=lambda d: d.axis_z,
    ),
    PrusaSensorDescription(
        key="print_speed",
        translation_key="print_speed",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: d.speed,
    ),
    PrusaSensorDescription(
        key="flow",
        translation_key="flow",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: d.flow,
    ),
    PrusaSensorDescription(
        key="fan_hotend",
        translation_key="fan_hotend",
        native_unit_of_measurement=REVOLUTIONS_PER_MINUTE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_registry_enabled_default=False,
        value_fn=lambda d: d.fan_hotend,
    ),
    PrusaSensorDescription(
        key="fan_print",
        translation_key="fan_print",
        native_unit_of_measurement=REVOLUTIONS_PER_MINUTE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_registry_enabled_default=False,
        value_fn=lambda d: d.fan_print,
    ),
    PrusaSensorDescription(
        key="queue",
        translation_key="queue",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: d.queue_total,
        attrs_fn=_queue_attrs,
        exists_fn=lambda c: not c.is_local,
    ),
    PrusaSensorDescription(
        key="last_job",
        translation_key="last_job",
        device_class=SensorDeviceClass.ENUM,
        options=["completed", "failed", "stopped", "unknown"],
        value_fn=_last_job,
        attrs_fn=_history_attrs,
        exists_fn=lambda c: not c.is_local,
    ),
    PrusaSensorDescription(
        key="attention",
        translation_key="attention",
        value_fn=_dialog_text,
        attrs_fn=_dialog_attrs,
        exists_fn=lambda c: not c.is_local,
    ),
    PrusaSensorDescription(
        key="nozzle_diameter",
        translation_key="nozzle_diameter",
        native_unit_of_measurement=UnitOfLength.MILLIMETERS,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.nozzle_diameter,
    ),
    PrusaSensorDescription(
        key="firmware",
        translation_key="firmware",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.firmware,
    ),
    PrusaSensorDescription(
        key="ip_address",
        translation_key="ip_address",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda d: d.ip_address,
        exists_fn=lambda c: not c.is_local,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up sensors for every printer of the entry."""
    entities = [
        PrusaSensor(coordinator, description)
        for coordinator in entry.runtime_data.coordinators.values()
        for description in SENSORS
        if description.exists_fn(coordinator)
    ]
    async_add_entities(entities)

    async_setup_camera_entities(
        entry,
        async_add_entities,
        lambda controller: [
            PrusaCameraSensor(controller, description)
            for description in CAMERA_SENSORS
            if controller.has(description.feature)
        ],
    )


class PrusaSensor(PrusaPrinterEntity, SensorEntity):
    """A Prusa printer sensor."""

    entity_description: PrusaSensorDescription
    _unrecorded_attributes = frozenset(
        {"jobs", "cancelable_objects", "buttons", "text", "path", "state_reason"}
    )

    def __init__(
        self, coordinator: PrinterCoordinator, description: PrusaSensorDescription
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> Any:
        return self.entity_description.value_fn(self.printer)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self.entity_description.attrs_fn is None:
            return None
        return self.entity_description.attrs_fn(self.printer)


@dataclass(frozen=True, kw_only=True)
class CameraSensorDescription(SensorEntityDescription):
    """A value reported by a Prusa camera."""

    feature: str
    value_fn: Callable[[CameraController], Any]


def _sd_free(controller: CameraController) -> float | None:
    card = controller.value("system", "sd_card") or {}
    if card.get("detected") == 2:  # DISABLE = no card
        return None
    free = card.get("free")
    return round(free / 1024**3, 2) if isinstance(free, (int, float)) else None


CAMERA_SENSORS: tuple[CameraSensorDescription, ...] = (
    CameraSensorDescription(
        key="wifi_signal",
        translation_key="camera_wifi_signal",
        icon="mdi:wifi",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        feature="WiFi",
        value_fn=lambda c: c.value("network", "wifi", "signal_quality"),
    ),
    CameraSensorDescription(
        key="sd_free",
        translation_key="camera_sd_free",
        icon="mdi:micro-sd",
        native_unit_of_measurement=UnitOfInformation.GIGABYTES,
        device_class=SensorDeviceClass.DATA_SIZE,
        suggested_display_precision=2,
        entity_category=EntityCategory.DIAGNOSTIC,
        feature="MicroSd",
        value_fn=_sd_free,
    ),
    CameraSensorDescription(
        key="mcu_temperature",
        translation_key="camera_mcu_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        feature="McuTemp",
        value_fn=lambda c: c.value("camera_status", "mcu_temperature"),
    ),
    CameraSensorDescription(
        key="temperature",
        translation_key="camera_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        feature="ExternalTemp",
        value_fn=lambda c: c.value("sensors", "temperature"),
    ),
    CameraSensorDescription(
        key="humidity",
        translation_key="camera_humidity",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.HUMIDITY,
        state_class=SensorStateClass.MEASUREMENT,
        feature="ExternalHum",
        value_fn=lambda c: c.value("sensors", "humidity"),
    ),
)


class PrusaCameraSensor(PrusaCameraSettingEntity, SensorEntity):
    """A value reported by a Prusa camera."""

    entity_description: CameraSensorDescription

    def __init__(self, controller: CameraController, description: CameraSensorDescription) -> None:
        super().__init__(controller, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> Any:
        return self.entity_description.value_fn(self.controller)
