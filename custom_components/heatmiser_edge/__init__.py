"""The heatmiser_edge component."""
from __future__ import annotations

import logging
import asyncio
from contextlib import AsyncExitStack
from datetime import timedelta
from modbus_connection import ModbusError, ModbusSerialParams, ModbusTcpParams
from homeassistant.components.modbus import async_get_unit
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.const import Platform, CONF_HOST, CONF_PORT
import voluptuous as vol
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
# from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.exceptions import ServiceValidationError, ConfigEntryError
from homeassistant.helpers.event import async_track_time_interval

from .const import *
from .heatmiser_edge import *

# List of platforms to support. There should be a matching .py file for each,
# eg <cover.py> and <sensor.py>
# PLATFORMS = [Platform.CLIMATE, Platform.NUMBER]
PLATFORMS_ALL = [Platform.CLIMATE, Platform.SWITCH, Platform.NUMBER, Platform.TIME, Platform.BUTTON, Platform.SENSOR, Platform.BINARY_SENSOR, Platform.SELECT]

_LOGGER = logging.getLogger(__name__)


def _store_for_device(hass, device_entry):
    """Resolve a service target to its store, not merely its config entry."""
    gateway = hass.data.get(DOMAIN, {}).get(device_entry.config_entry_id)
    if gateway is not None:
        for store in gateway.stores.values():
            if (DOMAIN, store.device_identifier) in device_entry.identifiers:
                return store
    raise ServiceValidationError(f"Device {device_entry.id} is not a Heatmiser Edge device")


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up is called when Home Assistant is loading our component."""
    # Important that the service action is registered in this function to ensure that it still responds with a helpful error if no config entry is set up
    
    # TODO: Add service to force register to be refreshed
    # TODO: Add service to bulk write to multiple registers at once
    
    def schedule_devices(device_ids, allow_unread=False):
        if not isinstance(device_ids, list) or not device_ids or any(
            not isinstance(device_id, str) or not device_id for device_id in device_ids
        ) or len(set(device_ids)) != len(device_ids):
            raise ServiceValidationError("Provide a non-empty list of distinct devices")
        registry = dr.async_get(hass)
        devices = []
        for device_id in device_ids:
            device = registry.async_get(device_id)
            if device is None:
                raise ServiceValidationError(f"Device {device_id} not found")
            store = _store_for_device(hass, device)
            if store.device_type not in (DEVICE_TYPE_THERMOSTAT, DEVICE_TYPE_TIMER) and not (
                allow_unread and store.device_type is None
            ):
                raise ServiceValidationError(f"Device {device_id} has not been read yet")
            devices.append((device, store))
        if len({store.device_type for _, store in devices if store.device_type is not None}) > 1:
            raise ServiceValidationError("Thermostats and timers cannot be grouped together")
        return devices

    async def get_schedules(call: ServiceCall) -> dict:
        """Return cached schedule and status values without contacting devices."""
        devices = schedule_devices(call.data.get("devices"), allow_unread=True)
        result = []
        for device, store in devices:
            if store.device_type is None:
                result.append({
                    "device": device.id,
                    "name": device.name_by_user or device.name or store.name,
                    "type": None,
                    "registers": None,
                    "accessible": store.accessible,
                })
                continue
            end = 218 if store.device_type == DEVICE_TYPE_THERMOSTAT else 162
            result.append({
                "device": device.id,
                "name": device.name_by_user or device.name or store.name,
                "type": "thermostat" if store.device_type == DEVICE_TYPE_THERMOSTAT else "timer",
                "mode": store.registers[28],
                "registers": store.registers[50:end],
                "temperature": store.registers[2] / 10 if store.device_type == DEVICE_TYPE_THERMOSTAT else None,
                "relay": store.registers[1],
                "power": store.registers[7 if store.device_type == DEVICE_TYPE_THERMOSTAT else 2],
                "accessible": store.accessible,
                "pending": bool(store.pending_schedule),
            })
        return {"devices": result}

    async def stage_schedules(call: ServiceCall) -> None:
        """Atomically stage validated, unchanged schedule registers in the cache."""
        updates = call.data.get("updates")
        if not isinstance(updates, list) or not updates or any(not isinstance(item, dict) for item in updates):
            raise ServiceValidationError("Provide schedule updates for at least one device")
        devices = schedule_devices([item.get("device") for item in updates])
        async with AsyncExitStack() as stack:
            for _, store in sorted(devices, key=lambda item: item[0].id):
                await stack.enter_async_context(store._update_lock)
            validated = []
            for update, (device, store) in zip(updates, devices):
                changes = update.get("changes")
                if not isinstance(changes, list):
                    raise ServiceValidationError(f"Invalid changes for {device.id}")
                if type(update.get("expected_mode")) is not int or update["expected_mode"] != store.registers[28]:
                    raise ServiceValidationError(f"Schedule mode for {device.name or device.id} changed since it was loaded")
                staged = {}
                end = 218 if store.device_type == DEVICE_TYPE_THERMOSTAT else 162
                for change in changes:
                    if not isinstance(change, dict):
                        raise ServiceValidationError("Invalid schedule change")
                    address, value, expected = (change.get(key) for key in ("register", "value", "expected"))
                    if (type(address) is not int or not 50 <= address < end
                            or type(value) is not int or not 0 <= value <= 65535
                            or type(expected) is not int or address in staged):
                        raise ServiceValidationError(f"Invalid schedule register change for {device.id}")
                    if store.registers[address] != expected:
                        raise ServiceValidationError(
                            f"Schedule for {device.name or device.id} changed since it was loaded; reload before applying"
                        )
                    staged[address] = value
                validated.append((store, staged))
            if not any(staged for _, staged in validated):
                raise ServiceValidationError("No schedule changes provided")
            for store, staged in validated:
                if staged:
                    store.stage_schedule(staged)

    async def align_schedule_modes(call: ServiceCall) -> None:
        """Immediately change modes without modifying daily schedules."""
        devices = schedule_devices(call.data.get("devices"))
        mode = call.data.get("mode")
        if type(mode) is not int or mode not in (0, 1, 2, 3):
            raise ServiceValidationError("Invalid schedule mode")
        if mode not in {store.registers[28] for _, store in devices}:
            raise ServiceValidationError("Choose a mode already used by a selected device")
        for _, store in devices:
            if store.registers[28] != mode:
                await store.async_set_schedule_mode(mode)

    async def write_register(call: ServiceCall) -> None:
        """Handle the service call to write a register."""
        _LOGGER.debug(f"[DEBUG] write_register service called with data: {call.data}")
        # if not call.target:
        #     raise ValueError("No target device specified")
            
        device_registry = dr.async_get(hass)
        
        # Handle both device_id and device formats
        # device_ids = []
        # if "device_id" in call.target:
        #     device_ids.append(call.target["device_id"])
        # elif "device" in call.target:
        #     device_ids.extend(call.target["device"])
        
        device_ids = call.data.get("device")
        if isinstance(device_ids, str):
            device_ids = [device_ids]
        
        for device_id in device_ids:
            _LOGGER.debug(f"[DEBUG] Processing device_id: {device_id}")
            
            device_entry = device_registry.async_get(device_id)
            if not device_entry:
                raise ServiceValidationError(f"Device {device_id} not found")
                
            # Find the config entry for this device
            register_store = _store_for_device(hass, device_entry)
            
            if not register_store:
                raise ServiceValidationError(f"Device {device_id} is not a Heatmiser Edge device")
            
            register = call.data.get("register")
            if register < 50 or register > 217:
                raise ServiceValidationError("Register must be between 50 and 217 (schedule area)")
            
            value = call.data.get("value")
            
            refresh_values_after_writing = call.data.get("refresh_values_after_writing",False)
            
            _LOGGER.debug(f"[DEBUG] Service call to write register {register} with value {value} for device {device_id}")
            
            await register_store.write_register(register, value, refresh_values_after_writing)
            
    async def write_register_range(call: ServiceCall) -> None:
        """Handle the service call to write a range of registers."""
        _LOGGER.debug(f"[DEBUG] write_register_range service called with data: {call.data}")
        # if not call.target:
        #     raise ValueError("No target device specified")
            
        device_registry = dr.async_get(hass)
        
        device_ids = call.data.get("device")
        if isinstance(device_ids, str):
            device_ids = [device_ids]
        
        for device_id in device_ids:
            _LOGGER.debug(f"[DEBUG] Processing device_id: {device_id}")
            
            device_entry = device_registry.async_get(device_id)
            if not device_entry:
                raise ServiceValidationError(f"Device {device_id} not found")
                
            # Find the config entry for this device
            register_store = _store_for_device(hass, device_entry)
            
            if not register_store:
                raise ServiceValidationError(f"Device {device_id} is not a Heatmiser Edge device")
            
            start_register = call.data.get("register")
            if start_register < 50 or start_register > 217:
                raise ServiceValidationError("Start register must be between 50 and 217 (schedule area)")
            
            valuesString = call.data.get("values")
            values = valuesString.split(",")
            values = [int(v) for v in values]
            # if not isinstance(values, list) or not all(isinstance(v, int) for v in values):
            #     raise ValueError("Values must be a list of integers")
            
            refresh_values_after_writing = call.data.get("refresh_values_after_writing",False)
            
            if start_register + len(values) - 1 > 217:
                raise ServiceValidationError("Register range exceeds schedule area (max register 217)")
            
            _LOGGER.debug(f"[DEBUG] Service call to write registers starting at {start_register} with values {values} for device {device_id}")
            
            await register_store.write_register_range(start_register, values, refresh_values_after_writing)

    async def boost_thermostat_heating(call: ServiceCall) -> None:
        """Handle the service call to temporarily boost thermostat heating."""
        _LOGGER.debug(f"[DEBUG] boost_thermostat_heating service called with data: {call.data}")
        
        device_registry = dr.async_get(hass)
        device_ids = call.data.get("device")
        if isinstance(device_ids, str):
            device_ids = [device_ids]
        
        for device_id in device_ids:
            _LOGGER.debug(f"[DEBUG] Processing device_id: {device_id}")
            
            device_entry = device_registry.async_get(device_id)
            if not device_entry:
                raise ServiceValidationError(f"Device {device_id} not found")
                
            # Find the config entry for this device
            register_store = _store_for_device(hass, device_entry)
            
            # Check it has a register store (i.e. is a Heatmiser Edge device)
            if not register_store:
                raise ServiceValidationError(f"Device {device_id} is not a Heatmiser Edge device")
            
            # Check device is a thermostat
            if register_store.device_type != DEVICE_TYPE_THERMOSTAT:
                raise ServiceValidationError(f"Device {device_id} is not a thermostat")
            
            # Get service parameters
            temperature = call.data.get("temperature")
            duration_hours = call.data.get("duration_hours", 0)
            duration_minutes = call.data.get("duration_minutes", 0)
            frost_protection_override = call.data.get("frost_protection_override", False)
            
            # Check device is not in frost protection mode
            if not frost_protection_override:
                if register_store.registers[int(ThermostatRegisterAddresses.CURRENT_OPERATION_MODE_RD)] == int(PRESET_MODES.index("Frost protection")): # Frost protection mode 
                    raise ServiceValidationError(f"Device {device_id} is currently in frost protection mode. Boosting is not allowed in this mode unless 'frost_protection_override' is set to true.")
            
            # Validate parameters
            if not 5 <= temperature <= 35:
                raise ServiceValidationError("Temperature must be between 5 and 35 degrees Celsius")
            if not 0 <= duration_hours <= 99:
                raise ServiceValidationError("Duration hours must be between 0 and 99")
            if not 0 <= duration_minutes <= 59:
                raise ServiceValidationError("Duration minutes must be between 0 and 59")
            
            _LOGGER.info(f"Boosting thermostat {device_id} to {temperature}°C for {duration_hours}h{duration_minutes}m")
            
            try:
                # Step 1: Sync time to device
                await register_store.async_update_device_time()
                
                # Step 2: Update hold time register (HOLDTIME_HOUR_MIN)
                # High 8 bits = hours, low 8 bits = minutes
                hold_time_value = (duration_hours << 8) | duration_minutes
                await register_store.write_register(
                    int(ThermostatRegisterAddresses.HOLDTIME_HOUR_MIN),
                    hold_time_value,
                    refresh_values_after_writing=False
                )
                
                # Step 3: Update hold set temperature register
                # Temperature is scaled by factor of 10 (20°C = 200)
                temp_register_value = int(temperature * 10)
                await register_store.write_register(
                    int(ThermostatRegisterAddresses.HOLD_SET_TEMPERATURE),
                    temp_register_value,
                    refresh_values_after_writing=False
                )
                
                # Step 4: Change operation mode to Hold
                # "Hold" is at index 2 in PRESET_MODES
                await register_store.write_register(
                    int(ThermostatRegisterAddresses.CURRENT_OPERATION_MODE),
                    2,  # Hold mode
                    refresh_values_after_writing=False
                )
                await register_store.async_refresh_registers({
                    int(ThermostatRegisterAddresses.HOLDTIME_HOUR_MIN),
                    int(ThermostatRegisterAddresses.HOLD_SET_TEMPERATURE),
                    int(ThermostatRegisterAddresses.CURRENT_OPERATION_MODE),
                })
            except Exception as ex:
                _LOGGER.error(f"Error boosting thermostat: {ex}")
                raise

    async def boost_timer_output(call: ServiceCall) -> None:
        """Handle the service call to temporarily boost timer output."""
        _LOGGER.debug(f"[DEBUG] boost_timer_output service called with data: {call.data}")
        
        device_registry = dr.async_get(hass)
        device_ids = call.data.get("device")
        if isinstance(device_ids, str):
            device_ids = [device_ids]
        
        for device_id in device_ids:
            _LOGGER.debug(f"[DEBUG] Processing device_id: {device_id}")
            
            device_entry = device_registry.async_get(device_id)
            if not device_entry:
                raise ServiceValidationError(f"Device {device_id} not found")
                
            # Find the config entry for this device
            register_store = _store_for_device(hass, device_entry)
            
            if not register_store:
                raise ServiceValidationError(f"Device {device_id} is not a Heatmiser Edge device")
            
            if register_store.device_type != DEVICE_TYPE_TIMER:
                raise ServiceValidationError(f"Device {device_id} is not a timer")
            
            # Get service parameters
            state = call.data.get("state")
            duration_hours = call.data.get("duration_hours", 0)
            duration_minutes = call.data.get("duration_minutes", 0)
            frost_protection_override = call.data.get("frost_protection_override", False)
            
            # Check device is not in frost protection mode
            if not frost_protection_override:
                if register_store.registers[int(TimerRegisterAddresses.CURRENT_OPERATION_MODE_RD)] == int(PRESET_MODES.index("Frost protection")): # Frost protection mode 
                    raise ServiceValidationError(f"Device {device_id} is currently in frost protection mode. Boosting is not allowed in this mode unless 'frost_protection_override' is set to true.")
            
            # Validate parameters
            if not 0 <= duration_hours <= 99:
                raise ServiceValidationError("Duration hours must be between 0 and 99")
            if not 0 <= duration_minutes <= 59:
                raise ServiceValidationError("Duration minutes must be between 0 and 59")
            
            _LOGGER.info(f"Boosting timer {device_id} to {state} for {duration_hours}h{duration_minutes}m")
            
            try:
                # Step 1: Sync time to device
                await register_store.async_update_device_time()
                
                # Step 2: Update hold time register (HOLDTIME_HOUR_MIN)
                # High 8 bits = hours, low 8 bits = minutes
                hold_time_value = (duration_hours << 8) | duration_minutes
                await register_store.write_register(
                    int(TimerRegisterAddresses.HOLDTIME_HOUR_MIN),
                    hold_time_value,
                    refresh_values_after_writing=False
                )
                
                # Step 3: Update timer out force register with boolean state
                await register_store.write_register(
                    int(TimerRegisterAddresses.TIMER_OUT_FORCE),
                    1 if state else 0,
                    refresh_values_after_writing=False
                )
                
                # Step 4: Change operation mode to Hold
                # "Hold" is at index 2 in PRESET_MODES
                await register_store.write_register(
                    int(TimerRegisterAddresses.CURRENT_OPERATION_MODE),
                    2,  # Hold mode
                    refresh_values_after_writing=False
                )
                await register_store.async_refresh_registers({
                    int(TimerRegisterAddresses.HOLDTIME_HOUR_MIN),
                    int(TimerRegisterAddresses.TIMER_OUT_FORCE),
                    int(TimerRegisterAddresses.CURRENT_OPERATION_MODE),
                })
            except Exception as ex:
                _LOGGER.error(f"Error boosting timer: {ex}")
                raise

    async def boost_heatmiser_generic(call: ServiceCall) -> None:
        """Handle the service call to boost a thermostat or timer device."""
        _LOGGER.debug(f"[DEBUG] boost_heatmiser_generic service called with data: {call.data}")

        device_registry = dr.async_get(hass)
        device_ids = call.data.get("device")
        if isinstance(device_ids, str):
            device_ids = [device_ids]

        for device_id in device_ids:
            _LOGGER.debug(f"[DEBUG] Processing device_id: {device_id}")

            device_entry = device_registry.async_get(device_id)
            if not device_entry:
                raise ServiceValidationError(f"Device {device_id} not found")

            # Find the config entry for this device
            register_store = _store_for_device(hass, device_entry)

            if not register_store:
                raise ServiceValidationError(f"Device {device_id} is not a Heatmiser Edge device")

            duration_hours = call.data.get("duration_hours", 0)
            duration_minutes = call.data.get("duration_minutes", 0)
            frost_protection_override = call.data.get("frost_protection_override", False)

            # Validate duration parameters
            if not 0 <= duration_hours <= 99:
                raise ServiceValidationError("Duration hours must be between 0 and 99")
            if not 0 <= duration_minutes <= 59:
                raise ServiceValidationError("Duration minutes must be between 0 and 59")

            if register_store.device_type == DEVICE_TYPE_THERMOSTAT:
                temperature = call.data.get("temperature", 24) # Default to 24 degC if not provided

                # Check device is not in frost protection mode
                if not frost_protection_override:
                    if register_store.registers[int(ThermostatRegisterAddresses.CURRENT_OPERATION_MODE_RD)] == int(PRESET_MODES.index("Frost protection")):
                        raise ServiceValidationError(
                            f"Device {device_id} is currently in frost protection mode. Boosting is not allowed in this mode unless 'frost_protection_override' is set to true."
                        )

                if not 5 <= temperature <= 35:
                    raise ServiceValidationError("Temperature must be between 5 and 35 degrees Celsius")

                _LOGGER.info(f"Boosting thermostat {device_id} to {temperature}°C for {duration_hours}h{duration_minutes}m")

                try:
                    await register_store.async_update_device_time()

                    hold_time_value = (duration_hours << 8) | duration_minutes
                    await register_store.write_register(
                        int(ThermostatRegisterAddresses.HOLDTIME_HOUR_MIN),
                        hold_time_value,
                        refresh_values_after_writing=False
                    )

                    temp_register_value = int(temperature * 10)
                    await register_store.write_register(
                        int(ThermostatRegisterAddresses.HOLD_SET_TEMPERATURE),
                        temp_register_value,
                        refresh_values_after_writing=False
                    )

                    await register_store.write_register(
                        int(ThermostatRegisterAddresses.CURRENT_OPERATION_MODE),
                        2,
                        refresh_values_after_writing=False
                    )
                    await register_store.async_refresh_registers({
                        int(ThermostatRegisterAddresses.HOLDTIME_HOUR_MIN),
                        int(ThermostatRegisterAddresses.HOLD_SET_TEMPERATURE),
                        int(ThermostatRegisterAddresses.CURRENT_OPERATION_MODE),
                    })
                except Exception as ex:
                    _LOGGER.error(f"Error boosting thermostat: {ex}")
                    raise
            elif register_store.device_type == DEVICE_TYPE_TIMER:
                # Temperature is ignored for timer devices; force output on
                if not frost_protection_override:
                    if register_store.registers[int(TimerRegisterAddresses.CURRENT_OPERATION_MODE_RD)] == int(PRESET_MODES.index("Frost protection")):
                        raise ServiceValidationError(
                            f"Device {device_id} is currently in frost protection mode. Boosting is not allowed in this mode unless 'frost_protection_override' is set to true."
                        )

                _LOGGER.info(f"Boosting timer {device_id} on for {duration_hours}h{duration_minutes}m")

                try:
                    await register_store.async_update_device_time()

                    hold_time_value = (duration_hours << 8) | duration_minutes
                    await register_store.write_register(
                        int(TimerRegisterAddresses.HOLDTIME_HOUR_MIN),
                        hold_time_value,
                        refresh_values_after_writing=False
                    )

                    await register_store.write_register(
                        int(TimerRegisterAddresses.TIMER_OUT_FORCE),
                        1,
                        refresh_values_after_writing=False
                    )

                    await register_store.write_register(
                        int(TimerRegisterAddresses.CURRENT_OPERATION_MODE),
                        2,
                        refresh_values_after_writing=False
                    )
                    await register_store.async_refresh_registers({
                        int(TimerRegisterAddresses.HOLDTIME_HOUR_MIN),
                        int(TimerRegisterAddresses.TIMER_OUT_FORCE),
                        int(TimerRegisterAddresses.CURRENT_OPERATION_MODE),
                    })
                except Exception as ex:
                    _LOGGER.error(f"Error boosting timer: {ex}")
                    raise
            else:
                raise ServiceValidationError(f"Device {device_id} has an unknown device type")

    async def reset_heatmiser_schedule(call: ServiceCall) -> None:
        """Handle the service call to reset a device to schedule mode."""
        _LOGGER.debug(f"[DEBUG] reset_heatmiser_schedule service called with data: {call.data}")

        device_registry = dr.async_get(hass)
        device_ids = call.data.get("device")
        if isinstance(device_ids, str):
            device_ids = [device_ids]

        for device_id in device_ids:
            _LOGGER.debug(f"[DEBUG] Processing device_id: {device_id}")

            device_entry = device_registry.async_get(device_id)
            if not device_entry:
                raise ServiceValidationError(f"Device {device_id} not found")

            register_store = _store_for_device(hass, device_entry)

            if not register_store:
                raise ServiceValidationError(f"Device {device_id} is not a Heatmiser Edge device")

            frost_protection_override = call.data.get("frost_protection_override", False)

            if not frost_protection_override:
                if register_store.device_type == DEVICE_TYPE_THERMOSTAT:
                    current_mode = register_store.registers[int(ThermostatRegisterAddresses.CURRENT_OPERATION_MODE_RD)]
                elif register_store.device_type == DEVICE_TYPE_TIMER:
                    current_mode = register_store.registers[int(TimerRegisterAddresses.CURRENT_OPERATION_MODE_RD)]
                else:
                    raise ServiceValidationError(f"Device {device_id} has an unknown device type")

                if current_mode == int(PRESET_MODES.index("Frost protection")):
                    raise ServiceValidationError(
                        f"Device {device_id} is currently in frost protection mode. Resetting to schedule is not allowed in this mode unless 'frost_protection_override' is set to true."
                    )

            _LOGGER.info(f"Resetting device {device_id} to schedule mode")

            try:
                await register_store.write_register(
                    int(ThermostatRegisterAddresses.CURRENT_OPERATION_MODE),
                    value=int(PRESET_MODES.index("Schedule")),
                    refresh_values_after_writing=True
                )
            except Exception as ex:
                _LOGGER.error(f"Error resetting device to schedule: {ex}")
                raise

    hass.services.async_register(DOMAIN, "get_schedules", get_schedules, supports_response=SupportsResponse.ONLY)
    hass.services.async_register(DOMAIN, "stage_schedules", stage_schedules)
    hass.services.async_register(DOMAIN, "align_schedule_modes", align_schedule_modes)

    # Register the service
    hass.services.async_register(
        DOMAIN,
        "write_register",
        write_register
        # Schema seems to be more trouble than it's worth, keeps complaining about device_id
        # schema=vol.Schema({
        #     vol.Required("device_id"): None,
        #     vol.Required("register"): int,
        #     vol.Required("value"): int,
        # })
    )

    hass.services.async_register(
        DOMAIN,
        "write_register_range",
        write_register_range
        # Schema seems to be more trouble than it's worth, keeps complaining about device_id
        # schema=vol.Schema({
        #     vol.Required("device_id"): None,
        #     vol.Required("register"): int,
        #     vol.Required("value"): int,
        # })
    )

    hass.services.async_register(
        DOMAIN,
        "boost_thermostat_heating",
        boost_thermostat_heating
    )

    hass.services.async_register(
        DOMAIN,
        "boost_timer_output",
        boost_timer_output
    )

    hass.services.async_register(
        DOMAIN,
        "boost_heatmiser_generic",
        boost_heatmiser_generic
    )

    hass.services.async_register(
        DOMAIN,
        "reset_heatmiser_schedule",
        reset_heatmiser_schedule
    )

    # Return boolean to indicate that initialization was successful.
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up one gateway and its devices."""
    if "devices" not in entry.data:
        raise ConfigEntryError(
            "Legacy per-device entry: remove existing Heatmiser Edge entries and add one gateway entry."
        )
    request_interval = entry.data.get(CONF_REQUEST_INTERVAL, DEFAULT_REQUEST_INTERVAL)
    max_attempts = entry.data.get(CONF_MAX_ATTEMPTS, DEFAULT_MAX_ATTEMPTS)
    response_timeout = entry.data.get(CONF_RESPONSE_TIMEOUT, DEFAULT_RESPONSE_TIMEOUT)
    message_spacing = entry.data.get(CONF_MESSAGE_SPACING, DEFAULT_MESSAGE_SPACING)
    if entry.data.get("type", TYPE_TCP) == TYPE_SERIAL:
        gateway = Gateway(
            entry.data["device"], None, entry.entry_id,
            request_interval=request_interval, max_attempts=max_attempts,
        )
        params = ModbusSerialParams(
            device=gateway.host, baudrate=9600, bytesize=8, parity="N", stopbits=1
        )
        model = "Modbus RTU serial connection"
    else:
        gateway = Gateway(
            entry.data["host"], entry.data["port"], entry.entry_id,
            request_interval=request_interval, max_attempts=max_attempts,
        )
        params = ModbusTcpParams(host=gateway.host, port=gateway.port)
        model = "Modbus TCP gateway"
    for device_id, device in entry.data["devices"].items():
        unit = async_get_unit(hass, entry, params, int(device_id))
        unit.require_timeout(response_timeout)
        entry.async_on_unload(lambda unit=unit: unit.require_timeout(None))
        unit.set_message_spacing(message_spacing)
        entry.async_on_unload(lambda unit=unit: unit.set_message_spacing(0))
        store = heatmiser_edge_register_store(
            gateway, unit, int(device_id), device["name"], device["identity_host"]
        )
        gateway.stores[int(device_id)] = store
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = gateway
    device_registry = dr.async_get(hass)
    active_ids = {store.device_identifier for store in gateway.stores.values()}
    prefix = f"{DOMAIN}_device_{gateway.identity}_"
    for device in dr.async_entries_for_config_entry(device_registry, entry.entry_id):
        if any(domain == DOMAIN and identifier.startswith(prefix) and identifier not in active_ids
               for domain, identifier in device.identifiers):
            entity_registry = er.async_get(hass)
            for entity in er.async_entries_for_device(entity_registry, device.id, include_disabled_entities=True):
                if entity.config_entry_id == entry.entry_id:
                    entity_registry.async_remove(entity.entity_id)
            device_registry.async_remove_device(device.id)
    gateway_device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, gateway.identity)},
        name=f"Heatmiser gateway {gateway.address}",
        manufacturer="Heatmiser Edge",
        model=model,
    )
    gateway.device_id = gateway_device.id
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS_ALL)

    async def poll():
        for store in gateway.stores.values():
            try:
                await store.async_update()
            except (OSError, asyncio.TimeoutError, ModbusError) as ex:
                _LOGGER.warning("Unable to update device %s on %s: %s", store._slave_id, gateway.address, ex)

    gateway.poll_task = hass.async_create_task(poll())

    @callback
    def schedule_poll(_now):
        if gateway.poll_task.done():
            gateway.poll_task = hass.async_create_task(poll())

    entry.async_on_unload(async_track_time_interval(hass, schedule_poll, timedelta(seconds=60)))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS_ALL)

    if unload_ok:
        gateway = hass.data[DOMAIN].pop(entry.entry_id)
        gateway.poll_task.cancel()
        try:
            await gateway.poll_task
        except asyncio.CancelledError:
            pass
    return unload_ok
