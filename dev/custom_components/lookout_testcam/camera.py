"""Two fake 4:3 cameras whose picture shows a frame counter and the time."""

from __future__ import annotations

from datetime import datetime
import io

from PIL import Image, ImageDraw

from homeassistant.components.camera import Camera


async def async_setup_platform(hass, config, async_add_entities, discovery_info=None):
    async_add_entities([TestCamera("Front door", (40, 70, 110)), TestCamera("Garden", (40, 100, 50))])


class TestCamera(Camera):
    def __init__(self, name: str, colour: tuple[int, int, int]) -> None:
        super().__init__()
        self._attr_name = name
        self._attr_unique_id = f"lookout_testcam_{name.lower().replace(' ', '_')}"
        self._colour = colour
        self._frame = 0

    async def async_camera_image(self, width=None, height=None) -> bytes:
        self._frame += 1
        image = Image.new("RGB", (640, 480), self._colour)
        draw = ImageDraw.Draw(image)
        draw.text((24, 24), f"{self.name}  frame {self._frame}", fill=(255, 255, 255))
        draw.text((24, 48), datetime.now().strftime("%H:%M:%S.%f")[:-3], fill=(255, 255, 255))
        out = io.BytesIO()
        image.save(out, "JPEG", quality=80)
        return out.getvalue()
