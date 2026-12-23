"""Exercise the schedule services without a running Home Assistant."""
import asyncio
import importlib.util
from pathlib import Path
import sys
import time
import types
import unittest
from unittest.mock import AsyncMock, patch

from test_gateway import edge
from test_schedule_cache import Unit


class ServiceValidationError(Exception):
    pass


def load_integration(registry):
    def module(name, **values):
        result = types.ModuleType(name)
        result.__dict__.update(values)
        return result

    platform = types.SimpleNamespace(**{name: name for name in (
        "CLIMATE", "SWITCH", "NUMBER", "TIME", "BUTTON", "SENSOR", "BINARY_SENSOR", "SELECT"
    )})
    modules = {
        "homeassistant": module("homeassistant"),
        "homeassistant.components": module("homeassistant.components"),
        "homeassistant.components.modbus": module("homeassistant.components.modbus", async_get_unit=None),
        "homeassistant.config_entries": module("homeassistant.config_entries", ConfigEntry=object),
        "homeassistant.core": module("homeassistant.core", HomeAssistant=object, ServiceCall=object,
                                     SupportsResponse=types.SimpleNamespace(ONLY=1), callback=lambda fn: fn),
        "homeassistant.const": module("homeassistant.const", Platform=platform, CONF_HOST="host", CONF_PORT="port"),
        "homeassistant.helpers": module("homeassistant.helpers"),
        "homeassistant.helpers.device_registry": module("homeassistant.helpers.device_registry", async_get=lambda hass: registry),
        "homeassistant.helpers.entity_registry": module("homeassistant.helpers.entity_registry"),
        "homeassistant.helpers.entity": module("homeassistant.helpers.entity", DeviceInfo=object),
        "homeassistant.helpers.event": module("homeassistant.helpers.event", async_track_time_interval=None),
        "homeassistant.exceptions": module("homeassistant.exceptions", ServiceValidationError=ServiceValidationError,
                                           ConfigEntryError=Exception),
    }
    package = "heatmiser_services_test"
    directory = Path(__file__).resolve().parents[1] / "custom_components" / "heatmiser_edge"
    spec = importlib.util.spec_from_file_location(package, directory / "__init__.py",
                                                   submodule_search_locations=[str(directory)])
    integration = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {**modules, package: integration}):
        spec.loader.exec_module(integration)
    return integration


class ScheduleServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        gateway = edge.Gateway("gateway", 502, "entry")
        self.stores = []
        self.devices = {}
        for index in (1, 2):
            unit = Unit()
            store = edge.heatmiser_edge_register_store(gateway, unit, index, f"Device {index}", "gateway")
            store.time_of_next_update = time.localtime(time.time() + 3600)
            await store.async_update()
            gateway.stores[index] = store
            self.stores.append(store)
            self.devices[str(index)] = types.SimpleNamespace(
                id=str(index), name=f"Device {index}", name_by_user=None,
                identifiers={("heatmiser_edge", store.device_identifier)}, config_entry_id="entry",
            )
        self.services = {}
        registry = types.SimpleNamespace(async_get=self.devices.get)
        self.integration = load_integration(registry)
        hass = types.SimpleNamespace(
            data={"heatmiser_edge": {"entry": gateway}},
            services=types.SimpleNamespace(async_register=lambda domain, name, handler, **kwargs: self.services.update({name: handler})),
        )
        await self.integration.async_setup(hass, {})

    async def call(self, service, **data):
        return await self.services[service](types.SimpleNamespace(data=data))

    async def test_serial_setup_uses_shared_rtu_connection_for_all_units(self):
        requests = []
        integration = self.integration
        integration.async_get_unit = lambda hass, entry, params, unit_id: (
            requests.append((params, unit_id)) or object()
        )
        integration.dr.async_entries_for_config_entry = lambda registry, entry_id: []
        integration.dr.async_get(None).async_get_or_create = lambda **kwargs: types.SimpleNamespace(id="gateway")
        integration.async_track_time_interval = lambda *args: lambda: None
        entry = types.SimpleNamespace(
            entry_id="serial-entry",
            data={
                "type": "serial", "device": "/dev/ttyUSB0",
                "devices": {
                    "3": {"name": "Room", "identity_host": "old"},
                    "32": {"name": "Timer", "identity_host": "serial:/dev/ttyUSB0"},
                },
            },
            async_on_unload=lambda callback: None,
        )
        hass = types.SimpleNamespace(
            data={},
            config_entries=types.SimpleNamespace(async_forward_entry_setups=AsyncMock()),
            async_create_task=asyncio.create_task,
        )
        self.assertTrue(await integration.async_setup_entry(hass, entry))
        gateway = hass.data["heatmiser_edge"][entry.entry_id]
        gateway.poll_task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await gateway.poll_task
        self.assertEqual([unit for _, unit in requests], [3, 32])
        self.assertIs(requests[0][0], requests[1][0])
        params = requests[0][0]
        self.assertEqual(
            (params.device, params.baudrate, params.bytesize, params.parity, params.stopbits, params.framer),
            ("/dev/ttyUSB0", 9600, 8, "N", 1, "rtu"),
        )
        self.assertEqual(gateway.request_interval, 0.051)
        self.assertEqual(gateway.stores[3].identity_host, "old")

    async def test_cached_response_and_conflict_is_atomic(self):
        result = await self.call("get_schedules", devices=["1", "2"])
        self.assertEqual(len(result["devices"][0]["registers"]), 168)
        updates = [
            {"device": "1", "expected_mode": 0, "changes": [{"register": 50, "value": 7, "expected": 0}]},
            {"device": "2", "expected_mode": 0, "changes": [{"register": 50, "value": 8, "expected": 1}]},
        ]
        with self.assertRaises(ServiceValidationError):
            await self.call("stage_schedules", updates=updates)
        self.assertEqual(self.stores[0].registers[50], 0)
        self.assertFalse(self.stores[0].pending_schedule)
        updates[1]["changes"][0]["expected"] = 0
        await self.call("stage_schedules", updates=updates)
        self.assertEqual([store.registers[50] for store in self.stores], [7, 8])
        self.assertEqual([store.unit.registers[50] for store in self.stores], [0, 0])

    async def test_rejects_devices_without_matching_entry_or_identifier(self):
        device = self.devices["1"]
        for entry_id in (None, "other"):
            with self.subTest(entry_id=entry_id):
                device.config_entry_id = entry_id
                with self.assertRaises(ServiceValidationError):
                    await self.call("get_schedules", devices=["1"])
        device.config_entry_id = "entry"
        device.identifiers = {("other", self.stores[0].device_identifier)}
        with self.assertRaises(ServiceValidationError):
            await self.call("get_schedules", devices=["1"])

    async def test_rejects_mixed_types_and_changed_mode(self):
        self.stores[1].device_type = edge.DEVICE_TYPE_TIMER
        with self.assertRaises(ServiceValidationError):
            await self.call("get_schedules", devices=["1", "2"])
        self.stores[1].device_type = edge.DEVICE_TYPE_THERMOSTAT
        with self.assertRaises(ServiceValidationError):
            await self.call("stage_schedules", updates=[
                {"device": "1", "expected_mode": 1, "changes": [{"register": 50, "value": 7, "expected": 0}]}
            ])

    async def test_unread_devices_are_reported_but_cannot_be_written(self):
        self.stores[1].device_type = None
        self.stores[1].accessible = False
        result = await self.call("get_schedules", devices=["1", "2"])
        self.assertEqual(len(result["devices"][0]["registers"]), 168)
        self.assertEqual(result["devices"][1], {
            "device": "2", "name": "Device 2", "type": None,
            "registers": None, "accessible": False,
        })
        self.stores[0].device_type = None
        self.assertTrue(all(device["registers"] is None for device in
                            (await self.call("get_schedules", devices=["1", "2"]))["devices"]))
        with self.assertRaises(ServiceValidationError):
            await self.call("align_schedule_modes", devices=["1"], mode=0)
        with self.assertRaises(ServiceValidationError):
            await self.call("stage_schedules", updates=[
                {"device": "1", "expected_mode": 0, "changes": []}
            ])

    async def test_mode_alignment_restricts_to_existing_modes(self):
        self.stores[1].registers[28] = 1
        with self.assertRaises(ServiceValidationError):
            await self.call("align_schedule_modes", devices=["1", "2"], mode=2)
        await self.call("align_schedule_modes", devices=["1", "2"], mode=1)
        self.assertEqual(self.stores[0].unit.registers[28], 1)
        self.assertFalse(self.stores[0].pending_schedule)

    async def test_register_service_refresh_is_optional_and_targeted(self):
        store = self.stores[0]
        with patch.object(store.unit, "read_holding_registers", wraps=store.unit.read_holding_registers) as read:
            await self.call("write_register", device="1", register=50, value=7)
            read.assert_not_awaited()
            self.assertEqual(store.registers[50], 0)
            await self.call("write_register", device="1", register=50, value=8,
                            refresh_values_after_writing=True)
            read.assert_awaited_once_with(50, 1)
            self.assertEqual(store.registers[50], 8)

    async def test_range_service_refresh_reads_only_written_range(self):
        store = self.stores[0]
        with patch.object(store.unit, "read_holding_registers", wraps=store.unit.read_holding_registers) as read:
            await self.call("write_register_range", device="1", register=50, values="7,30",
                            refresh_values_after_writing=True)
            read.assert_awaited_once_with(50, 2)
        self.assertEqual(store.registers[50:52], [7, 30])

    async def test_boost_services_read_back_all_written_registers(self):
        store = self.stores[0]
        for device_type, service, parameters in (
            (edge.DEVICE_TYPE_THERMOSTAT, "boost_thermostat_heating", {"temperature": 21}),
            (edge.DEVICE_TYPE_THERMOSTAT, "boost_heatmiser_generic", {"temperature": 21}),
            (edge.DEVICE_TYPE_TIMER, "boost_timer_output", {"state": True}),
            (edge.DEVICE_TYPE_TIMER, "boost_heatmiser_generic", {}),
        ):
            with self.subTest(service=service, device_type=device_type):
                store.device_type = device_type
                with patch.object(store.unit, "read_holding_registers", wraps=store.unit.read_holding_registers) as read:
                    await self.call(service, device="1", duration_hours=2, **parameters)
                addresses = {
                    address
                    for call in read.await_args_list
                    for address in range(call.args[0], call.args[0] + call.args[1])
                }
                self.assertTrue({32, 33, 37}.issubset(addresses))
                self.assertLess(len(addresses), 218)
                self.assertEqual(store.registers[37], 2 << 8)
