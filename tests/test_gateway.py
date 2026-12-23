"""Focused tests for gateway serialization and device recovery."""
import asyncio
import importlib
import importlib.util
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import Mock, patch
import time


PACKAGE = "heatmiser_edge_test"
package = types.ModuleType(PACKAGE)
package.__path__ = [str(Path(__file__).resolve().parents[1] / "custom_components" / "heatmiser_edge")]
sys.modules[PACKAGE] = package
edge = importlib.import_module(f"{PACKAGE}.heatmiser_edge")


class FakeBus:
    def __init__(self):
        self.active = 0
        self.maximum_active = 0
        self.requests = []
        self.fail_ids = set()
        self.timeout_ids = set()
        self.short = False

    def unit(self, device_id):
        return FakeUnit(self, device_id)


class FakeUnit:
    def __init__(self, bus, device_id):
        self.bus = bus
        self.device_id = device_id

    async def read_holding_registers(self, address, count):
        self.bus.active += 1
        self.bus.maximum_active = max(self.bus.maximum_active, self.bus.active)
        try:
            await asyncio.sleep(0)
            self.bus.requests.append((address, count, self.device_id))
            if self.device_id in self.bus.fail_ids:
                raise edge.ModbusExceptionError(2)
            if self.device_id in self.bus.timeout_ids:
                raise edge.ModbusTimeoutError("timeout")
            values = [0] * count
            if address == 0:
                values[2] = 200
            return values[:-1] if self.bus.short else values
        finally:
            self.bus.active -= 1

    async def write_register(self, address, value):
        self.bus.requests.append((address, value, self.device_id))

    async def write_registers(self, address, values):
        self.bus.requests.append((address, values, self.device_id))


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bus = FakeBus()
        self.gateway = edge.Gateway("gateway", 502, "entry")
        self.one = edge.heatmiser_edge_register_store(self.gateway, self.bus.unit(1), 1, "One", "gateway")
        self.two = edge.heatmiser_edge_register_store(self.gateway, self.bus.unit(31), 31, "Two", "gateway")
        self.gateway.stores = {1: self.one, 31: self.two}

    async def test_concurrent_devices_share_serialized_connection(self):
        await asyncio.gather(self.one.async_update(), self.two.async_update())
        self.assertEqual(self.bus.maximum_active, 1)
        self.assertEqual(self.one.device_type, edge.DEVICE_TYPE_THERMOSTAT)
        self.assertEqual(self.two.device_type, edge.DEVICE_TYPE_THERMOSTAT)
        self.assertTrue(self.one.accessible)
        self.assertIsNotNone(self.one.last_sent)
        self.assertIsNotNone(self.one.last_received)
        self.assertEqual(self.gateway.sent, self.gateway.received)
        self.assertEqual(self.gateway.errors, 0)
        self.assertEqual(len(self.one.registers), 218)

    async def test_serial_interval_applies_between_devices_even_after_error(self):
        self.gateway.request_interval = 0.051
        times = []

        async def fail():
            times.append(time.monotonic())
            raise OSError("failure")

        async def succeed():
            times.append(time.monotonic())

        with self.assertRaises(OSError):
            await self.gateway.request(self.one, fail)
        await self.gateway.request(self.two, succeed)
        self.assertGreaterEqual(times[1] - times[0], 0.051)

    async def test_error_response_then_recovery(self):
        self.bus.fail_ids.add(31)
        with self.assertRaises(edge.ModbusExceptionError):
            await self.two.async_update()
        self.assertFalse(self.two.accessible)
        self.assertIsNotNone(self.two.last_received)
        self.assertEqual((self.gateway.sent, self.gateway.received, self.gateway.errors), (1, 1, 1))
        self.assertEqual((self.one.errors, self.two.errors), (0, 1))
        self.bus.fail_ids.clear()
        await self.two.async_update()
        self.assertTrue(self.two.accessible)
        self.assertEqual(self.two.errors, 1)

    async def test_timeout_does_not_count_as_response(self):
        self.bus.timeout_ids.add(31)
        with self.assertRaises(edge.ModbusError):
            await self.two.async_update()
        self.assertEqual((self.gateway.sent, self.gateway.received, self.gateway.errors), (5, 0, 5))
        self.assertEqual((self.one.errors, self.two.errors), (0, 5))
        self.assertFalse(self.two.accessible)
        self.assertIsNotNone(self.two.last_sent)
        self.assertIsNone(self.two.last_received)

    async def test_timeout_retry_recovers_and_preserves_accessibility(self):
        self.two.set_accessible(True)
        statuses = []
        self.two.add_status_listener(lambda: statuses.append(self.two.accessible))
        with patch.object(
            self.two.unit, "read_holding_registers",
            side_effect=[edge.ModbusTimeoutError("timeout"), TimeoutError(), [1]],
        ) as read:
            await self.two.async_ping()
        self.assertEqual(read.call_count, 3)
        self.assertTrue(all(status is True for status in statuses))
        self.assertEqual((self.gateway.sent, self.gateway.received, self.gateway.errors), (3, 1, 2))
        self.assertEqual(self.two.errors, 2)

    async def test_write_timeout_retry_and_configured_attempt_limit(self):
        self.gateway.max_attempts = 2
        with patch.object(
            self.two.unit, "write_register",
            side_effect=[edge.ModbusTimeoutError("timeout"), None],
        ) as write:
            await self.two.write_register(31, 1, False)
        self.assertEqual(write.call_count, 2)
        self.assertTrue(self.two.accessible)
        self.assertEqual((self.gateway.sent, self.gateway.received, self.two.errors), (2, 1, 1))

        with patch.object(
            self.two.unit, "write_registers",
            side_effect=edge.ModbusTimeoutError("timeout"),
        ) as write_range:
            with self.assertRaises(edge.ModbusTimeoutError):
                await self.two.write_register_range(50, [1, 2], False)
        self.assertEqual(write_range.call_count, 2)
        self.assertFalse(self.two.accessible)
        self.assertEqual((self.gateway.sent, self.gateway.received, self.two.errors), (4, 1, 3))

    async def test_request_interval_applies_between_timeout_attempts(self):
        self.gateway.request_interval = 0.01
        times = []

        async def retry_then_succeed():
            times.append(time.monotonic())
            if len(times) == 1:
                raise edge.ModbusTimeoutError("timeout")

        await self.gateway.request(self.one, retry_then_succeed)
        self.assertGreaterEqual(times[1] - times[0], 0.01)

    async def test_ping_failure_then_recovery_without_identification_or_cache_changes(self):
        self.bus.fail_ids.add(31)
        with self.assertRaises(edge.ModbusExceptionError):
            await self.two.async_ping()
        self.assertFalse(self.two.accessible)
        self.assertEqual((self.gateway.sent, self.gateway.received, self.two.errors), (1, 1, 1))

        self.bus.fail_ids.clear()
        await self.two.async_ping()
        self.assertEqual(self.bus.requests, [(1, 1, 31), (1, 1, 31)])
        self.assertTrue(self.two.accessible)
        self.assertIsNone(self.two.device_type)
        self.assertTrue(all(value is None for value in self.two.registers))
        self.assertEqual((self.gateway.sent, self.gateway.received, self.two.errors), (2, 2, 1))

    async def test_ping_short_response_is_counted_as_error(self):
        self.bus.short = True
        with self.assertRaises(edge.ModbusProtocolError):
            await self.one.async_ping()
        self.assertFalse(self.one.accessible)
        self.assertEqual((self.gateway.sent, self.gateway.received, self.gateway.errors, self.one.errors), (1, 0, 1, 1))

    async def test_short_response_is_not_cached(self):
        observed = []
        self.one.add_status_listener(lambda: observed.append(self.one.errors))
        self.bus.short = True
        with self.assertRaises(edge.ModbusProtocolError):
            await self.one.async_update()
        self.assertFalse(self.one.accessible)
        self.assertIsNone(self.one.registers[0])
        self.assertEqual(self.gateway.errors, 1)
        self.assertEqual((self.one.errors, self.two.errors), (1, 0))
        self.assertEqual(observed[-1], 1)

    async def test_write_failures_increment_device_error_count_and_notify(self):
        observed = []
        self.two.add_status_listener(lambda: observed.append(self.two.errors))

        async def fail():
            raise OSError("write failed")

        with self.assertRaises(OSError):
            await self.gateway.request(self.two, fail)
        self.assertEqual((self.gateway.errors, self.one.errors, self.two.errors), (1, 0, 1))
        self.assertEqual(observed[-1], 1)

    async def test_reset_errors_clears_gateway_and_device_counters(self):
        gateway_observed = []
        device_observed = []
        self.gateway.add_listener(lambda: gateway_observed.append(self.gateway.errors))
        self.two.add_status_listener(lambda: device_observed.append(self.two.errors))

        async def fail():
            raise OSError("write failed")

        with self.assertRaises(OSError):
            await self.gateway.request(self.two, fail)
        self.assertEqual((self.gateway.errors, self.one.errors, self.two.errors), (1, 0, 1))

        self.gateway.reset_errors()
        self.assertEqual((self.gateway.errors, self.one.errors, self.two.errors), (0, 0, 0))
        self.assertEqual(gateway_observed[-1], 0)
        self.assertEqual(device_observed[-1], 0)

    @unittest.skipIf(importlib.util.find_spec("homeassistant") is None, "Home Assistant is not installed")
    async def test_communication_counters_support_numeric_statistics(self):
        importlib.import_module("homeassistant")
        sensor = importlib.import_module(f"{PACKAGE}.sensor")
        counters = [
            sensor.HeatmiserEdgeGatewayStatistic(self.gateway, field, field)
            for field in ("sent", "received", "errors")
        ]
        counters.append(sensor.HeatmiserEdgeGatewayDeviceErrors(self.gateway, self.two))
        self.gateway.sent, self.gateway.received, self.gateway.errors, self.two.errors = 8, 6, 2, 1
        self.assertEqual([counter.native_value for counter in counters], [8, 6, 2, 1])
        for counter in counters:
            self.assertIsInstance(counter.native_value, int)
            self.assertEqual(counter.capability_attributes["state_class"], "total_increasing")
        self.gateway.reset_errors()
        self.assertEqual([counter.native_value for counter in counters], [8, 6, 0, 0])

    @unittest.skipIf(importlib.util.find_spec("homeassistant") is None, "Home Assistant is not installed")
    async def test_gateway_connection_type_diagnostic_is_registered(self):
        importlib.import_module("homeassistant")
        sensor = importlib.import_module(f"{PACKAGE}.sensor")
        for host, port, expected in (
            ("/dev/ttyUSB0", None, "Serial"),
            ("socket://gateway:502", None, "Serial"),
            ("gateway", 502, "TCP"),
        ):
            with self.subTest(host=host):
                gateway = edge.Gateway(host, port, "entry")
                hass = types.SimpleNamespace(data={sensor.DOMAIN: {"entry": gateway}})
                entry = types.SimpleNamespace(entry_id="entry")
                entities = []
                with (
                    patch.object(sensor.er, "async_get"),
                    patch.object(sensor.er, "async_entries_for_config_entry", return_value=[]),
                    patch.object(sensor, "setup_device_entities"),
                ):
                    await sensor.async_setup_entry(hass, entry, entities.extend)
                entity = next(entity for entity in entities if entity.unique_id == "entry_connection_type")
                self.assertEqual(entity.native_value, expected)
                self.assertEqual(entity.entity_category, "diagnostic")
                self.assertEqual(entity.device_info, sensor.DeviceInfo(identifiers={(sensor.DOMAIN, "entry")}))
                self.assertFalse(entity.should_poll)

    @unittest.skipIf(importlib.util.find_spec("homeassistant") is None, "Home Assistant is not installed")
    async def test_diagnostic_entities_are_hidden_but_enabled_by_default(self):
        importlib.import_module("homeassistant")
        sensor = importlib.import_module(f"{PACKAGE}.sensor")
        button = importlib.import_module(f"{PACKAGE}.button")
        ping = button.HeatmiserEdgePingButton(self.one)
        self.assertFalse(ping.entity_registry_visible_default)
        self.assertTrue(ping.entity_registry_enabled_default)
        reset = button.HeatmiserEdgeResetGatewayErrorsButton(self.gateway)
        self.assertTrue(reset.entity_registry_visible_default)

        for device_type in (edge.DEVICE_TYPE_THERMOSTAT, edge.DEVICE_TYPE_TIMER):
            with self.subTest(device_type=device_type):
                gateway = edge.Gateway("gateway", 502, "entry")
                store = edge.heatmiser_edge_register_store(gateway, self.bus.unit(1), 1, "Room", "gateway")
                store.device_type = device_type
                gateway.stores[1] = store
                hass = types.SimpleNamespace(data={sensor.DOMAIN: {"entry": gateway}})
                entry = types.SimpleNamespace(entry_id="entry", async_on_unload=lambda callback: None)
                entities = []
                with (
                    patch.object(sensor.er, "async_get"),
                    patch.object(sensor.er, "async_entries_for_config_entry", return_value=[]),
                ):
                    await sensor.async_setup_entry(hass, entry, entities.extend)
                registers = {
                    entity._register_id: entity for entity in entities
                    if isinstance(entity, sensor.HeatmiserEdgeReadableRegisterGeneric)
                }
                self.assertFalse(registers[0].entity_registry_visible_default)
                self.assertTrue(registers[0].entity_registry_enabled_default)
                current_schedule = int(edge.RegisterAddresses[device_type].CURRENT_SCHEDULE_RD)
                self.assertTrue(registers[current_schedule].entity_registry_visible_default)
                if device_type == edge.DEVICE_TYPE_THERMOSTAT:
                    self.assertFalse(registers[14].entity_registry_visible_default)
                    self.assertTrue(registers[14].entity_registry_enabled_default)
                    self.assertTrue(registers[15].entity_registry_visible_default)

    async def test_device_entities_created_once_after_recovery(self):
        callbacks = []
        entry = types.SimpleNamespace(async_on_unload=callbacks.append)
        created = []
        edge.setup_device_entities(entry, self.gateway, created.append)
        self.bus.fail_ids.add(1)
        with self.assertRaises(edge.ModbusExceptionError):
            await self.one.async_update()
        self.assertEqual(created, [])
        self.bus.fail_ids.clear()
        await self.one.async_update()
        await self.one.async_update()
        self.assertEqual(created, [self.one])
        for remove in callbacks:
            remove()

    @unittest.skipIf(importlib.util.find_spec("homeassistant") is None, "Home Assistant is not installed")
    async def test_thermostat_hvac_action_tracks_relay_and_power(self):
        importlib.import_module("homeassistant")
        climate = importlib.import_module(f"{PACKAGE}.climate")
        thermostat = climate.HeatmiserEdgeThermostat("gateway", 502, 1, "One", self.one)
        relay = int(edge.ThermostatRegisterAddresses.RELAY_STATUS_RD)
        power = int(edge.ThermostatRegisterAddresses.THERMOSTAT_ON_OFF_MODE)
        for relay_value, power_value, action in (
            (1, 1, climate.HVACAction.HEATING),
            (0, 1, climate.HVACAction.IDLE),
            (0, 0, climate.HVACAction.OFF),
            (1, 0, climate.HVACAction.HEATING),
            (None, 1, None),
        ):
            with self.subTest(relay=relay_value, power=power_value):
                self.one.registers[relay] = relay_value
                self.one.registers[power] = power_value
                self.assertEqual(thermostat.hvac_action, action)
        self.one.registers[relay] = 2
        with self.assertLogs(f"{PACKAGE}.climate", level="WARNING"):
            self.assertIsNone(thermostat.hvac_action)

    @unittest.skipIf(importlib.util.find_spec("homeassistant") is None, "Home Assistant is not installed")
    async def test_timer_updates_from_cache_without_scheduling_a_second_poll(self):
        importlib.import_module("homeassistant")
        switch = importlib.import_module(f"{PACKAGE}.switch")
        timer = switch.HeatmiserEdgeTimer("gateway", 502, 31, "Two", self.two)
        timer.async_write_ha_state = Mock()
        timer.async_schedule_update_ha_state = Mock()
        removers = []
        timer.async_on_remove = removers.append
        self.two.accessible = True
        self.two.time_of_next_update = time.localtime(time.time() + 3600)

        async def read_timer(address, count):
            self.bus.requests.append((address, count, 31))
            return [0] * count

        await timer.async_added_to_hass()
        with patch.object(self.two.unit, "read_holding_registers", side_effect=read_timer):
            await self.two.async_update()
        self.assertEqual(self.two.device_type, edge.DEVICE_TYPE_TIMER)
        self.assertEqual(len(self.bus.requests), 22)
        timer.async_write_ha_state.assert_called_once_with()
        timer.async_schedule_update_ha_state.assert_not_called()
        self.assertFalse(timer.is_on)

        removers[0]()
        timer.async_write_ha_state.reset_mock()
        self.two._notify_update_listeners()
        timer.async_write_ha_state.assert_not_called()

    async def test_range_writes_use_gateway_and_chunk_size(self):
        await self.two.write_register_range(50, list(range(21)), False)
        self.assertEqual([request[0] for request in self.bus.requests], [50, 60, 70])
        self.assertEqual([request[2] for request in self.bus.requests], [31, 31, 31])
        self.assertEqual(self.gateway.sent, 3)


if __name__ == "__main__":
    unittest.main()
