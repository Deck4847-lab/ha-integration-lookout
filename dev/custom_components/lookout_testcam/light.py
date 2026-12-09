"""Lights on the Front door test camera's device: a floodlight (the one Lookout switches) and a
status LED (a settings-type light, which Lookout must leave alone)."""

from __future__ import annotations

from homeassistant.components.light import ColorMode, LightEntity
from homeassistant.const import EntityCategory

from .camera import device


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities(
        [
            TestLight("Front door floodlight", "front_door"),
            TestLight("Front door status LED", "front_door", EntityCategory.CONFIG),
        ]
    )


class TestLight(LightEntity):
    _attr_color_mode = ColorMode.ONOFF
    _attr_supported_color_modes = {ColorMode.ONOFF}
    _attr_is_on = False

    def __init__(self, name: str, camera: str, category: EntityCategory | None = None) -> None:
        self._attr_name = name
        self._attr_unique_id = f"lookout_testcam_{name.lower().replace(' ', '_')}"
        self._attr_device_info = device(camera)
        self._attr_entity_category = category

    async def async_turn_on(self, **kwargs) -> None:
        self._attr_is_on = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs) -> None:
        self._attr_is_on = False
        self.async_write_ha_state()
