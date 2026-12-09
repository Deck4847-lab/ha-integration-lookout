"""Made from configuration.yaml only."""

from homeassistant.config_entries import ConfigFlow


class TestCamFlow(ConfigFlow, domain="lookout_testcam"):
    async def async_step_import(self, data: dict):
        return self.async_create_entry(title="Test cameras", data={})
