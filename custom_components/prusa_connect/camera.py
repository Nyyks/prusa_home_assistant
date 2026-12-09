"""Cameras for Prusa Connect: printer cameras and the current print preview."""
from __future__ import annotations

import io
import logging
import time
from typing import Any

from PIL import Image

from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import PrinterCoordinator
from .entity import PrusaPrinterEntity

_LOGGER = logging.getLogger(__name__)

SNAPSHOT_CACHE_SECONDS = 5
_TRANSPOSE = {
    90: Image.Transpose.ROTATE_270,  # Connect rotates clockwise, PIL counter-clockwise
    180: Image.Transpose.ROTATE_180,
    270: Image.Transpose.ROTATE_90,
}


def rotate_jpeg(image: bytes, rotation: int) -> bytes:
    """Rotate a snapshot clockwise by ``rotation`` degrees (runs in the executor)."""
    transpose = _TRANSPOSE.get(rotation % 360)
    if transpose is None:
        return image
    with Image.open(io.BytesIO(image)) as img:
        out = io.BytesIO()
        img.transpose(transpose).save(out, format="JPEG", quality=90)
        return out.getvalue()


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up cameras."""
    entities: list[Camera] = []
    for coordinator in entry.runtime_data.coordinators.values():
        entities.append(PrusaPreviewCamera(coordinator))
        if coordinator.is_local:
            if await coordinator.async_get_snapshot("") is not None:
                entities.append(PrusaLinkCamera(coordinator))
            continue

        known: set[str] = set()

        @callback
        def _add_new_cameras(coordinator: PrinterCoordinator = coordinator, known: set[str] = known) -> None:
            new = []
            for cam in coordinator.data.cameras:
                cam_id = str(cam.get("id"))
                if cam.get("id") is None or cam_id in known:
                    continue
                known.add(cam_id)
                new.append(PrusaConnectCamera(coordinator, cam_id))
            if new:
                async_add_entities(new)

        for cam in coordinator.data.cameras:
            if cam.get("id") is not None:
                known.add(str(cam.get("id")))
                entities.append(PrusaConnectCamera(coordinator, str(cam.get("id"))))
        entry.async_on_unload(coordinator.async_add_listener(_add_new_cameras))

    async_add_entities(entities)


class _CachedCamera(PrusaPrinterEntity, Camera):
    """Camera returning a cached still image."""

    def __init__(self, coordinator: PrinterCoordinator, key: str) -> None:
        PrusaPrinterEntity.__init__(self, coordinator, key)
        Camera.__init__(self)
        self._image: bytes | None = None
        self._image_key: Any = None
        self._image_time = 0.0

    async def _fetch(self) -> bytes | None:
        raise NotImplementedError

    def _cache_key(self) -> Any:
        return None

    def _cache_valid(self) -> bool:
        return time.monotonic() - self._image_time < SNAPSHOT_CACHE_SECONDS

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        key = self._cache_key()
        if self._image is not None and key == self._image_key and self._cache_valid():
            return self._image
        image = await self._fetch()
        if image is not None:
            self._image, self._image_key, self._image_time = image, key, time.monotonic()
        return image or self._image


class PrusaConnectCamera(_CachedCamera):
    """A camera registered in Prusa Connect (snapshots via the cloud)."""

    _attr_translation_key = "printer_camera"

    def __init__(self, coordinator: PrinterCoordinator, camera_id: str) -> None:
        super().__init__(coordinator, f"camera_{camera_id}")
        self.camera_id = camera_id
        name = self._camera.get("name")
        if name:
            self._attr_name = name
        cameras = getattr(coordinator.config_entry.runtime_data, "cameras", None)
        self._controller = cameras.get(camera_id) if cameras else None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if self._controller is not None:
            self.async_on_remove(self._controller.async_add_listener(self._controller_update))

    @callback
    def _controller_update(self) -> None:
        key = (self._stream_url, self._controller.has_webrtc if self._controller else False)
        if key != getattr(self, "_last_stream", None):
            self._last_stream = key
            self.async_write_ha_state()

    @property
    def supported_features(self) -> CameraEntityFeature:
        return CameraEntityFeature.STREAM if self._stream_url else CameraEntityFeature(0)

    @property
    def _camera(self) -> dict[str, Any]:
        for cam in self.printer.cameras:
            if str(cam.get("id")) == self.camera_id:
                return cam
        return {}

    @property
    def _stream_url(self) -> str | None:
        url = self._camera.get("webcamUrl")
        if isinstance(url, str) and url.split(":", 1)[0] in ("rtsp", "rtsps", "http", "https"):
            return url
        # Prusa cameras: the local RTSP stream, once switched on.
        return self._controller.rtsp_url if self._controller is not None else None

    @property
    def _rotation(self) -> int:
        try:
            return int(self._camera.get("rotation") or 0) % 360
        except (TypeError, ValueError):
            return 0

    @property
    def available(self) -> bool:
        return super().available and bool(self._camera)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        cam = self._camera
        return {
            "camera_id": self.camera_id,
            "rotation": cam.get("rotation"),
            "camera_type": cam.get("type"),
            "settings": self._controller is not None,
            "live": bool(self._controller is not None and self._controller.has_webrtc),
        }

    def _cache_key(self) -> Any:
        return self._rotation

    async def stream_source(self) -> str | None:
        return self._stream_url

    async def _fetch(self) -> bytes | None:
        url = (self._camera.get("snapshots") or {}).get("lastSnapshotUrl")
        if not url:
            return None
        image = await self.coordinator.async_get_snapshot(url)
        if image and self._rotation:
            try:
                image = await self.hass.async_add_executor_job(rotate_jpeg, image, self._rotation)
            except (OSError, ValueError) as err:
                _LOGGER.debug("Cannot rotate snapshot of %s: %s", self.entity_id, err)
        return image


class PrusaLinkCamera(_CachedCamera):
    """Camera snapshot served by PrusaLink on the printer."""

    _attr_translation_key = "printer_camera"

    def __init__(self, coordinator: PrinterCoordinator) -> None:
        super().__init__(coordinator, "camera")

    async def _fetch(self) -> bytes | None:
        return await self.coordinator.async_get_snapshot("")


class PrusaPreviewCamera(_CachedCamera):
    """Thumbnail of the G-code that is currently printed."""

    _attr_translation_key = "job_preview"

    def __init__(self, coordinator: PrinterCoordinator) -> None:
        super().__init__(coordinator, "job_preview")

    @property
    def available(self) -> bool:
        return super().available and self.printer.preview_url is not None

    def _cache_key(self) -> Any:
        return self.printer.preview_url

    def _cache_valid(self) -> bool:
        return True  # The preview only changes with the job (cache key).

    async def _fetch(self) -> bytes | None:
        return await self.coordinator.async_get_preview()
