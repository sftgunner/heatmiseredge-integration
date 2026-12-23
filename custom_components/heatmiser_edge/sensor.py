"""Support for the Heatmiser Edge themostats using the Modbus protocol."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from .const import *
from .heatmiser_edge import *

from homeassistant.components.sensor import (
    SensorEntity,
    SensorDeviceClass,
    SensorStateClass,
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
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers import entity_registry as er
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
    registry = er.async_get(hass)
    error_prefix = f"{gateway.identity}_modbus_"
    active_errors = {
        f"{error_prefix}{store._slave_id}_errors" for store in gateway.stores.values()
    }
    for entity in er.async_entries_for_config_entry(registry, config_entry.entry_id):
        if (entity.domain == "sensor" and entity.unique_id.startswith(error_prefix)
                and entity.unique_id.endswith("_errors") and entity.unique_id not in active_errors):
            registry.async_remove(entity.entity_id)
    async_add_entities(
        [HeatmiserEdgeGatewayConnectionType(gateway)]
        + [HeatmiserEdgeGatewayStatistic(gateway, field, label) for field, label in (
            ("sent", "Messages sent"),
            ("received", "Responses received"),
            ("errors", "Communication errors"),
        )]
        + [HeatmiserEdgeDeviceId(store) for store in gateway.stores.values()]
        + [HeatmiserEdgeMessageTime(store, field, label)
           for store in gateway.stores.values()
           for field, label in (("last_sent", "Last message sent"), ("last_received", "Last response received"))]
        + [HeatmiserEdgeGatewayMessageTime(gateway, store) for store in gateway.stores.values()]
        + [HeatmiserEdgeGatewayDeviceErrors(gateway, store) for store in gateway.stores.values()]
    )

    def create_entities(register_store):
        host = register_store._host
        port = register_store._port
        slave_id = register_store._slave_id
        name = register_store.name

        ReadableRegisters = []

        register_lookup = [
            {
                "name": "Code version number",
                "register": RegisterAddresses[register_store.device_type].CODE_VERSION_NUMBER_RD,
                "gain": 1, "offset": 0, "units": "", "visible": False,
            },
            {"name": "Time period (current)", "register": RegisterAddresses[register_store.device_type].CURRENT_SCHEDULE_RD, "gain": 1, "offset": 0, "units": ""},
            {"name": "Time period (next scheduled)", "register": RegisterAddresses[register_store.device_type].NEXT_SCHEDULE_RD, "gain": 1, "offset": 0, "units": ""},
        ]
        # Add device specific writable registers
        if register_store.device_type == DEVICE_TYPE_THERMOSTAT:
            register_lookup.append({"name": "Rate of Change", "register": 12, "gain": 1, "offset": 0, "units": "mins per degC"})
            register_lookup.append({
                "name": "Board sensor temp (raw)", "register": 14, "gain": 10,
                "offset": 0, "units": UnitOfTemperature.CELSIUS, "visible": False,
            })
            register_lookup.append({"name": "Board sensor temp (calib)", "register": 15, "gain": 10, "offset": 0, "units": UnitOfTemperature.CELSIUS})
        elif register_store.device_type == DEVICE_TYPE_TIMER:
            # No device specific writable registers for the timer
            register_lookup.append({"name": "Current operation mode (timer)", "register": 8, "gain": 1, "offset": 0, "units": ""})
            pass


        for rg in register_lookup:
            ReadableRegisters.append(HeatmiserEdgeReadableRegisterGeneric(
                host, port, slave_id, name, register_store, rg["register"], rg["name"],
                rg["gain"], rg["offset"], rg["units"], visible=rg.get("visible", True),
            ))

        # Add all entities to HA
        async_add_entities(ReadableRegisters)



    setup_device_entities(config_entry, gateway, create_entities)


class HeatmiserEdgeGatewayConnectionType(SensorEntity):
    """Expose the gateway's configured connection type."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_should_poll = False
    _attr_name = "Gateway connection type"

    def __init__(self, gateway):
        self.gateway = gateway
        self._attr_unique_id = f"{gateway.identity}_connection_type"
        self._attr_native_value = "Serial" if gateway.port is None else "TCP"

    @property
    def device_info(self):
        return DeviceInfo(identifiers={(DOMAIN, self.gateway.identity)})


