"""Tests for deferred schedule writes."""
import asyncio
from datetime import time as clock_time
import importlib
import importlib.util
import time
import unittest
from unittest.mock import patch

from test_gateway import PACKAGE, edge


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

    async def test_write_refresh_reads_only_written_registers_and_notifies(self):
        notifications = []
        self.store.add_update_listener(lambda: notifications.append(self.store.registers[50:52]))
        with patch.object(self.unit, "read_holding_registers", wraps=self.unit.read_holding_registers) as read:
            await self.store.write_register_range(50, [7, 30], True)
        read.assert_awaited_once_with(50, 2)
        self.assertEqual(self.store.registers[50:52], [7, 30])
        self.assertEqual(notifications, [[7, 30]])

    async def test_control_write_refreshes_related_status(self):
        self.unit.registers[1] = 1
        self.unit.registers[6] = 215
        self.unit.registers[8] = 2
        with patch.object(self.unit, "read_holding_registers", wraps=self.unit.read_holding_registers) as read:
            await self.store.write_register(32, 2, True)
        self.assertEqual([(call.args[0], call.args[1]) for call in read.await_args_list],
                         [(32, 1), (1, 1), (6, 1), (8, 3)])
        self.assertEqual([self.store.registers[index] for index in (1, 6, 8, 32)], [1, 215, 2, 2])

    async def test_temperature_writes_refresh_linked_status(self):
        self.unit.registers[1] = 1
        self.unit.registers[6] = 175
        for address in (33, 34, 36, 52, 64, 76, 208):
            with self.subTest(address=address):
                self.store.registers[1] = 0
                self.store.registers[6] = 190
                with patch.object(self.unit, "read_holding_registers", wraps=self.unit.read_holding_registers) as read:
                    await self.store.write_register(address, 175, True)
                self.assertEqual([(call.args[0], call.args[1]) for call in read.await_args_list],
                                 [(address, 1), (1, 1), (6, 1)])
                self.assertEqual((self.store.registers[1], self.store.registers[6]), (1, 175))

    async def test_native_register_is_read_before_delayed_setpoint(self):
        self.store.registers[6] = self.unit.registers[6] = 190
        read_registers = self.unit.read_holding_registers

        async def read_then_update_setpoint(address, count):
            result = await read_registers(address, count)
            if address == 32:
                self.unit.registers[6] = 175
            return result

        with patch.object(self.unit, "read_holding_registers", side_effect=read_then_update_setpoint):
            await self.store.write_register(32, 1, True)
        self.assertEqual(self.store.registers[6], 175)

    async def test_auxiliary_reads_wait_100ms_after_all_written_reads(self):
        events = []
        read_registers = self.unit.read_holding_registers

        async def record_reads(address, count):
            start = time.monotonic()
            result = await read_registers(address, count)
            events.append((address, start, time.monotonic()))
            return result

        with patch.object(self.unit, "read_holding_registers", side_effect=record_reads):
            await self.store.write_register_range(50, list(range(21)), True)
        self.assertEqual([event[0] for event in events], [50, 60, 70, 1, 6])
        self.assertGreaterEqual(events[3][1] - events[2][2], 0.1)

    async def test_no_delay_when_there_are_no_auxiliary_reads(self):
        with patch.object(edge.asyncio, "sleep") as sleep:
            await self.store.write_register(53, 7, True)
        sleep.assert_not_awaited()

    async def test_written_register_is_not_reread_as_related_status(self):
        with patch.object(self.unit, "read_holding_registers", wraps=self.unit.read_holding_registers) as read:
            await self.store.async_refresh_registers({6, 32})
        self.assertEqual([(call.args[0], call.args[1]) for call in read.await_args_list],
                         [(6, 1), (32, 1), (1, 1), (8, 3)])

    async def test_other_schedule_registers_and_timer_do_not_refresh_thermostat_status(self):
        for device_type, address in (
            (edge.DEVICE_TYPE_THERMOSTAT, 53),
            (edge.DEVICE_TYPE_THERMOSTAT, 66),
            (edge.DEVICE_TYPE_TIMER, 52),
        ):
            with self.subTest(device_type=device_type, address=address):
                self.store.device_type = device_type
                with patch.object(self.unit, "read_holding_registers", wraps=self.unit.read_holding_registers) as read:
                    await self.store.write_register(address, 1, True)
                read.assert_awaited_once_with(address, 1)

    async def test_targeted_refresh_survives_older_in_progress_poll(self):
        read_finished = asyncio.Event()
        continue_poll = asyncio.Event()
        original_read = self.store._read_registers

        async def pause_poll_after_old_value(start, count):
            values = await original_read(start, count)
            if start == 50 and count == 10:
                read_finished.set()
                await continue_poll.wait()
            return values

        with patch.object(self.store, "_read_registers", side_effect=pause_poll_after_old_value):
            poll = asyncio.create_task(self.store.async_update())
            try:
                await read_finished.wait()
                await self.store.write_register(50, 7, True)
                self.assertEqual(self.store.registers[50], 7)
            finally:
                continue_poll.set()
                await poll
        self.assertEqual(self.store.registers[50], 7)

    async def test_failed_or_short_targeted_read_does_not_update_cache(self):
        with patch.object(self.unit, "read_holding_registers", return_value=[]):
            with self.assertRaises(edge.ModbusProtocolError):
                await self.store.write_register(50, 7, True)
        self.assertEqual(self.store.registers[50], 0)
        self.assertEqual(self.store.errors, 1)
        self.assertFalse(self.store.accessible)

    async def test_targeted_read_preserves_pending_schedule(self):
        async with self.store._update_lock:
            self.store.stage_schedule({50: 7})
        await self.store.write_register(50, 8, True)
        self.assertEqual(self.store.registers[50], 7)
        self.assertEqual(self.store.pending_schedule, {50: 7})

    async def test_long_range_refresh_respects_read_chunk_limit(self):
        with patch.object(self.unit, "read_holding_registers", wraps=self.unit.read_holding_registers) as read:
            await self.store.write_register_range(50, list(range(21)), True)
        self.assertEqual([(call.args[0], call.args[1]) for call in read.await_args_list],
                         [(50, 10), (60, 10), (70, 1), (1, 1), (6, 1)])
        self.assertEqual(self.store.registers[50:71], list(range(21)))

    @unittest.skipIf(importlib.util.find_spec("homeassistant") is None, "Home Assistant is not installed")
    async def test_setpoint_refresh_updates_climate_from_linked_register(self):
        climate = importlib.import_module(f"{PACKAGE}.climate")
        thermostat = climate.HeatmiserEdgeThermostat("gateway", 502, 1, "One", self.store)
        self.store.registers[6] = self.unit.registers[6] = 190
        reported = []
        self.store.add_update_listener(lambda: reported.append(thermostat.native_target_temperature))
        write_register = self.unit.write_register

        async def write_and_update_linked_setpoint(address, value):
            await write_register(address, value)
            if address == 34:
                self.unit.registers[6] = value

        with (
            patch.object(self.unit, "write_register", side_effect=write_and_update_linked_setpoint),
            patch.object(self.unit, "read_holding_registers", wraps=self.unit.read_holding_registers) as read,
        ):
            await thermostat.async_set_temperature(temperature=17.5)

        self.assertEqual(self.unit.registers[33:35], [175, 175])
        self.assertIn((6, 1), [(call.args[0], call.args[1]) for call in read.await_args_list])
        self.assertEqual(thermostat.native_target_temperature, 17.5)
        self.assertEqual(reported, [17.5])

    @unittest.skipIf(importlib.util.find_spec("homeassistant") is None, "Home Assistant is not installed")
    async def test_entity_writes_use_targeted_reads(self):
        climate = importlib.import_module(f"{PACKAGE}.climate")
        number = importlib.import_module(f"{PACKAGE}.number")
        select = importlib.import_module(f"{PACKAGE}.select")
        switch = importlib.import_module(f"{PACKAGE}.switch")
        time_platform = importlib.import_module(f"{PACKAGE}.time")
        button = importlib.import_module(f"{PACKAGE}.button")
        args = ("gateway", 502, 1, "One", self.store)
        thermostat = climate.HeatmiserEdgeThermostat(*args)
        temperature = number.HeatmiserEdgeWritableRegisterTemp(*args, 52, "Temperature")
        selection = select.HeatmiserEdgeSelectableRegister(*args, 28, "Mode", ["A", "B"])
        start_time = time_platform.HeatmiserEdgeWritableRegisterTime(*args, 50, "Time")
        clear = button.HeatmiserEdgeClearTimePeriodButton(*args, 50, "Clear")
        timer = switch.HeatmiserEdgeTimer(*args)

        with (
            patch.object(self.store, "async_update", side_effect=AssertionError("unexpected full poll")),
            patch.object(self.unit, "read_holding_registers", wraps=self.unit.read_holding_registers) as read,
        ):
            await thermostat.async_set_temperature(temperature=20)
            self.assertEqual([(call.args[0], call.args[1]) for call in read.await_args_list],
                             [(32, 3), (1, 1), (6, 1), (8, 3)])
            read.reset_mock()
            self.unit.registers[6] = 185
            self.unit.registers[8] = 1
            await thermostat.async_set_preset_mode("Schedule")
            self.assertIn((6, 1), [(call.args[0], call.args[1]) for call in read.await_args_list])
            self.assertEqual(thermostat.native_target_temperature, 18.5)
            self.assertEqual(thermostat.preset_mode, "Schedule")
            self.assertEqual(self.store.registers[32], 1)
            await temperature.async_set_native_value(21)
            self.assertEqual(self.store.registers[52], 210)
            await selection.async_select_option("B")
            self.assertEqual(self.store.registers[28], 1)
            await start_time.async_set_value(clock_time(7, 30))
            self.assertEqual(self.store.registers[50:52], [7, 30])
            await clear.async_press()
            self.assertEqual(self.store.registers[50], 24)
            self.store.device_type = edge.DEVICE_TYPE_TIMER
            read.reset_mock()
            await timer.async_turn_on()
            self.assertEqual([(call.args[0], call.args[1]) for call in read.await_args_list],
                             [(32, 2), (1, 1), (3, 2), (8, 1)])
            self.assertEqual(self.store.registers[32:34], [3, 1])


if __name__ == "__main__":
    unittest.main()
