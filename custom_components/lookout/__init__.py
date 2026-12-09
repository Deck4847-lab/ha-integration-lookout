"""Lookout: camera popups on TVs, pushed from Home Assistant.

Screens (TVs and boxes running the Streamline launcher) pair themselves: the screen shows a code
and Home Assistant lists it under Discovered; confirming makes the screen a device with its own
key. Each screen keeps one HTTPS connection open to Home Assistant, which pushes popups down it.
"""

from __future__ import annotations

import logging

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.typing import ConfigType

from .const import (
    ATTR_CAMERA,
    ATTR_PAUSE,
    ATTR_SCREENS,
    ATTR_SECONDS,
    ATTR_SNOOZE_MINUTES,
    ATTR_SNOOZE_TIMER,
    ATTR_TITLE,
    CONF_KIND,
    CONF_MODEL,
    CONF_SCREEN_ID,
    DOMAIN,
    KIND_SCREEN,
    SERVICE_CLOSE_POPUP,
    SERVICE_SHOW_CAMERA,
)
from .hub import LookoutHub, Screen
from .views import VIEWS

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
PLATFORMS = [Platform.BINARY_SENSOR]

SHOW_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_CAMERA): cv.entity_domain("camera"),
        vol.Optional(ATTR_SCREENS): vol.All(cv.ensure_list, [cv.string]),
        vol.Optional(ATTR_TITLE): vol.All(cv.string, vol.Length(max=60)),
        vol.Optional(ATTR_SECONDS): vol.All(vol.Coerce(int), vol.Range(min=5, max=600)),
        vol.Optional(ATTR_PAUSE, default=False): cv.boolean,
        vol.Optional(ATTR_SNOOZE_TIMER): cv.entity_domain("timer"),
        vol.Optional(ATTR_SNOOZE_MINUTES): vol.All(vol.Coerce(int), vol.Range(min=1, max=1440)),
    }
)
CLOSE_SCHEMA = vol.Schema({vol.Optional(ATTR_SCREENS): vol.All(cv.ensure_list, [cv.string])})


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up what Lookout needs before any screen exists: its endpoints and actions."""
    hub = LookoutHub(hass)
    hass.data[DOMAIN] = hub
    for view in VIEWS:
        hass.http.register_view(view())
    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, hub.close_all)

    def screens_for(call: ServiceCall) -> list[Screen]:
        device_ids = call.data.get(ATTR_SCREENS)
        if not device_ids:
            return list(hub.screens.values())
        registry = dr.async_get(hass)
        found: list[Screen] = []
        for device_id in device_ids:
            device = registry.async_get(device_id)
            screen_ids = [i for d, i in device.identifiers if d == DOMAIN] if device else []
            if not screen_ids:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="not_a_screen",
                    translation_placeholders={"device": device_id},
                )
            screen = hub.screens.get(screen_ids[0])
            if screen is not None:
                found.append(screen)
        return found

    def report(screens: list[Screen]) -> ServiceResponse:
        return {
            "shown_on": [s.name for s in screens if s.connected],
            "offline": [s.name for s in screens if not s.connected],
        }

    async def show_camera(call: ServiceCall) -> ServiceResponse:
        camera = call.data[ATTR_CAMERA]
        state = hass.states.get(camera)
        if state is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="no_camera",
                translation_placeholders={"camera": camera},
            )
        title = call.data.get(ATTR_TITLE) or hub.camera_name(camera)
        screens = screens_for(call)
        for screen in screens:
            hub.show(
                screen,
                camera,
                title,
                call.data.get(ATTR_SECONDS),
                call.data[ATTR_PAUSE],
                call.data.get(ATTR_SNOOZE_TIMER),
                call.data.get(ATTR_SNOOZE_MINUTES),
            )
        return report(screens)

    async def close_popup(call: ServiceCall) -> ServiceResponse:
        screens = screens_for(call)
        for screen in screens:
            hub.close(screen)
        return report(screens)

    hass.services.async_register(
        DOMAIN, SERVICE_SHOW_CAMERA, show_camera, SHOW_SCHEMA, SupportsResponse.OPTIONAL
    )
    hass.services.async_register(
        DOMAIN, SERVICE_CLOSE_POPUP, close_popup, CLOSE_SCHEMA, SupportsResponse.OPTIONAL
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """The hub entry needs nothing more; a screen entry becomes a device."""
    if entry.data.get(CONF_KIND) != KIND_SCREEN:
        return True
    hub: LookoutHub = hass.data[DOMAIN]
    hub.register(entry)
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, entry.data[CONF_SCREEN_ID])},
        name=entry.title,
        manufacturer="Lookout",
        model=entry.data.get(CONF_MODEL),
    )
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    if entry.data.get(CONF_KIND) != KIND_SCREEN:
        return True
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        hass.data[DOMAIN].unregister(entry.data[CONF_SCREEN_ID])
    return unloaded
