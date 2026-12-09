"""Test-only cameras for trying Lookout without real cameras.

Set up from configuration.yaml (`lookout_testcam:`), which makes a config entry so the cameras can
have devices: the Front door camera's device also has a floodlight and a status LED (a settings-type
light, like Reolink's), so tests can check Lookout picks the right light.
"""

from __future__ import annotations

from homeassistant.config_entries import SOURCE_IMPORT, ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv

DOMAIN = "lookout_testcam"
CONFIG_SCHEMA = cv.empty_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    if DOMAIN in config and not hass.config_entries.async_entries(DOMAIN):
        hass.async_create_task(
            hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_IMPORT}, data={})
        )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    await hass.config_entries.async_forward_entry_setups(entry, [Platform.CAMERA, Platform.LIGHT])
    return True
