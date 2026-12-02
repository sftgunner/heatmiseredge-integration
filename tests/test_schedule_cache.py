"""Tests for deferred schedule writes."""
import asyncio
import time
import unittest

from test_gateway import edge


class Unit:
    def __init__(self):
        self.registers = [0] * 218
        self.registers[2] = 200
        self.writes = []
        self.fail = False

    async def read_holding_registers(self, address, count):
        return self.registers[address:address + count]

    async def write_registers(self, address, values):
        if self.fail:
            raise edge.ModbusError("offline")
        self.writes.append((address, values.copy()))
        self.registers[address:address + len(values)] = values

    async def write_register(self, address, value):
        self.registers[address] = value


class ScheduleCacheTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.unit = Unit()
        gateway = edge.Gateway("gateway", 502, "entry")
        self.store = edge.heatmiser_edge_register_store(gateway, self.unit, 1, "One", "gateway")
        self.store.time_of_next_update = time.localtime(time.time() + 3600)
        await self.store.async_update()

    async def test_staged_values_write_only_on_poll(self):
        async with self.store._update_lock:
            self.store.stage_schedule({50: 7, 51: 30, 60: 21})
        self.assertEqual(self.unit.writes, [])
        self.assertEqual(self.store.registers[50:52], [7, 30])
        await self.store.async_update()
        self.assertEqual(self.unit.writes, [(50, [7, 30]), (60, [21])])
        self.assertFalse(self.store.pending_schedule)
        self.assertEqual(self.store.registers[50:52], [7, 30])

    async def test_failed_write_is_retained_and_retried_before_read(self):
        async with self.store._update_lock:
            self.store.stage_schedule({50: 7})
        self.unit.fail = True
        with self.assertRaises(edge.ModbusError):
            await self.store.async_update()
        self.assertEqual(self.store.pending_schedule, {50: 7})
        self.assertEqual(self.store.registers[50], 7)
        self.unit.fail = False
        await self.store.async_update()
        self.assertEqual(self.unit.registers[50], 7)
        self.assertFalse(self.store.pending_schedule)

    async def test_mode_change_does_not_change_schedule(self):
        original = self.store.registers[50:].copy()
        await self.store.async_set_schedule_mode(1)
        self.assertEqual(self.unit.registers[28], 1)
        self.assertEqual(self.store.registers[28], 1)
        self.assertEqual(self.store.registers[50:], original)


if __name__ == "__main__":
    unittest.main()