class HeatmiserEdgeGatewayStatistic(SensorEntity):
    """A count of Modbus communication activity for the gateway."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_should_poll = False
    _attr_state_class = SensorStateClass.TOTAL_INCREASING

    def __init__(self, gateway, field, label):
        self.gateway = gateway
        self.field = field
        self._attr_name = f"Gateway {label}"
        self._attr_unique_id = f"{gateway.identity}_{field}"

    @property
    def device_info(self):
        return DeviceInfo(identifiers={(DOMAIN, self.gateway.identity)})

    @property
    def native_value(self):
        return getattr(self.gateway, self.field)

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.async_on_remove(self.gateway.add_listener(self.async_write_ha_state))


class HeatmiserEdgeDeviceId(SensorEntity):
    """Expose the device's Modbus ID."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_should_poll = False

    def __init__(self, store):
        self.store = store
        self._attr_name = f"{store.name} Device ID"
        self._attr_unique_id = f"{store.device_identifier}_device_id"

    @property
    def device_info(self):
        return DeviceInfo(
            identifiers={(DOMAIN, self.store.device_identifier)},
            via_device_id=self.store.gateway.device_id,
            name=self.store.name,
            manufacturer="Heatmiser",
            model="Edge",
        )

    @property
    def native_value(self) -> int:
        return self.store._slave_id


class HeatmiserEdgeMessageTime(SensorEntity):
    """Time of the last request or response for a device."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_should_poll = False

    def __init__(self, store, field, label):
        self.store = store
        self.field = field
        self._attr_name = f"{store.name} {label}"
        self._attr_unique_id = f"{store.device_identifier}_{field}"

    @property
    def device_info(self):
        return DeviceInfo(
            identifiers={(DOMAIN, self.store.device_identifier)},
            via_device_id=self.store.gateway.device_id,
            name=self.store.name,
            manufacturer="Heatmiser",
            model="Edge",
        )

    @property
    def native_value(self):
        return getattr(self.store, self.field)

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.async_on_remove(self.store.add_status_listener(self.async_write_ha_state))


class HeatmiserEdgeGatewayMessageTime(SensorEntity):
    """Expose each downstream device's last response time on the gateway."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_should_poll = False

    def __init__(self, gateway, store):
        self.gateway = gateway
        self.store = store
        self._attr_name = f"Modbus ID {store._slave_id} Last received message time"
        self._attr_unique_id = f"{gateway.identity}_modbus_{store._slave_id}_last_received"

    @property
    def device_info(self):
        return DeviceInfo(identifiers={(DOMAIN, self.gateway.identity)})

    @property
    def native_value(self):
        return self.store.last_received

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.async_on_remove(self.store.add_status_listener(self.async_write_ha_state))


class HeatmiserEdgeGatewayDeviceErrors(SensorEntity):
    """Expose each downstream device's communication error count on the gateway."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_should_poll = False
    _attr_state_class = SensorStateClass.TOTAL_INCREASING

    def __init__(self, gateway, store):
        self.gateway = gateway
        self.store = store
        self._attr_name = f"Modbus ID {store._slave_id} Communication errors"
        self._attr_unique_id = f"{gateway.identity}_modbus_{store._slave_id}_errors"

    @property
    def device_info(self):
        return DeviceInfo(identifiers={(DOMAIN, self.gateway.identity)})

    @property
    def native_value(self):
        return self.store.errors

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.async_on_remove(self.store.add_status_listener(self.async_write_ha_state))


class HeatmiserEdgeReadableRegisterGeneric(DeviceEntityMixin, SensorEntity):
    """Representation of a Heatmiser Edge thermostat."""

    def __init__(
        self, host, port, slave_id, name, register_store: heatmiser_edge_register_store,
        register_id, register_name, gain, offset, units, visible: bool = True,
    ):
        """Initialize the register write."""
        self._host = host
        self._port = port
        self._slave_id = slave_id
        self._register_id = register_id
        self._name = f"{name} {register_name}"
        self._device_name = name

        self.register_store = register_store
        
        self._id = f"{DOMAIN}{self.register_store.identity_host}{self.register_store.identity_modbus_id}{self.register_store.device_type}"

        self._native_value = None

        self._gain = gain
        self._offset = offset

        self._attr_native_unit_of_measurement = units
        self._attr_entity_registry_visible_default = visible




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
        return EntityCategory.DIAGNOSTIC

    @property
    def name(self):
        """Return the name of the thermostat, if any."""
        return self._name

    @property
    def unique_id(self):
        return f"{self._id}_readableregister{self._register_id}"

    @property
    def native_value(self):
        """Return the current value."""
        if self.register_store.registers[self._register_id] != None:
            if (self._gain == 1) and (self._offset == 0):
                self._native_value = int(self.register_store.registers[self._register_id])
            else:
                self._native_value = (self.register_store.registers[self._register_id] / self._gain) - self._offset
        else:
            self._native_value = None
        return self._native_value
