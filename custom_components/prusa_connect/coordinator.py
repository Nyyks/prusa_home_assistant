"""Data coordinators for Prusa Connect (cloud) and PrusaLink (local) printers."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import timedelta
import logging
import time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    PrusaConnectAuthError,
    PrusaConnectClient,
    PrusaConnectCommandError,
    PrusaConnectError,
    PrusaLinkClient,
)
from .const import (
    CAMERAS_REFRESH,
    COMMANDS_REFRESH,
    CONNECT_URL,
    DOMAIN,
    FIRMWARE_DOWNLOADS_URL,
    FIRMWARE_INSTALL_TIMEOUT,
    FIRMWARE_PAGES,
    FIRMWARE_TRANSFER_TIMEOUT,
    HISTORY_REFRESH,
    JOB_DETAIL_REFRESH,
    MATERIAL_TEMPERATURES,
    QUEUE_REFRESH,
    STATE_OFFLINE,
    STATE_PAUSED,
    STATE_PRINTING,
)

_LOGGER = logging.getLogger(__name__)

FIRMWARE_POLL_SECONDS = 5


def _num(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


@dataclass
class PrinterData:
    """Normalised snapshot of one printer."""

    printer: dict[str, Any] = field(default_factory=dict)
    job: dict[str, Any] | None = None
    job_detail: dict[str, Any] | None = None
    queue: list[dict[str, Any]] = field(default_factory=list)
    queue_total: int = 0
    history: list[dict[str, Any]] = field(default_factory=list)
    cameras: list[dict[str, Any]] = field(default_factory=list)
    supported_commands: dict[str, dict[str, Any]] = field(default_factory=dict)
    printer_type: dict[str, Any] = field(default_factory=dict)
    is_local: bool = False

    # -- identity ---------------------------------------------------------------

    @property
    def name(self) -> str | None:
        return self.printer.get("name") or self.printer.get("hostname")

    @property
    def model(self) -> str | None:
        return (
            self.printer.get("printer_type_name")
            or self.printer.get("printer_model")
            or self.printer.get("type")
        )

    @property
    def firmware(self) -> str | None:
        return self.printer.get("firmware")

    @property
    def serial(self) -> str | None:
        return self.printer.get("sn") or self.printer.get("serial")

    @property
    def ip_address(self) -> str | None:
        info = self.printer.get("network_info") or {}
        return info.get("lan_ipv4") or info.get("wifi_ipv4") or self.printer.get("ip")

    # -- state ------------------------------------------------------------------

    @property
    def state(self) -> str:
        for key in ("connect_state", "printer_state", "state"):
            value = self.printer.get(key)
            if value:
                return str(value).upper()
        return "UNKNOWN"

    @property
    def is_online(self) -> bool:
        return self.state not in (STATE_OFFLINE, "UNKNOWN")

    @property
    def is_printing(self) -> bool:
        return self.state == STATE_PRINTING

    @property
    def is_paused(self) -> bool:
        return self.state in (STATE_PAUSED, "PAUSING")

    @property
    def has_job(self) -> bool:
        """A current (or just finished, not yet cleared) job exists."""
        return self.job is not None and self.state not in (STATE_OFFLINE, "IDLE", "READY")

    @property
    def dialog(self) -> dict[str, Any] | None:
        dialog = self.printer.get("dialog_info")
        return dialog if isinstance(dialog, dict) and dialog else None

    # -- telemetry --------------------------------------------------------------

    @property
    def temps(self) -> dict[str, Any]:
        temp = self.printer.get("temp")
        return temp if isinstance(temp, dict) else {}

    def _tool(self) -> dict[str, Any]:
        tools = self.printer.get("tools")
        if isinstance(tools, dict) and tools:
            for tool in tools.values():
                if isinstance(tool, dict) and tool.get("active"):
                    return tool
            first = next(iter(tools.values()))
            return first if isinstance(first, dict) else {}
        return {}

    @property
    def nozzle_temp(self) -> float | None:
        return _num(self.temps.get("temp_nozzle", self._tool().get("temp")))

    @property
    def nozzle_target(self) -> float | None:
        return _num(self.temps.get("target_nozzle"))

    @property
    def bed_temp(self) -> float | None:
        return _num(self.temps.get("temp_bed"))

    @property
    def bed_target(self) -> float | None:
        return _num(self.temps.get("target_bed"))

    @property
    def chamber(self) -> dict[str, Any]:
        chamber = self.printer.get("chamber")
        return chamber if isinstance(chamber, dict) else {}

    @property
    def chamber_temp(self) -> float | None:
        return _num(self.chamber.get("temp", self.temps.get("temp_chamber")))

    @property
    def chamber_target(self) -> float | None:
        return _num(self.chamber.get("target_temp"))

    @property
    def chamber_led(self) -> float | None:
        return _num(self.chamber.get("led_intensity"))

    @property
    def speed(self) -> float | None:
        return _num(self.printer.get("speed"))

    @property
    def flow(self) -> float | None:
        return _num(self.printer.get("flow"))

    @property
    def axis_z(self) -> float | None:
        return _num(self.printer.get("axis_z"))

    @property
    def fan_hotend(self) -> float | None:
        return _num(self._tool().get("fan_hotend", self.printer.get("fan_hotend", self.printer.get("fan_extruder"))))

    @property
    def fan_print(self) -> float | None:
        return _num(self._tool().get("fan_print", self.printer.get("fan_print")))

    @property
    def nozzle_diameter(self) -> float | None:
        return _num(self._tool().get("nozzle_diameter", self.printer.get("nozzle_diameter")))

    @property
    def material(self) -> str | None:
        tool = self._tool()
        if tool.get("material") and tool.get("material") != "---":
            return tool["material"]
        filament = self.printer.get("filament")
        if isinstance(filament, dict) and filament.get("material") not in (None, "---"):
            return filament["material"]
        return None

    # -- job --------------------------------------------------------------------

    def _job(self, key: str) -> Any:
        return (self.job or {}).get(key) if self.has_job else None

    @property
    def job_id(self) -> int | None:
        value = (self.job or {}).get("id")
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    @property
    def job_name(self) -> str | None:
        job = self.job or {}
        if not self.has_job:
            return None
        file = job.get("file") if isinstance(job.get("file"), dict) else {}
        return job.get("display_name") or file.get("display_name") or file.get("name") or job.get("path")

    @property
    def progress(self) -> float | None:
        return _num(self._job("progress"))

    @property
    def time_remaining(self) -> int | None:
        value = _num(self._job("time_remaining"))
        return int(value) if value is not None and value >= 0 else None

    @property
    def time_printing(self) -> int | None:
        value = _num(self._job("time_printing"))
        return int(value) if value is not None else None

    @property
    def job_start(self) -> float | None:
        return _num(self._job("start"))

    @property
    def preview_url(self) -> str | None:
        job = self.job or {}
        if not self.has_job:
            return None
        file = job.get("file") if isinstance(job.get("file"), dict) else {}
        refs = file.get("refs") if isinstance(file.get("refs"), dict) else {}
        return job.get("preview_url") or file.get("preview_url") or refs.get("thumbnail") or refs.get("icon")

    @property
    def cancelable_objects(self) -> list[dict[str, Any]]:
        detail = self.job_detail or {}
        if detail.get("id") != self.job_id:
            return []
        cancelable = detail.get("cancelable") or {}
        objects = cancelable.get("objects") if isinstance(cancelable, dict) else None
        if objects is None:
            objects = detail.get("cancelable_objects")
        return [
            {"id": o.get("id"), "name": o.get("name"), "canceled": bool(o.get("canceled"))}
            for o in objects or []
            if isinstance(o, dict)
        ]

    @property
    def last_job(self) -> dict[str, Any] | None:
        return self.history[0] if self.history else None

    # -- commands ---------------------------------------------------------------

    # -- firmware ---------------------------------------------------------------

    @property
    def firmware_support(self) -> dict[str, Any]:
        support = self.printer.get("support")
        return support if isinstance(support, dict) else {}

    @property
    def firmware_installed(self) -> str | None:
        return self.firmware_support.get("current") or self.firmware

    @property
    def firmware_latest(self) -> str | None:
        return self.firmware_support.get("latest") or None

    @property
    def firmware_update_allowed(self) -> bool:
        """Connect offers remote firmware updates for this printer (web app rule)."""
        allowed = self.printer.get("allowed_functionalities")
        if not isinstance(allowed, list) or "fw_update" not in allowed:
            return False
        maker = self.printer.get("decision_maker")
        return maker in (None, "firmware")

    @property
    def firmware_release_url(self) -> str | None:
        slug = FIRMWARE_PAGES.get(str(self.printer.get("printer_type")))
        return f"{FIRMWARE_DOWNLOADS_URL}/{slug}" if slug else None

    def command_available(self, command: str) -> bool:
        """Whether ``command`` is supported and executable in the current state."""
        if not self.is_online:
            return False
        if self.is_local or not self.supported_commands:
            return True
        definition = self.supported_commands.get(command)
        if definition is None:
            return False
        states = definition.get("executable_from_state") or []
        return not states or self.state in states

    def command_supported(self, command: str) -> bool:
        if self.is_local:
            return False
        if not self.supported_commands:
            return True
        return command in self.supported_commands

    def type_param(self, name: str) -> dict[str, Any]:
        params = self.printer_type.get("parameters") or {}
        value = params.get(name)
        return value if isinstance(value, dict) else {}


class PrinterCoordinator(DataUpdateCoordinator[PrinterData]):
    """Base coordinator for a single printer."""

    config_entry: ConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, printer_id: str, interval: int
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{printer_id}",
            update_interval=timedelta(seconds=interval),
            config_entry=entry,
        )
        self.printer_id = printer_id
        self.data = PrinterData()

    @property
    def is_local(self) -> bool:
        return False

    @property
    def configuration_url(self) -> str | None:
        return None

    async def async_command(self, command: str, kwargs: dict[str, Any] | None = None) -> Any:
        raise NotImplementedError

    async def async_get_preview(self) -> bytes | None:
        raise NotImplementedError

    async def async_list_files(self, path: str | None = None) -> dict[str, Any]:
        raise NotImplementedError

    async def async_print_file(self, path: str) -> None:
        raise NotImplementedError

    def _raise(self, err: PrusaConnectError) -> None:
        if isinstance(err, PrusaConnectAuthError):
            self.config_entry.async_start_reauth(self.hass)
            raise HomeAssistantError(f"Prusa Connect authentication failed: {err}") from err
        raise HomeAssistantError(str(err)) from err


class CloudPrinterCoordinator(PrinterCoordinator):
    """Polls one printer through the Prusa Connect cloud API."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: PrusaConnectClient,
        uuid: str,
        interval: int,
        printer_types: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(hass, entry, uuid, interval)
        self.client = client
        self.uuid = uuid
        self._printer_types = printer_types or {}
        self._last: dict[str, float] = {}
        self.data = PrinterData()
        # Firmware update in progress: phase "transfer" or "install".
        self.firmware_phase: str | None = None
        self.firmware_progress: float | None = None
        self.firmware_target: str | None = None
        self._firmware_since = 0.0

    @property
    def configuration_url(self) -> str:
        return f"{CONNECT_URL}/printer/{self.uuid}"

    def _due(self, key: str, every: float, force: bool = False) -> bool:
        now = time.monotonic()
        last = self._last.get(key)
        if force or last is None or now - last >= every:
            self._last[key] = now
            return True
        return False

    def force_refresh(self, *keys: str) -> None:
        for key in keys:
            self._last.pop(key, None)

    async def _async_update_data(self) -> PrinterData:
        try:
            return await self._fetch()
        except PrusaConnectAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except PrusaConnectError as err:
            raise UpdateFailed(str(err)) from err

    async def _fetch(self) -> PrinterData:
        old = self.data or PrinterData()
        data = PrinterData(
            queue=old.queue,
            queue_total=old.queue_total,
            history=old.history,
            cameras=old.cameras,
            supported_commands=old.supported_commands,
            job_detail=old.job_detail,
            printer_type=old.printer_type,
        )
        printer = await self.client.get_printer(self.uuid)
        _LOGGER.debug("Printer %s payload: %s", self.uuid, printer)
        data.printer = printer
        job = printer.get("job_info")
        data.job = job if isinstance(job, dict) and job else None
        data.printer_type = self._printer_types.get(str(printer.get("printer_type")), {})

        if data.job_id != old.job_id:
            self.force_refresh("queue", "history", "job_detail")
        if old.printer and data.state != old.state:
            self.force_refresh("queue", "history", "commands")

        optional = (
            ("commands", COMMANDS_REFRESH, self._update_commands),
            ("queue", QUEUE_REFRESH, self._update_queue),
            ("history", HISTORY_REFRESH, self._update_history),
            ("cameras", CAMERAS_REFRESH, self._update_cameras),
        )
        for key, every, func in optional:
            if self._due(key, every):
                try:
                    await func(data)
                except PrusaConnectAuthError:
                    raise
                except PrusaConnectError as err:
                    _LOGGER.debug("Updating %s for %s failed: %s", key, self.uuid, err)
                    self._last.pop(key, None)

        if data.has_job and data.job_id is not None:
            if self._due("job_detail", JOB_DETAIL_REFRESH):
                try:
                    data.job_detail = await self.client.get_job(self.uuid, data.job_id)
                except PrusaConnectAuthError:
                    raise
                except PrusaConnectError as err:
                    _LOGGER.debug("Job detail for %s failed: %s", self.uuid, err)
        else:
            data.job_detail = None
        return data

    async def _update_commands(self, data: PrinterData) -> None:
        commands = await self.client.get_supported_commands(self.uuid)
        data.supported_commands = {
            str(c.get("command")): c for c in commands if c.get("command")
        }

    async def _update_queue(self, data: PrinterData) -> None:
        data.queue, data.queue_total = await self.client.get_queue(self.uuid)

    async def _update_history(self, data: PrinterData) -> None:
        data.history = await self.client.get_history(self.uuid)

    async def _update_cameras(self, data: PrinterData) -> None:
        data.cameras = await self.client.get_cameras(self.uuid)

    # -- actions ----------------------------------------------------------------

    def _validate(self, command: str, kwargs: dict[str, Any]) -> dict[str, Any]:
        definition = self.data.supported_commands.get(command) if self.data else None
        if not self.data or not self.data.supported_commands or definition is None:
            if self.data and self.data.supported_commands and definition is None:
                raise HomeAssistantError(
                    f"The printer does not support the command {command}. Supported: "
                    + ", ".join(sorted(self.data.supported_commands))
                )
            return kwargs
        args = [a for a in definition.get("args") or [] if isinstance(a, dict) and a.get("name")]
        if not args:
            return kwargs
        names = {a["name"] for a in args}
        missing = [
            a["name"]
            for a in args
            if a.get("required") and a.get("input", True) and a["name"] not in kwargs
        ]
        if missing:
            raise HomeAssistantError(
                f"{command} requires the argument(s): {', '.join(missing)}"
            )
        return {k: v for k, v in kwargs.items() if k in names} if names else kwargs

    async def async_command(self, command: str, kwargs: dict[str, Any] | None = None) -> Any:
        kwargs = self._validate(command, dict(kwargs or {}))
        try:
            result = await self.client.send_command(self.uuid, command, kwargs)
        except PrusaConnectError as err:
            self._raise(err)
        self.force_refresh("queue", "commands")
        await self.async_refresh()
        return result

    async def async_queue(self, action: str, **kwargs: Any) -> None:
        try:
            if action == "add":
                await self.client.queue_add(self.uuid, **kwargs)
            elif action == "remove":
                await self.client.queue_remove(self.uuid, kwargs["job_id"])
            elif action == "move":
                await self.client.queue_move(self.uuid, kwargs["job_id"], kwargs["position"])
            elif action == "clear":
                await self.client.queue_clear(self.uuid)
            elif action == "retry":
                await self.client.queue_retry(self.uuid, kwargs["job_id"])
        except PrusaConnectError as err:
            self._raise(err)
        self.force_refresh("queue")
        await self.async_refresh()

    async def async_print_file(self, path: str) -> None:
        """Print a file from printer storage now (as the Connect web app does)."""
        await self.async_queue("add", path=path, position=0, set_ready=True)

    async def async_get_preview(self) -> bytes | None:
        url = self.data.preview_url if self.data else None
        if not url:
            return None
        image, _ = await self.client.get_bytes(url)
        return image

    async def async_get_snapshot(self, url: str) -> bytes | None:
        image, _ = await self.client.get_bytes(url)
        return image

    async def async_list_files(self, path: str | None = None) -> dict[str, Any]:
        try:
            storages = await self.client.get_storages(self.uuid)
            files = await self.client.get_files(self.uuid, path)
        except PrusaConnectError as err:
            self._raise(err)
        return {
            "storages": [
                {
                    "name": s.get("name"),
                    "path": s.get("mountpoint") or s.get("path"),
                    "type": s.get("type"),
                    "read_only": s.get("read_only"),
                    "free_space": s.get("free_space"),
                }
                for s in storages
            ],
            "path": path,
            "files": [_file_entry(f) for f in files],
        }

    # -- firmware update ------------------------------------------------------

    @callback
    def _firmware_state(self, phase: str | None, progress: float | None = None) -> None:
        self.firmware_phase, self.firmware_progress = phase, progress
        self._firmware_since = time.monotonic()
        self.async_update_listeners()

    def firmware_in_progress(self) -> bool:
        """Transfer running, or flashing until the new version shows up."""
        if self.firmware_phase == "install":
            done = _fw_base(self.data.firmware_installed) == _fw_base(self.firmware_target)
            if done or time.monotonic() - self._firmware_since > FIRMWARE_INSTALL_TIMEOUT:
                self.firmware_phase = self.firmware_progress = None
        return self.firmware_phase is not None

    async def async_install_firmware(self, version: str | None = None) -> None:
        """Send the firmware to the printer and flash it, like the Connect web app."""
        data = self.data
        target = version or data.firmware_latest
        if not target:
            raise HomeAssistantError("Prusa Connect does not report a firmware version to install")
        if not data.firmware_update_allowed:
            raise HomeAssistantError(
                "Prusa Connect does not offer remote firmware updates for this printer"
            )
        if not data.is_online:
            raise HomeAssistantError("The printer is offline")
        if self.firmware_phase == "transfer":
            raise HomeAssistantError("A firmware transfer is already running")
        self.firmware_target = target
        self._firmware_state("transfer", 0)
        try:
            firmware = await self.client.get_printer_firmware(self.uuid, version=target)
            if not firmware or not firmware.get("hash"):
                raise HomeAssistantError(
                    f"Prusa Connect has no firmware file {target} for this printer"
                )
            if not firmware.get("path"):
                if not firmware.get("transferring") and not firmware.get("planned"):
                    storages = await self.client.get_storages(self.uuid)
                    destination = firmware_destination(
                        storages, firmware.get("name") or firmware.get("display_name")
                    )
                    if not destination:
                        raise HomeAssistantError(
                            "The printer has no writable storage (USB drive) for the firmware"
                        )
                    await self.client.download_to_printer(
                        self.uuid, firmware.get("team_id"), firmware["hash"], destination
                    )
                firmware = await self._wait_for_firmware_transfer(firmware)
            await self.async_refresh()
            if self.data.supported_commands and not self.data.command_available("FLASH"):
                raise HomeAssistantError(
                    "The firmware was transferred to the printer. It can be installed "
                    "once the printer is idle (IDLE, READY, FINISHED or STOPPED)."
                )
            await self.client.send_command(self.uuid, "FLASH", {"path": firmware["path"]})
        except PrusaConnectError as err:
            self._firmware_state(None)
            self._raise(err)
        except BaseException:
            self._firmware_state(None)
            raise
        self._firmware_state("install")

    async def _wait_for_firmware_transfer(self, firmware: dict[str, Any]) -> dict[str, Any]:
        start = last_activity = time.monotonic()
        while time.monotonic() - start < FIRMWARE_TRANSFER_TIMEOUT:
            await asyncio.sleep(FIRMWARE_POLL_SECONDS)
            current = await self.client.get_printer_firmware(
                self.uuid, file_hash=firmware["hash"], team_id=firmware.get("team_id")
            ) or {}
            if current.get("path"):
                self._firmware_state("transfer", 100)
                return current
            planned = current.get("planned") or {}
            if isinstance(planned, dict) and (planned.get("abort_reason") or planned.get("rejected")):
                reason = planned.get("abort_reason") or "rejected"
                raise HomeAssistantError(f"The printer aborted the firmware transfer ({reason})")
            transferring = current.get("transferring")
            if isinstance(transferring, dict) or planned:
                last_activity = time.monotonic()
                progress = _num((transferring or {}).get("progress")) if transferring else 0
                self._firmware_state("transfer", max(0.0, min(100.0, progress or 0.0)))
            elif time.monotonic() - last_activity > 120:
                raise HomeAssistantError("The printer did not start the firmware transfer")
        raise HomeAssistantError("The firmware transfer to the printer timed out")

    def unload_kwargs(self) -> dict[str, Any]:
        material = (self.data.material or "PLA").upper() if self.data else "PLA"
        nozzle, bed = MATERIAL_TEMPERATURES.get(material, (230, 0))
        return {"filament": material, "nozzle_temperature": nozzle, "bed_temperature": bed}


