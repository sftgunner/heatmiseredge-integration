"""Configuration flow for a Heatmiser Edge gateway."""
from __future__ import annotations

import sys

from homeassistant import config_entries
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.selector import SerialPortSelector

try:
    import probatio as vol
except ImportError:
    import voluptuous as vol

from .const import (
    CONF_MAX_ATTEMPTS,
    CONF_MESSAGE_SPACING,
    CONF_REQUEST_INTERVAL,
    CONF_RESPONSE_TIMEOUT,
    DEFAULT_MAX_ATTEMPTS,
    DEFAULT_MESSAGE_SPACING,
    DEFAULT_REQUEST_INTERVAL,
    DEFAULT_RESPONSE_TIMEOUT,
    DOMAIN,
    MAX_DEVICE_ID,
    TYPE_SERIAL,
    TYPE_TCP,
)

TIMING_DEFAULTS = {
    CONF_MAX_ATTEMPTS: DEFAULT_MAX_ATTEMPTS,
    CONF_REQUEST_INTERVAL: DEFAULT_REQUEST_INTERVAL,
    CONF_RESPONSE_TIMEOUT: DEFAULT_RESPONSE_TIMEOUT,
    CONF_MESSAGE_SPACING: DEFAULT_MESSAGE_SPACING,
}


def gateway_id(host: str, port: int) -> str:
    return f"{host.strip().lower()}:{port}"


def connection_id(data: dict) -> str:
    if data.get("type", TYPE_TCP) == TYPE_SERIAL:
        return f"serial:{data['device']}"
    return gateway_id(data["host"], data["port"])


def connection_label(data: dict) -> str:
    if data.get("type", TYPE_TCP) == TYPE_SERIAL:
        return data["device"]
    return f"{data['host']}:{data['port']}"


def identity_host(data: dict) -> str:
    if data.get("type", TYPE_TCP) == TYPE_SERIAL:
        return connection_id(data)
    return data["host"] if data["port"] == 502 else connection_label(data)


def devices_schema(devices: dict) -> vol.Schema:
    fields = {}
    for device_id in range(1, MAX_DEVICE_ID + 1):
        device = devices.get(str(device_id))
        fields[vol.Required(f"device_{device_id}", default=device is not None)] = bool
        fields[vol.Optional(f"name_{device_id}", default=device["name"] if device else "")] = str
    return vol.Schema(fields)


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Configure a gateway and the devices attached to it."""

    VERSION = 1

    def __init__(self) -> None:
        self._connection = {}
        self._reconfigure_entry = None

    def _duplicate(self, data, exclude=None):
        identity = connection_id(data)
        return any(
            entry.entry_id != exclude
            and connection_id(entry.data) == identity
            for entry in self._async_current_entries()
        )

    async def async_step_user(self, user_input=None):
        return self.async_show_menu(step_id="user", menu_options=[TYPE_TCP, TYPE_SERIAL])

    async def async_step_reconfigure(self, user_input=None):
        self._reconfigure_entry = self._get_reconfigure_entry()
        if "devices" not in self._reconfigure_entry.data:
            return self.async_abort(reason="legacy_entry")
        return self.async_show_menu(step_id="reconfigure", menu_options=[TYPE_TCP, TYPE_SERIAL])

    async def async_step_tcp(self, user_input=None):
        return await self._async_step_connection(TYPE_TCP, user_input)

    async def async_step_serial(self, user_input=None):
        return await self._async_step_connection(TYPE_SERIAL, user_input)

    async def _async_step_connection(self, connection_type, user_input):
        entry = self._reconfigure_entry
        existing_settings = entry.data if entry else {}
        errors = {}
        if user_input is not None:
            settings = {
                key: user_input.get(key, existing_settings.get(key, default))
                for key, default in TIMING_DEFAULTS.items()
            }
            data = {"type": connection_type, **user_input, **settings}
            field = "device" if connection_type == TYPE_SERIAL else "host"
            data[field] = data[field].strip()
            if not data[field]:
                errors[field] = "invalid_device" if connection_type == TYPE_SERIAL else "invalid_host"
            elif self._duplicate(data, entry.entry_id if entry else None):
                return self.async_abort(reason="already_configured")
            else:
                self._connection = data
                if entry is None:
                    await self.async_set_unique_id(connection_id(data))
                    self._abort_if_unique_id_configured()
                return await self.async_step_devices()

        values = user_input or (
            entry.data if entry and entry.data.get("type", TYPE_TCP) == connection_type else {}
        )
        if connection_type == TYPE_SERIAL:
            device_field = (
                vol.Required("device", default=values["device"])
                if values.get("device") else vol.Required("device")
            )
            schema = {device_field: SerialPortSelector()}
        else:
            schema = {
                vol.Required("host", default=values.get("host", "")): cv.string,
                vol.Required("port", default=values.get("port", 502)): vol.All(cv.port, vol.Range(min=1)),
            }
        settings = {
            key: values.get(key, existing_settings.get(key, default))
            for key, default in TIMING_DEFAULTS.items()
        }
        schema.update({
            vol.Required(CONF_MAX_ATTEMPTS, default=settings[CONF_MAX_ATTEMPTS]):
                vol.All(int, vol.Range(min=1)),
            vol.Required(CONF_REQUEST_INTERVAL, default=settings[CONF_REQUEST_INTERVAL]):
                vol.All(vol.Coerce(float), vol.Range(min=0, max=sys.float_info.max)),
            vol.Required(CONF_RESPONSE_TIMEOUT, default=settings[CONF_RESPONSE_TIMEOUT]):
                vol.All(vol.Coerce(float), vol.Range(min=0, min_included=False, max=sys.float_info.max)),
            vol.Required(CONF_MESSAGE_SPACING, default=settings[CONF_MESSAGE_SPACING]):
                vol.All(vol.Coerce(float), vol.Range(min=0, max=sys.float_info.max)),
        })
        return self.async_show_form(
            step_id=connection_type,
            data_schema=vol.Schema(schema),
            errors=errors,
        )

    async def async_step_devices(self, user_input=None):
        entry = self._reconfigure_entry
        existing = entry.data["devices"] if entry else {}
        errors = {}
        if user_input is not None:
            devices = {}
            for device_id in range(1, MAX_DEVICE_ID + 1):
                if user_input.get(f"device_{device_id}", False):
                    name = user_input.get(f"name_{device_id}", "").strip()
                    if not name:
                        errors[f"name_{device_id}"] = "name_required"
                    else:
                        previous = existing.get(str(device_id), {})
                        devices[str(device_id)] = {
                            "name": name,
                            "identity_host": previous.get("identity_host", identity_host(self._connection)),
                        }
            if not errors:
                data = {**self._connection, "devices": devices}
                title = f"Heatmiser gateway ({connection_label(data)})"
                if self._duplicate(data, entry.entry_id if entry else None):
                    return self.async_abort(reason="already_configured")
                if entry:
                    return self.async_update_reload_and_abort(
                        entry, unique_id=connection_id(data), title=title, data=data
                    )
                return self.async_create_entry(title=title, data=data)
            existing = {
                str(i): {"name": user_input.get(f"name_{i}", "")}
                for i in range(1, MAX_DEVICE_ID + 1) if user_input.get(f"device_{i}", False)
            }
        return self.async_show_form(step_id="devices", data_schema=devices_schema(existing), errors=errors)
