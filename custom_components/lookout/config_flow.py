"""Setting up Lookout and pairing screens."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    SOURCE_IGNORE,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
    OptionsFlowWithReload,
)
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import (
    CONF_CAMERAS,
    CONF_KEY_HASH,
    CONF_KIND,
    CONF_MODEL,
    CONF_SCREEN_ID,
    CONF_SECONDS,
    DEFAULT_SECONDS,
    DOMAIN,
    HUB_UNIQUE_ID,
    KIND_HUB,
    KIND_SCREEN,
)
from .hub import JoinRequest, LookoutHub, hash_secret


class LookoutConfigFlow(ConfigFlow, domain=DOMAIN):
    """Add Lookout once by hand; screens then turn up under Discovered."""

    VERSION = 1

    def __init__(self) -> None:
        self._request_id: str | None = None

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        await self.async_set_unique_id(HUB_UNIQUE_ID)
        self._abort_if_unique_id_configured()
        if user_input is not None:
            return self.async_create_entry(title="Lookout", data={CONF_KIND: KIND_HUB})
        return self.async_show_form(step_id="user")

    async def async_step_integration_discovery(
        self, discovery_info: dict[str, Any]
    ) -> ConfigFlowResult:
        """A screen asked to pair (sent by Lookout's own pairing endpoint)."""
        req = self._join(discovery_info.get("request_id"))
        if req is None:
            return self.async_abort(reason="expired")
        existing = await self.async_set_unique_id(req.screen_id, raise_on_progress=False)
        if existing is not None and existing.source == SOURCE_IGNORE:
            self._hub.drop_join(req)
            return self.async_abort(reason="ignored")
        self._request_id = req.request_id
        req.flow_id = self.flow_id
        self.context["title_placeholders"] = {"name": req.name}
        return await self.async_step_confirm()

    async def async_step_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        req = self._join(self._request_id)
        if req is None:
            return self.async_abort(reason="expired")
        if user_input is None:
            return self.async_show_form(
                step_id="confirm",
                description_placeholders={
                    "name": req.name,
                    "model": req.model,
                    "code": req.code,
                    "remote": req.remote,
                },
            )

        key = self._hub.approve(req)
        data = {
            CONF_KIND: KIND_SCREEN,
            CONF_SCREEN_ID: req.screen_id,
            CONF_MODEL: req.model,
            CONF_KEY_HASH: hash_secret(key),
        }
        existing = self.hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, req.screen_id)
        if existing is not None and existing.source != SOURCE_IGNORE:
            # The same screen paired again (e.g. the launcher was reinstalled): new key, same device.
            return self.async_update_reload_and_abort(existing, data=data, reason="repaired")
        return self.async_create_entry(
            title=req.name,
            data=data,
            options={CONF_SECONDS: DEFAULT_SECONDS},
        )

    @property
    def _hub(self) -> LookoutHub:
        return self.hass.data[DOMAIN]

    def _join(self, request_id: str | None) -> JoinRequest | None:
        if not request_id or DOMAIN not in self.hass.data:
            return None
        self._hub.prune_joins()
        req = self._hub.joins.get(request_id)
        return req if req is not None and req.status == "pending" else None

    @classmethod
    @callback
    def async_supports_options_flow(cls, config_entry: ConfigEntry) -> bool:
        return config_entry.data.get(CONF_KIND) == KIND_SCREEN

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return ScreenOptionsFlow()


class ScreenOptionsFlow(OptionsFlowWithReload):
    """Per screen: which cameras it may show on request, and the usual popup length.

    Saving reloads the screen; that ends its connection, and it reconnects with the new settings.
    """

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        options = self.config_entry.options
        schema = vol.Schema(
            {
                vol.Optional(
                    CONF_CAMERAS,
                    description={"suggested_value": options.get(CONF_CAMERAS, [])},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="camera", multiple=True)
                ),
                vol.Required(
                    CONF_SECONDS, default=options.get(CONF_SECONDS, DEFAULT_SECONDS)
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=5, max=600, step=5, unit_of_measurement="s",
                        mode=selector.NumberSelectorMode.BOX,
                    )
                ),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
