"""Shared gateway connection and per-device register stores."""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from typing import Callable

from pymodbus.client import AsyncModbusTcpClient
from pymodbus.exceptions import ModbusException

from .const import (
    DEVICE_TYPE_THERMOSTAT,
    DEVICE_TYPE_TIMER,
    DOMAIN,
    RegisterAddresses,
    ThermostatRegisterAddresses,
)

class Gateway:
    """Own the only Modbus TCP client and serialize all gateway traffic."""

    def __init__(self, host: str, port: int, identity: str) -> None:
        self.host = host
        self.port = port
        self.identity = identity
        self.client = AsyncModbusTcpClient(host, port=port, timeout=3, retries=0)
        self.lock = asyncio.Lock()
        self.sent = 0
        self.received = 0
        self.errors = 0
        self.listeners: list[Callable[[], None]] = []
        self.stores: dict[int, heatmiser_edge_register_store] = {}

    def add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        self.listeners.append(listener)
        return lambda: self.listeners.remove(listener)

    def notify(self) -> None:
        for listener in list(self.listeners):
            listener()

    async def request(self, store: heatmiser_edge_register_store, method: str, *args, **kwargs):
        async with self.lock:
            try:
                if not self.client.connected and not await self.client.connect():
                    raise ConnectionError(f"Unable to connect to gateway {self.host}:{self.port}")
                self.sent += 1
                store.last_sent = datetime.now(timezone.utc)
                self.notify()
                store.notify_status()
                result = await getattr(self.client, method)(*args, device_id=store._slave_id, **kwargs)
                if result is None:
                    raise ConnectionError("No Modbus response")
                self.received += 1
                store.last_received = datetime.now(timezone.utc)
                if result.isError():
                    raise ModbusException(f"Modbus error from device {store._slave_id}: {result}")
                store.set_accessible(True)
                return result
            except (OSError, asyncio.TimeoutError, ModbusException, ConnectionError):
                self.errors += 1
                store.set_accessible(False)
                self.client.close()
                raise
            finally:
                self.notify()
                store.notify_status()

    def close(self) -> None:
        self.client.close()


class heatmiser_edge_register_store:
    """Cache registers and communication status for a single Modbus device."""

    def __init__(self, gateway: Gateway, modbus_id: int, name: str, identity_host: str) -> None:
        self.gateway = gateway
        self.registers = [None] * 218
        self.device_type = None
        self.time_of_next_update = None
        self._slave_id = modbus_id
        self._host = gateway.host
        self._port = gateway.port
        self.name = name
        self.identity_host = identity_host
        self.identity_modbus_id = modbus_id
        self.accessible: bool | None = None
        self.last_sent: datetime | None = None
        self.last_received: datetime | None = None
        self._update_listeners: list[Callable[[], None]] = []
        self._status_listeners: list[Callable[[], None]] = []
        self._update_lock = asyncio.Lock()

    @property
    def device_identifier(self) -> str:
        return f"{DOMAIN}_device_{self.gateway.identity}_{self._slave_id}"

    async def write_register(self, register: int, value: int, refresh_values_after_writing: bool) -> None:
        await self.gateway.request(self, "write_register", int(register), value=int(value))
        if refresh_values_after_writing:
            await self.async_update()

    async def write_register_range(self, start_register: int, values: list[int], refresh_values_after_writing: bool) -> None:
        for offset in range(0, len(values), 10):
            await self.gateway.request(self, "write_registers", int(start_register) + offset, values[offset:offset + 10])
        if refresh_values_after_writing:
            await self.async_update()

    async def async_update(self) -> None:
        async with self._update_lock:
            values = []
            for start in range(0, 218, 10):
                count = min(10, 218 - start)
                result = await self.gateway.request(self, "read_holding_registers", start, count=count)
                if getattr(result, "registers", None) is None or len(result.registers) != count:
                    self.set_accessible(False)
                    self.gateway.errors += 1
                    self.gateway.notify()
                    self.notify_status()
                    raise ModbusException(f"Short register response from device {self._slave_id}")
                values.extend(result.registers)
            self.registers = values
            self.device_type = (
                DEVICE_TYPE_THERMOSTAT
                if values[int(ThermostatRegisterAddresses.ROOM_TEMPERATURE_RD)] > 1
                else DEVICE_TYPE_TIMER
            )
            self._notify_update_listeners()
            await self.async_update_device_time()

    async def async_update_device_time(self) -> None:
        current_time = time.localtime()
        if self.time_of_next_update is not None and current_time <= self.time_of_next_update:
            return
        if self.device_type is None:
            raise ModbusException(f"Device {self._slave_id} has not been identified")
        addresses = RegisterAddresses[self.device_type]
        if current_time.tm_isdst != self.registers[int(addresses.DAYLIGHT_SAVING_STATUS_RD)]:
            await self.write_register(addresses.DAYLIGHT_SAVING_STATUS, current_time.tm_isdst, False)
        for register, value in (
            (addresses.SYNCHRONOUS_RTC_YEAR, current_time.tm_year),
            (addresses.SYNCHRONOUS_RTC_MONTH_DAY, (current_time.tm_mon << 8) + current_time.tm_mday),
            (addresses.SYNCHRONOUS_RTC_HOUR_MINUTE, (current_time.tm_hour << 8) + current_time.tm_min),
            (addresses.SYNCHRONOUS_RTC_SECOND, current_time.tm_sec),
        ):
            await self.write_register(register, value, False)
        self.time_of_next_update = time.localtime(time.time() + 3600)

    def add_update_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._update_listeners.append(listener)
        return lambda: self._update_listeners.remove(listener)

    def _notify_update_listeners(self) -> None:
        for listener in list(self._update_listeners):
            listener()

    def add_status_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._status_listeners.append(listener)
        return lambda: self._status_listeners.remove(listener)

    def notify_status(self) -> None:
        for listener in list(self._status_listeners):
            listener()

    def set_accessible(self, accessible: bool) -> None:
        if self.accessible != accessible:
            self.accessible = accessible
            self._notify_update_listeners()


class DeviceEntityMixin:
    """Keep existing entities in sync with their device's shared register store."""

    _attr_should_poll = False

    @property
    def available(self) -> bool:
        return self.register_store.accessible is True

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self.register_store.add_update_listener(self.async_write_ha_state))


def setup_device_entities(entry, gateway: Gateway, create_entities) -> None:
    """Create entities once a device has been identified, including after recovery."""
    def watch(store):
        created = False

        def update():
            nonlocal created
            if not created and store.device_type is not None:
                created = True
                create_entities(store)

        entry.async_on_unload(store.add_update_listener(update))
        update()

    for store in gateway.stores.values():
        watch(store)
