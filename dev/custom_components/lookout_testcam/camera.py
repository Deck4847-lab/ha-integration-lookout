"""Fake 4:3 cameras for testing Lookout.

- Front door: snapshots plus a live video stream (dev/run.sh serves a 15 fps test pattern on
  127.0.0.1:8554 that starts after 2 s, a keyframe every second, much like a Reolink sub-stream;
  800x600, while snapshots are 640x480).
- Garden: snapshots only (no video stream), like a camera Lookout can't run live.
- Broken video: says it has video, but its stream address leads nowhere.
The stream addresses carry a made-up login, so tests can check it never reaches the log. Each
camera is a device (see light.py for the Front door camera's lights).
"""

from __future__ import annotations

from datetime import datetime
import io

from PIL import Image, ImageDraw

from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.helpers.device_registry import DeviceInfo

LOGIN = "lookout:not-a-real-secret"


def device(slug: str) -> DeviceInfo:
    return DeviceInfo(identifiers={("lookout_testcam", slug)}, name=slug.replace("_", " ").capitalize())


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities(
        [
            TestCamera("Front door", (40, 70, 110), f"http://{LOGIN}@127.0.0.1:8554/live.ts"),
            TestCamera("Garden", (40, 100, 50), stream="Fluent"),  # named like Reolink's
            TestCamera("Broken video", (110, 50, 40), f"rtsp://{LOGIN}@127.0.0.1:9/nothing"),
        ]
    )


class TestCamera(Camera):
    def __init__(
        self, name: str, colour: tuple[int, int, int], source: str | None = None, stream: str | None = None
    ) -> None:
        super().__init__()
        self._attr_name = name
        slug = name.lower().replace(" ", "_")
        if stream:  # "Garden Fluent": the device's name plus the stream's, as Reolink names them
            self._attr_has_entity_name = True
            self._attr_name = stream
            self.entity_id = f"camera.{slug}"
        self._attr_unique_id = f"lookout_testcam_{slug}"
        self._attr_device_info = device(slug)
        self._colour = colour
        self._frame = 0
        self._source = source
        if source:
            self._attr_supported_features = CameraEntityFeature.STREAM

    async def stream_source(self) -> str | None:
        return self._source

    async def async_camera_image(self, width=None, height=None) -> bytes:
        self._frame += 1
        image = Image.new("RGB", (640, 480), self._colour)
        draw = ImageDraw.Draw(image)
        draw.text((24, 24), f"{self.name}  frame {self._frame}", fill=(255, 255, 255))
        draw.text((24, 48), datetime.now().strftime("%H:%M:%S.%f")[:-3], fill=(255, 255, 255))
        out = io.BytesIO()
        image.save(out, "JPEG", quality=80)
        return out.getvalue()
