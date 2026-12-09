"""Whether each screen is connected to Lookout right now."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import CONF_SCREEN_ID, DOMAIN, SIGNAL_CONNECTED
from .hub import LookoutHub


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities([ScreenConnected(hass.data[DOMAIN], entry.data[CONF_SCREEN_ID])])


class ScreenConnected(BinarySensorEntity):
    """On while the screen holds its connection open (it's on, and can show popups)."""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "connected"

    def __init__(self, hub: LookoutHub, screen_id: str) -> None:
        self._hub = hub
        self._screen_id = screen_id
        self._attr_unique_id = f"{screen_id}_connected"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, screen_id)})

    @property
    def is_on(self) -> bool:
        screen = self._hub.screens.get(self._screen_id)
        return screen is not None and screen.connected

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_CONNECTED.format(self._screen_id), self._changed
            )
        )

    @callback
    def _changed(self) -> None:
        self.async_write_ha_state()
