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
