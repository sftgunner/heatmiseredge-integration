"""Tests for gateway configuration selection."""
import importlib
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch

try:
    import probatio as vol
except ImportError:
    import voluptuous as vol


class FlowBase:
    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__()

    def _async_current_entries(self):
        return self.entries

    async def async_set_unique_id(self, unique_id):
        self.unique_id = unique_id

    def _abort_if_unique_id_configured(self):
        pass

    def async_show_form(self, **kwargs):
        return {"type": "form", **kwargs}

    def async_abort(self, **kwargs):
        return {"type": "abort", **kwargs}

    def async_create_entry(self, **kwargs):
        return {"type": "create_entry", **kwargs}

    def async_update_reload_and_abort(self, entry, **kwargs):
        return {"type": "updated", "entry": entry, **kwargs}

    def _get_reconfigure_entry(self):
        return self.entry


package_name = "heatmiser_flow_test"
package = types.ModuleType(package_name)
package.__path__ = [str(Path(__file__).resolve().parents[1] / "custom_components" / "heatmiser_edge")]
homeassistant = types.ModuleType("homeassistant")
config_entries = types.ModuleType("homeassistant.config_entries")
config_entries.ConfigFlow = FlowBase
homeassistant.config_entries = config_entries
helpers = types.ModuleType("homeassistant.helpers")
validation = types.ModuleType("homeassistant.helpers.config_validation")
validation.string = str
validation.port = vol.All(vol.Coerce(int), vol.Range(min=0, max=65535))
helpers.config_validation = validation
with patch.dict(sys.modules, {
    package_name: package,
    "homeassistant": homeassistant,
    "homeassistant.config_entries": config_entries,
    "homeassistant.helpers": helpers,
    "homeassistant.helpers.config_validation": validation,
}):
    flow_module = importlib.import_module(f"{package_name}.config_flow")


class FlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.flow = flow_module.ConfigFlow()
        self.flow.entries = []

    async def test_select_devices_including_31_and_validate_names(self):
        result = await self.flow.async_step_user({"host": " gateway ", "port": 502})
        self.assertEqual(result["step_id"], "devices")
        self.assertEqual(len(result["data_schema"].schema), 62)
        result = await self.flow.async_step_devices({"device_1": True, "name_1": "", "device_31": True, "name_31": "Room"})
        self.assertEqual(result["errors"], {"name_1": "name_required"})
        result = await self.flow.async_step_devices({"device_1": True, "name_1": "Kitchen", "device_31": True, "name_31": "Room"})
        self.assertEqual(result["data"]["devices"], {
            "1": {"name": "Kitchen", "identity_host": "gateway"},
            "31": {"name": "Room", "identity_host": "gateway"},
        })

    async def test_duplicate_gateway_is_rejected(self):
        self.flow.entries = [types.SimpleNamespace(entry_id="old", data={"host": "Gateway", "port": 502})]
        result = await self.flow.async_step_user({"host": "gateway", "port": 502})
        self.assertEqual(result["reason"], "already_configured")

    async def test_reconfigure_preserves_identity_and_changes_device_selection(self):
        self.flow.entry = types.SimpleNamespace(
            entry_id="current",
            data={"host": "old", "port": 502, "devices": {"1": {"name": "Room", "identity_host": "old"}}},
        )
        self.flow.entries = [self.flow.entry]
        await self.flow.async_step_reconfigure({"host": "new", "port": 503})
        result = await self.flow.async_step_devices({"device_1": True, "name_1": "Renamed", "device_2": True, "name_2": "Other"})
        self.assertEqual(result["type"], "updated")
        self.assertEqual(result["unique_id"], "new:503")
        self.assertEqual(result["data"]["devices"]["1"]["identity_host"], "old")
        self.assertEqual(result["data"]["devices"]["2"]["identity_host"], "new:503")


if __name__ == "__main__":
    unittest.main()
