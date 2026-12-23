"""Shared gateway connection and per-device register stores."""
from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import TypeVar

from modbus_connection import (
    ModbusError,
    ModbusExceptionError,
    ModbusProtocolError,
    ModbusTimeoutError,
    ModbusUnit,
)

from .const import (
    DEFAULT_MAX_ATTEMPTS,
    DEVICE_TYPE_THERMOSTAT,
    DEVICE_TYPE_TIMER,
    DOMAIN,
    RegisterAddresses,
    ThermostatRegisterAddresses,
)

_T = TypeVar("_T")


class Gateway:
    """Track requests from this integration on a shared Modbus connection."""

    def __init__(
        self,
        host: str,
        port: int | None,
        identity: str,
        request_interval: float = 0,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    ) -> None:
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        self.host = host
        self.port = port
        self.identity = identity
        self.device_id: str
        self.lock = asyncio.Lock()
        self.sent = 0
        self.received = 0
        self.errors = 0
        self.listeners: list[Callable[[], None]] = []
        self.stores: dict[int, heatmiser_edge_register_store] = {}
        self.request_interval = request_interval
        self.max_attempts = max_attempts
        self._last_request_end: float | None = None

    @property
    def address(self) -> str:
        return self.host if self.port is None else f"{self.host}:{self.port}"

    def add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        self.listeners.append(listener)
        return lambda: self.listeners.remove(listener)

    def notify(self) -> None:
        for listener in list(self.listeners):
            listener()

    def reset_errors(self) -> None:
        """Reset gateway and downstream device communication error counters."""
        self.errors = 0
        for store in self.stores.values():
            store.errors = 0
            store.notify_status()
        self.notify()

    async def request(
        self, store: heatmiser_edge_register_store, operation: Callable[[], Awaitable[_T]]
    ) -> _T:
        async with self.lock:
            attempt = 0
            while True:
                attempt += 1
                if self._last_request_end is not None:
                    delay = self.request_interval - (time.monotonic() - self._last_request_end)
                    if delay > 0:
                        await asyncio.sleep(delay)
                self.sent += 1
                store.last_sent = datetime.now(timezone.utc)
                self.notify()
                store.notify_status()
                try:
                    result = await operation()
                    self.received += 1
                    store.last_received = datetime.now(timezone.utc)
                    store.set_accessible(True)
                    return result
                except (OSError, asyncio.TimeoutError, ModbusError) as error:
                    if isinstance(error, ModbusExceptionError):
                        self.received += 1
                        store.last_received = datetime.now(timezone.utc)
                    self.errors += 1
                    store.errors += 1
                    if (
                        not isinstance(error, (asyncio.TimeoutError, ModbusTimeoutError))
                        or attempt >= self.max_attempts
                    ):
                        store.set_accessible(False)
                        raise
                finally:
                    self._last_request_end = time.monotonic()
                    self.notify()
                    store.notify_status()


class heatmiser_edge_register_store:
    """Cache registers and communication status for a single Modbus device."""

    def __init__(self, gateway: Gateway, unit: ModbusUnit, modbus_id: int, name: str, identity_host: str) -> None:
        self.gateway = gateway
        self.unit = unit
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
        self.errors = 0
        self.last_sent: datetime | None = None
        self.last_received: datetime | None = None
        self._update_listeners: list[Callable[[], None]] = []
        self._status_listeners: list[Callable[[], None]] = []
        self._update_lock = asyncio.Lock()
        self.pending_schedule: dict[int, int] = {}

    @property
    def device_identifier(self) -> str:
        return f"{DOMAIN}_device_{self.gateway.identity}_{self._slave_id}"

    async def async_ping(self) -> None:
        """Read a common status register without changing cached values."""
        async def read_status() -> None:
            result = await self.unit.read_holding_registers(
                int(ThermostatRegisterAddresses.RELAY_STATUS_RD), 1
            )
            if len(result) != 1:
                raise ModbusProtocolError(f"Short register response from device {self._slave_id}")

        await self.gateway.request(self, read_status)

    async def write_register(self, register: int, value: int, refresh_values_after_writing: bool) -> None:
        await self.gateway.request(self, lambda: self.unit.write_register(int(register), int(value)))
        if refresh_values_after_writing:
            await self.async_update()

    async def write_register_range(self, start_register: int, values: list[int], refresh_values_after_writing: bool) -> None:
        for offset in range(0, len(values), 10):
            await self.gateway.request(
                self, lambda: self.unit.write_registers(int(start_register) + offset, values[offset:offset + 10])
            )
        if refresh_values_after_writing:
            await self.async_update()

    async def async_update(self) -> None:
        async with self._update_lock:
            await self._flush_schedule()
            values = []
            for start in range(0, 218, 10):
                count = min(10, 218 - start)
                result = await self.gateway.request(
                    self, lambda: self.unit.read_holding_registers(start, count)
                )
                if len(result) != count:
                    self.set_accessible(False)
                    self.gateway.errors += 1
                    self.errors += 1
                    self.gateway.notify()
                    self.notify_status()
                    raise ModbusProtocolError(f"Short register response from device {self._slave_id}")
                values.extend(result)
            self.registers = values
            self.device_type = (
                DEVICE_TYPE_THERMOSTAT
                if values[int(ThermostatRegisterAddresses.ROOM_TEMPERATURE_RD)] > 1
                else DEVICE_TYPE_TIMER
            )
            self._notify_update_listeners()
            await self.async_update_device_time()

    def stage_schedule(self, changes: dict[int, int]) -> None:
        """Update cached schedule values while the caller holds the update lock."""
        self.registers = self.registers.copy()
        for address, value in changes.items():
            self.registers[address] = value
            self.pending_schedule[address] = value
        self._notify_update_listeners()

    async def _flush_schedule(self) -> None:
        """Write queued contiguous chunks; retain failed chunks for the next poll."""
        while self.pending_schedule:
            addresses = sorted(self.pending_schedule)
            start = addresses[0]
            chunk = [start]
            for address in addresses[1:]:
                if address != chunk[-1] + 1 or len(chunk) == 10:
                    break
                chunk.append(address)
            values = [self.pending_schedule[address] for address in chunk]
            await self.gateway.request(self, lambda: self.unit.write_registers(start, values))
            for address in chunk:
                del self.pending_schedule[address]

    async def async_set_schedule_mode(self, mode: int) -> None:
        """Write a mode immediately without altering schedule registers."""
        async with self._update_lock:
            await self.write_register(28, mode, False)
            self.registers[28] = mode
            self._notify_update_listeners()

    async def async_update_device_time(self) -> None:
        current_time = time.localtime()
        if self.time_of_next_update is not None and current_time <= self.time_of_next_update:
            return
        if self.device_type is None:
            raise ModbusProtocolError(f"Device {self._slave_id} has not been identified")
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
