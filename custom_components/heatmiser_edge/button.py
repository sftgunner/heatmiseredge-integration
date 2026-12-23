"""Support for the Heatmiser Edge themostats using the Modbus protocol."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from modbus_connection import ModbusError
import voluptuous as vol

from .const import *
from .heatmiser_edge import *

from homeassistant.components.button import (
    ButtonEntity,
)
from homeassistant.const import (
    ATTR_TEMPERATURE,
    CONF_HOST,
    CONF_ID,
    CONF_NAME,
    CONF_PORT,
    UnitOfTemperature,
    EntityCategory,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import ConfigType, DiscoveryInfoType


_LOGGER = logging.getLogger(__name__)

# This function is called as part of the __init__.async_setup_entry (via the
# hass.config_entries.async_forward_entry_setup call)
async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add cover for passed config_entry in HA."""
    gateway = hass.data[DOMAIN][config_entry.entry_id]
    async_add_entities(
        [HeatmiserEdgeResetGatewayErrorsButton(gateway)]
        + [HeatmiserEdgePingButton(store) for store in gateway.stores.values()]
    )

    def create_entities(register_store):
        if register_store.device_type != DEVICE_TYPE_THERMOSTAT:
            return
        host = register_store._host
        port = register_store._port
        slave_id = register_store._slave_id
        name = register_store.name

        # register_id = int(ThermostatRegisterAddresses.THERMOSTAT_ON_OFF_MODE)

        ScheduleTempRegisters = []

        register_map = {
            "1Mon": 74,
            "2Tue": 98,
            "3Wed": 122,
            "4Thu": 146,
            "5Fri": 170,
            "6Sat": 194,
            "7Sun": 50
        }

        for dayname, startingregister in register_map.items():
            for i in range(0,4):
                ScheduleTempRegisters.append(HeatmiserEdgeClearTimePeriodButton(host, port, slave_id, name, register_store, startingregister+(i*4), f"{dayname} Period{i+1} Temp delete"))
    



        # WritableRegister = HeatmiserEdgeWritableRegisterTemp(host, port, slave_id, name, register_id, register_name)

        # Add all entities to HA
        async_add_entities(ScheduleTempRegisters)

    setup_device_entities(config_entry, gateway, create_entities)


class HeatmiserEdgePingButton(ButtonEntity):
    """Ping a device even when it is inaccessible or not yet identified."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_visible_default = False
    _attr_should_poll = False

    def __init__(self, store: heatmiser_edge_register_store):
        self.store = store
        self._attr_name = f"{store.name} Ping"
        self._attr_unique_id = f"{store.device_identifier}_ping"

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self.store.device_identifier)},
            via_device_id=self.store.gateway.device_id,
            name=self.store.name,
            manufacturer="Heatmiser",
            model="Edge",
        )

    async def async_press(self) -> None:
        """Ping the device and report any communication failure."""
        try:
            await self.store.async_ping()
        except (OSError, asyncio.TimeoutError, ModbusError) as err:
            raise HomeAssistantError(
                f"Unable to ping Modbus device {self.store._slave_id}: {err}"
            ) from err


class HeatmiserEdgeResetGatewayErrorsButton(ButtonEntity):
    """Reset gateway and device communication error counters."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_should_poll = False

    def __init__(self, gateway):
        self.gateway = gateway
        self._attr_name = "Reset error counters"
        self._attr_translation_key = "reset_errors"
        self._attr_unique_id = f"{gateway.identity}_reset_errors"

    @property
    def device_info(self) -> DeviceInfo:
        """Return the gateway device info."""
        return DeviceInfo(identifiers={(DOMAIN, self.gateway.identity)})

    async def async_press(self) -> None:
        """Reset communication error counters."""
        self.gateway.reset_errors()


class HeatmiserEdgeClearTimePeriodButton(DeviceEntityMixin, ButtonEntity):
    """Representation of a Heatmiser Edge thermostat."""

    _attr_entity_registry_enabled_default = False

    def __init__(self, host, port, slave_id, name, register_store: heatmiser_edge_register_store, register_id, register_name):
        """Initialize the register write."""
        self._host = host
        self._port = port
        self._slave_id = slave_id
        self._register_id = register_id
        self._name = f"{name} {register_name}"
        self._device_name = name

        self.register_store = register_store
        
        self._id = f"{DOMAIN}{self.register_store.identity_host}{self.register_store.identity_modbus_id}{self.register_store.device_type}"




    @property
    def device_info(self) -> DeviceInfo:
        """Return the device info"""
        return DeviceInfo(
            identifiers={(DOMAIN, self._id), (DOMAIN, self.register_store.device_identifier)},
                via_device_id=self.register_store.gateway.device_id,
                name=self._device_name,
                sw_version="1.0.0",
                model="Edge",
                manufacturer="Heatmiser",
                )
    
    @property
    def entity_category(self):
        return EntityCategory.CONFIG

    @property
    def name(self):
        """Return the name of the thermostat, if any."""
        return self._name

    @property
    def unique_id(self):
        return f"{self._id}_clearregister{self._register_id}"


    async def async_press(self) -> None:
        """Update the current value."""
        _LOGGER.warning("Attempting to clear time period")
        await self.register_store.write_register(self._register_id, 24, False)

        self.register_store.registers[self._register_id] = int(24)