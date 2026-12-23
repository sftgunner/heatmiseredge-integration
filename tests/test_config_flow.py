"""Tests for gateway configuration selection."""
import importlib
import json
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

    def async_show_menu(self, **kwargs):
        return {"type": "menu", **kwargs}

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
selector = types.ModuleType("homeassistant.helpers.selector")
selector.SerialPortSelector = lambda: str
with patch.dict(sys.modules, {
    package_name: package,
    "homeassistant": homeassistant,
    "homeassistant.config_entries": config_entries,
    "homeassistant.helpers": helpers,
    "homeassistant.helpers.config_validation": validation,
    "homeassistant.helpers.selector": selector,
}):
    flow_module = importlib.import_module(f"{package_name}.config_flow")


class FlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.flow = flow_module.ConfigFlow()
        self.flow.entries = []

    async def test_select_devices_including_32_and_validate_names(self):
        menu = await self.flow.async_step_user()
        self.assertEqual(menu["menu_options"], ["tcp", "serial"])
        result = await self.flow.async_step_tcp({"host": " gateway ", "port": 502})
        self.assertEqual(result["step_id"], "devices")
        self.assertEqual(len(result["data_schema"].schema), 64)
        result = await self.flow.async_step_devices({"device_1": True, "name_1": "", "device_32": True, "name_32": "Room"})
        self.assertEqual(result["errors"], {"name_1": "name_required"})
        result = await self.flow.async_step_devices({"device_1": True, "name_1": "Kitchen", "device_32": True, "name_32": "Room"})
        self.assertEqual(result["data"]["devices"], {
            "1": {"name": "Kitchen", "identity_host": "gateway"},
            "32": {"name": "Room", "identity_host": "gateway"},
        })
        self.assertEqual(
            {key: result["data"][key] for key in flow_module.TIMING_DEFAULTS},
            flow_module.TIMING_DEFAULTS,
        )

    async def test_timing_fields_validate_and_save_custom_values(self):
        for connection_type, connection in (
            ("tcp", {"host": "gateway", "port": 502}),
            ("serial", {"device": "/dev/ttyUSB0"}),
        ):
            flow = flow_module.ConfigFlow()
            flow.entries = []
            step = getattr(flow, f"async_step_{connection_type}")
            form = await step()
            schema = form["data_schema"]
            values = {
                **connection, "max_attempts": 3, "request_interval": 0.02,
                "response_timeout": 0.2, "message_spacing": 0.03,
            }
            await step(schema(values))
            result = await flow.async_step_devices({})
            for key, value in values.items():
                self.assertEqual(result["data"][key], value)
            for key, invalid in (
                ("max_attempts", 0), ("max_attempts", 1.5),
                ("request_interval", -1), ("response_timeout", 0),
                ("message_spacing", float("inf")), ("request_interval", float("nan")),
            ):
                with self.subTest(connection_type=connection_type, key=key, invalid=invalid):
                    with self.assertRaises(vol.Invalid):
                        schema({**values, key: invalid})

    async def test_duplicate_gateway_is_rejected(self):
        self.flow.entries = [types.SimpleNamespace(entry_id="old", data={"host": "Gateway", "port": 502})]
        result = await self.flow.async_step_tcp({"host": "gateway", "port": 502})
        self.assertEqual(result["reason"], "already_configured")

    async def test_reconfigure_preserves_identity_and_changes_device_selection(self):
        self.flow.entry = types.SimpleNamespace(
            entry_id="current",
            data={"host": "old", "port": 502, "devices": {"1": {"name": "Room", "identity_host": "old"}}},
        )
        self.flow.entries = [self.flow.entry]
        await self.flow.async_step_reconfigure()
        await self.flow.async_step_tcp({"host": "new", "port": 503})
        result = await self.flow.async_step_devices({"device_1": True, "name_1": "Renamed", "device_2": True, "name_2": "Other"})
        self.assertEqual(result["type"], "updated")
        self.assertEqual(result["unique_id"], "new:503")
        self.assertEqual(result["data"]["devices"]["1"]["identity_host"], "old")
        self.assertEqual(result["data"]["devices"]["2"]["identity_host"], "new:503")

    async def test_serial_flow_and_duplicate_device(self):
        result = await self.flow.async_step_serial({"device": "esphome://AUX/port"})
        self.assertEqual(result["step_id"], "devices")
        result = await self.flow.async_step_devices({"device_32": True, "name_32": "Room"})
        self.assertEqual(result["data"]["type"], "serial")
        self.assertEqual(result["data"]["devices"]["32"]["identity_host"], "serial:esphome://AUX/port")
        self.flow.entries = [types.SimpleNamespace(entry_id="old", data=result["data"])]
        result = await self.flow.async_step_serial({"device": "esphome://AUX/port"})
        self.assertEqual(result["reason"], "already_configured")
        result = await self.flow.async_step_serial({"device": "esphome://aux/port"})
        self.assertEqual(result["step_id"], "devices")

    async def test_switch_tcp_to_serial_preserves_device_identity(self):
        self.flow.entry = types.SimpleNamespace(
            entry_id="current",
            data={
                "host": "old", "port": 502,
                "devices": {"3": {"name": "Room", "identity_host": "old"}},
                "max_attempts": 2, "request_interval": 0.03,
                "response_timeout": 0.4, "message_spacing": 0.02,
            },
        )
        self.flow.entries = [self.flow.entry]
        menu = await self.flow.async_step_reconfigure()
        self.assertEqual(menu["menu_options"], ["tcp", "serial"])
        form = await self.flow.async_step_serial()
        values = form["data_schema"]({"device": "/dev/ttyUSB0"})
        self.assertEqual(values["max_attempts"], 2)
        self.assertEqual(values["response_timeout"], 0.4)
        await self.flow.async_step_serial(values)
        result = await self.flow.async_step_devices({"device_3": True, "name_3": "Room"})
        self.assertEqual(result["unique_id"], "serial:/dev/ttyUSB0")
        self.assertNotIn("host", result["data"])
        self.assertEqual(result["data"]["devices"]["3"]["identity_host"], "old")
        for key in flow_module.TIMING_DEFAULTS:
            self.assertEqual(result["data"][key], self.flow.entry.data[key])

    async def test_switch_serial_to_tcp_rejects_existing_gateway(self):
        self.flow.entry = types.SimpleNamespace(
            entry_id="current",
            data={"type": "serial", "device": "/dev/ttyUSB0", "devices": {}},
        )
        self.flow.entries = [
            self.flow.entry,
            types.SimpleNamespace(entry_id="other", data={"host": "gateway", "port": 502}),
        ]
        await self.flow.async_step_reconfigure()
        result = await self.flow.async_step_tcp({"host": "GATEWAY", "port": 502})
        self.assertEqual(result["reason"], "already_configured")

    async def test_empty_serial_device_is_rejected(self):
        result = await self.flow.async_step_serial({"device": "  "})
        self.assertEqual(result["errors"], {"device": "invalid_device"})

    async def test_menu_options_have_runtime_translations(self):
        directory = Path(__file__).resolve().parents[1] / "custom_components" / "heatmiser_edge"
        translations = json.loads((directory / "translations" / "en.json").read_text())
        self.assertEqual(translations, json.loads((directory / "strings.json").read_text()))
        self.flow.entry = types.SimpleNamespace(data={"devices": {}})
        for result in (await self.flow.async_step_user(), await self.flow.async_step_reconfigure()):
            labels = translations["config"]["step"][result["step_id"]]["menu_options"]
            self.assertTrue(all(labels.get(option) for option in result["menu_options"]))


if __name__ == "__main__":
    unittest.main()