def _fw_base(version: str | None) -> str | None:
    return str(version).split("+")[0].strip() if version else None


_STORAGE_ORDER = {"USB": 0, "SD_CARD": 1}


def firmware_destination(storages: list[dict[str, Any]], name: str | None) -> str | None:
    """Where the web app puts firmware: first writable storage, USB preferred."""
    if not name:
        return None
    usable = [
        s for s in storages
        if not s.get("read_only") and not s.get("corrupted") and s.get("mountpoint")
    ]
    if not usable:
        return None
    usable.sort(key=lambda s: _STORAGE_ORDER.get(str(s.get("type") or ""), 2))
    return f"{str(usable[0]['mountpoint']).rstrip('/')}/{name.lstrip('/')}"


def _file_entry(item: dict[str, Any]) -> dict[str, Any]:
    meta = item.get("meta") if isinstance(item.get("meta"), dict) else {}
    return {
        "name": item.get("display_name") or item.get("name"),
        "path": item.get("path") or item.get("display_path"),
        "type": item.get("type"),
        "size": item.get("size"),
        "m_timestamp": item.get("m_timestamp"),
        "preview_url": item.get("preview_url"),
        "material": meta.get("filament_type"),
        "estimated_print_time": meta.get("estimated_print_time"),
        "layer_height": meta.get("layer_height"),
        "printer_model": meta.get("printer_model"),
    }


