"""Configuration flow for a Heatmiser Edge gateway."""
from __future__ import annotations

from homeassistant import config_entries
from homeassistant.helpers import config_validation as cv

try:
    import probatio as vol
except ImportError:
    import voluptuous as vol

from .const import DOMAIN


def gateway_id(host: str, port: int) -> str:
    return f"{host.strip().lower()}:{port}"


def devices_schema(devices: dict) -> vol.Schema:
    fields = {}
    for device_id in range(1, 32):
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

    def _duplicate(self, host, port, exclude=None):
        identity = gateway_id(host, port)
        return any(
            entry.entry_id != exclude
            and gateway_id(entry.data["host"], entry.data["port"]) == identity
            for entry in self._async_current_entries()
        )

    async def async_step_user(self, user_input=None):
        errors = {}
        if user_input is not None:
            host = user_input["host"].strip()
            if not host:
                errors["host"] = "invalid_host"
            elif self._duplicate(host, user_input["port"]):
                return self.async_abort(reason="already_configured")
            else:
                self._connection = {"host": host, "port": user_input["port"]}
                await self.async_set_unique_id(gateway_id(host, user_input["port"]))
                self._abort_if_unique_id_configured()
                return await self.async_step_devices()
        values = user_input or {"host": "", "port": 502}
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({
                vol.Required("host", default=values["host"]): cv.string,
                vol.Required("port", default=values["port"]): vol.All(cv.port, vol.Range(min=1)),
            }),
            errors=errors,
        )

    async def async_step_reconfigure(self, user_input=None):
        self._reconfigure_entry = self._get_reconfigure_entry()
        entry = self._reconfigure_entry
        errors = {}
        if "devices" not in entry.data:
            return self.async_abort(reason="legacy_entry")
        if user_input is not None:
            host = user_input["host"].strip()
            if not host:
                errors["host"] = "invalid_host"
            elif self._duplicate(host, user_input["port"], entry.entry_id):
                return self.async_abort(reason="already_configured")
            else:
                self._connection = {"host": host, "port": user_input["port"]}
                return await self.async_step_devices()
        values = user_input or entry.data
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema({
                vol.Required("host", default=values["host"]): cv.string,
                vol.Required("port", default=values["port"]): vol.All(cv.port, vol.Range(min=1)),
            }),
            errors=errors,
        )

    async def async_step_devices(self, user_input=None):
        entry = self._reconfigure_entry
        existing = entry.data["devices"] if entry else {}
        errors = {}
        if user_input is not None:
            devices = {}
            for device_id in range(1, 32):
                if user_input.get(f"device_{device_id}", False):
                    name = user_input.get(f"name_{device_id}", "").strip()
                    if not name:
                        errors[f"name_{device_id}"] = "name_required"
                    else:
                        previous = existing.get(str(device_id), {})
                        devices[str(device_id)] = {
                            "name": name,
                            "identity_host": previous.get(
                                "identity_host",
                                self._connection["host"] if self._connection["port"] == 502
                                else f"{self._connection['host']}:{self._connection['port']}",
                            ),
                        }
            if not errors:
                data = {**self._connection, "devices": devices}
                title = f"Heatmiser gateway ({data['host']}:{data['port']})"
                if self._duplicate(data["host"], data["port"], entry.entry_id if entry else None):
                    return self.async_abort(reason="already_configured")
                if entry:
                    return self.async_update_reload_and_abort(
                        entry, unique_id=gateway_id(data["host"], data["port"]), title=title, data=data
                    )
                return self.async_create_entry(title=title, data=data)
            existing = {
                str(i): {"name": user_input.get(f"name_{i}", "")}
                for i in range(1, 32) if user_input.get(f"device_{i}", False)
            }
        return self.async_show_form(step_id="devices", data_schema=devices_schema(existing), errors=errors)