class LocalPrinterCoordinator(PrinterCoordinator):
    """Polls a printer over the local PrusaLink API."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: PrusaLinkClient,
        printer_id: str,
        interval: int,
    ) -> None:
        super().__init__(hass, entry, printer_id, interval)
        self.client = client
        self.data = PrinterData(is_local=True)
        self._info: dict[str, Any] = {}

    @property
    def is_local(self) -> bool:
        return True

    @property
    def configuration_url(self) -> str:
        return self.client.host

    async def _async_update_data(self) -> PrinterData:
        try:
            if not self._info:
                try:
                    self._info = await self.client.validate()
                except PrusaConnectAuthError:
                    raise
                except PrusaConnectError:
                    self._info = {}
            status = await self.client.get_status()
            job = None
            if status.get("job"):
                job = await self.client.get_job()
        except PrusaConnectAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except PrusaConnectError as err:
            raise UpdateFailed(str(err)) from err

        printer_status = status.get("printer") or {}
        printer: dict[str, Any] = {
            "name": self._info.get("name") or self._info.get("hostname"),
            "printer_type_name": self._info.get("printer_type") or self._info.get("text"),
            "firmware": self._info.get("firmware") or (self._info.get("server")),
            "sn": self._info.get("serial"),
            "nozzle_diameter": self._info.get("nozzle_diameter"),
            "state": printer_status.get("state"),
            "temp": {
                "temp_nozzle": printer_status.get("temp_nozzle"),
                "target_nozzle": printer_status.get("target_nozzle"),
                "temp_bed": printer_status.get("temp_bed"),
                "target_bed": printer_status.get("target_bed"),
            },
            "axis_z": printer_status.get("axis_z"),
            "speed": printer_status.get("speed"),
            "flow": printer_status.get("flow"),
            "fan_hotend": printer_status.get("fan_hotend"),
            "fan_print": printer_status.get("fan_print"),
            "filament": {"material": printer_status.get("material")},
        }
        job_info = None
        if job:
            file = job.get("file") or {}
            job_info = {
                "id": job.get("id"),
                "state": job.get("state"),
                "progress": job.get("progress"),
                "time_remaining": job.get("time_remaining"),
                "time_printing": job.get("time_printing"),
                "display_name": file.get("display_name") or file.get("name"),
                "path": f"{file.get('path', '')}/{file.get('name', '')}",
                "file": file,
            }
        return PrinterData(printer=printer, job=job_info, is_local=True)

    async def async_command(self, command: str, kwargs: dict[str, Any] | None = None) -> Any:
        job_id = self.data.job_id if self.data else None
        try:
            if command in ("PAUSE_PRINT", "RESUME_PRINT", "STOP_PRINT"):
                if job_id is None:
                    raise HomeAssistantError("There is no active print job")
                if command == "PAUSE_PRINT":
                    await self.client.pause_job(job_id)
                elif command == "RESUME_PRINT":
                    await self.client.resume_job(job_id)
                else:
                    await self.client.stop_job(job_id)
            else:
                raise HomeAssistantError(
                    f"{command} is only available through Prusa Connect (cloud connection)"
                )
        except PrusaConnectError as err:
            self._raise(err)
        await self.async_refresh()
        return None

    async def async_get_preview(self) -> bytes | None:
        url = self.data.preview_url if self.data else None
        return await self.client.get_bytes(url) if url else None

    async def async_get_snapshot(self, url: str) -> bytes | None:
        return await self.client.get_bytes("/api/v1/cameras/snap")

    async def async_print_file(self, path: str) -> None:
        try:
            await self.client.start_print(path)
        except PrusaConnectError as err:
            self._raise(err)
        await self.async_refresh()

    async def async_list_files(self, path: str | None = None) -> dict[str, Any]:
        try:
            storages = await self.client.get_storages()
            storage_list = [
                {
                    "name": s.get("name"),
                    "path": s.get("path"),
                    "type": s.get("type"),
                    "read_only": s.get("read_only"),
                    "free_space": s.get("free_space"),
                }
                for s in storages
                if s.get("available", True)
            ]
            target = path or (storage_list[0]["path"] if storage_list else "/usb")
            folder = await self.client.get_folder(target) or {}
        except PrusaConnectError as err:
            self._raise(err)
        files = []
        for child in folder.get("children") or []:
            refs = child.get("refs") or {}
            files.append(
                {
                    "name": child.get("display_name") or child.get("name"),
                    "path": f"{target.rstrip('/')}/{child.get('name')}",
                    "type": "FOLDER" if child.get("type") == "FOLDER" else "PRINT_FILE",
                    "size": child.get("size"),
                    "m_timestamp": child.get("m_timestamp"),
                    "preview_url": refs.get("thumbnail") or refs.get("icon"),
                }
            )
        return {"storages": storage_list, "path": target, "files": files}
