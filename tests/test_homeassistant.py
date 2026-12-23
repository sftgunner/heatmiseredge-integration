"""Exercise gateway setup against a real Home Assistant runtime when available."""
import asyncio
import struct
import tempfile
import importlib.util
import time
from pathlib import Path
import unittest
from unittest.mock import patch

if importlib.util.find_spec("homeassistant") is not None:
    from homeassistant import bootstrap, loader
    from homeassistant.components.modbus import async_get_temporary_unit
    from homeassistant.components.modbus import connection as modbus_connection
    from homeassistant.core import HomeAssistant
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er
    from modbus_connection import ModbusExceptionError, ModbusTcpParams
    from modbus_connection.mock import MockModbusConnection
    from custom_components.heatmiser_edge import heatmiser_edge as edge
else:
    HomeAssistant = None


@unittest.skipIf(HomeAssistant is None, "Home Assistant is not installed")
class HomeAssistantTests(unittest.IsolatedAsyncioTestCase):
    async def test_gateway_times_out_silent_device_after_100ms(self):
        requested = asyncio.Event()
        request_at = None
        clients = []

        async def serve(reader, writer):
            nonlocal request_at
            clients.append(writer)
            try:
                header = await reader.readexactly(7)
                length = struct.unpack(">HHHB", header)[2]
                await reader.readexactly(length - 1)
                request_at = time.monotonic()
                requested.set()
                await reader.read()
            except asyncio.IncompleteReadError:
                pass
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        try:
            port = server.sockets[0].getsockname()[1]
            with tempfile.TemporaryDirectory(prefix="heatmiser-ha-test-") as directory:
                custom = Path(directory) / "custom_components"
                custom.mkdir()
                (custom / "heatmiser_edge").symlink_to(
                    Path(__file__).resolve().parents[1] / "custom_components" / "heatmiser_edge"
                )
                hass = HomeAssistant(directory)
                hass.config.skip_pip = True
                loader.async_setup(hass)
                try:
                    self.assertIsNotNone(await bootstrap.async_from_config_dict({}, hass))
                    await hass.async_start()
                    flow = await hass.config_entries.flow.async_init(
                        "heatmiser_edge", context={"source": "user"}
                    )
                    flow = await hass.config_entries.flow.async_configure(
                        flow["flow_id"], {"next_step_id": "tcp"}
                    )
                    flow = await hass.config_entries.flow.async_configure(
                        flow["flow_id"], {"host": "127.0.0.1", "port": port, "max_attempts": 1}
                    )
                    result = await hass.config_entries.flow.async_configure(
                        flow["flow_id"], {"device_1": True, "name_1": "Silent"}
                    )
                    self.assertEqual(result["type"], "create_entry")
                    await asyncio.wait_for(requested.wait(), 1)
                    entry = hass.config_entries.async_entries("heatmiser_edge")[0]
                    store = hass.data["heatmiser_edge"][entry.entry_id].stores[1]
                    async with asyncio.timeout(1):
                        while store.errors == 0:
                            await asyncio.sleep(0.005)
                    elapsed = time.monotonic() - request_at
                    self.assertGreaterEqual(elapsed, 0.075)
                    self.assertLess(elapsed, 0.8)
                    self.assertFalse(store.accessible)
                finally:
                    await hass.async_stop(force=True)
        finally:
            for writer in clients:
                writer.close()
            server.close()
            await server.wait_closed()

    async def test_real_shared_backend_over_tcp(self):
        connections = []
        requests = []

        async def serve(reader, writer):
            connections.append(writer)
            try:
                while True:
                    header = await reader.readexactly(7)
                    transaction, protocol, length, unit_id = struct.unpack(">HHHB", header)
                    payload = await reader.readexactly(length - 1)
                    function, address, count = struct.unpack(">BHH", payload)
                    self.assertEqual(function, 3)
                    requests.append(unit_id)
                    values = [0] * count
                    if address == 0:
                        values[2] = 200
                    body = bytes([3, count * 2]) + struct.pack(f">{count}H", *values)
                    writer.write(struct.pack(">HHHB", transaction, protocol, len(body) + 1, unit_id) + body)
                    await writer.drain()
            except asyncio.IncompleteReadError:
                pass
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        try:
            port = server.sockets[0].getsockname()[1]
            with tempfile.TemporaryDirectory(prefix="heatmiser-ha-test-") as directory:
                hass = HomeAssistant(directory)
                params = ModbusTcpParams(host="127.0.0.1", port=port)
                try:
                    async with async_get_temporary_unit(hass, params, 1) as first:
                        async with async_get_temporary_unit(hass, params, 2) as second:
                            gateway = edge.Gateway("127.0.0.1", port, "test")
                            stores = [
                                edge.heatmiser_edge_register_store(gateway, unit, device_id, "Test", "test")
                                for device_id, unit in ((1, first), (2, second))
                            ]
                            for store in stores:
                                store.time_of_next_update = time.localtime(time.time() + 3600)
                            await asyncio.gather(*(store.async_update() for store in stores))
                            self.assertEqual(len(connections), 1)
                            self.assertEqual(requests.count(1), 22)
                            self.assertEqual(requests.count(2), 22)
                            self.assertEqual((gateway.sent, gateway.received, gateway.errors), (44, 44, 0))
                            self.assertTrue(all(store.accessible for store in stores))
                finally:
                    await hass.async_stop(force=True)
        finally:
            server.close()
            await server.wait_closed()

    async def test_gateway_flow_recovery_services_and_reconfiguration(self):
        with tempfile.TemporaryDirectory(prefix="heatmiser-ha-test-") as directory:
            custom = Path(directory) / "custom_components"
            custom.mkdir()
            (custom / "heatmiser_edge").symlink_to(
                Path(__file__).resolve().parents[1] / "custom_components" / "heatmiser_edge"
            )
            hass = HomeAssistant(directory)
            hass.config.skip_pip = True
            loader.async_setup(hass)
            connection = MockModbusConnection()
            connection.for_unit(1).holding[2] = 200
            connection.for_unit(2).fail_requests(ModbusExceptionError(2))
            with patch.object(modbus_connection, "ModbusConnection", return_value=connection) as factory:
                try:
                    self.assertIsNotNone(await bootstrap.async_from_config_dict({}, hass))
                    await hass.async_start()
                    flow = await hass.config_entries.flow.async_init(
                        "heatmiser_edge", context={"source": "user"}
                    )
                    flow = await hass.config_entries.flow.async_configure(
                        flow["flow_id"], {"next_step_id": "tcp"}
                    )
                    flow = await hass.config_entries.flow.async_configure(
                        flow["flow_id"], {
                            "host": "test-gateway", "port": 502, "max_attempts": 3,
                            "request_interval": 0.002, "response_timeout": 0.2,
                            "message_spacing": 0.03,
                        }
                    )
                    self.assertEqual(len(flow["data_schema"].schema), 64)
                    result = await hass.config_entries.flow.async_configure(
                        flow["flow_id"],
                        {"device_1": True, "name_1": "Online", "device_2": True, "name_2": "Offline"},
                    )
                    self.assertEqual(result["type"], "create_entry")
                    await hass.async_block_till_done(wait_background_tasks=True)
                    entry = hass.config_entries.async_entries("heatmiser_edge")[0]
                    self.assertEqual(entry.state.value, "loaded")
                    self.assertEqual(connection.for_unit(1).required_timeout, 0.2)
                    self.assertEqual(connection.for_unit(2).required_timeout, 0.2)
                    self.assertEqual(connection.for_unit(1).message_spacing, 0.03)
                    self.assertEqual(connection.for_unit(2).message_spacing, 0.03)
                    registry = dr.async_get(hass)
                    devices = dr.async_entries_for_config_entry(registry, entry.entry_id)
                    self.assertEqual(len(devices), 3)
                    gateway_device = next(device for device in devices if device.via_device_id is None)
                    self.assertTrue(all(device.via_device_id == gateway_device.id for device in devices if device != gateway_device))
                    self.assertEqual(hass.states.get("binary_sensor.online_accessible").state, "on")
                    self.assertEqual(hass.states.get("binary_sensor.offline_accessible").state, "off")
                    self.assertEqual(hass.states.get("sensor.online_device_id").state, "1")
                    self.assertEqual(hass.states.get("sensor.offline_device_id").state, "2")
                    self.assertEqual(len(hass.states.async_all("climate")), 1)
                    registry_entities = er.async_get(hass)
                    online = next(device for device in devices if device.name == "Online")
                    online_entities = er.async_entries_for_device(registry_entities, online.id)
                    for suffix in ("last_sent", "last_received"):
                        entity = next(entity for entity in online_entities if entity.unique_id.endswith(suffix))
                        state = hass.states.get(entity.entity_id)
                        self.assertEqual(state.attributes["device_class"], "timestamp")
                        self.assertNotIn(state.state, ("unknown", "unavailable"))
                    gateway = hass.data["heatmiser_edge"][entry.entry_id]
                    self.assertEqual(gateway.max_attempts, 3)
                    self.assertEqual(gateway.request_interval, 0.002)
                    gateway_entities = er.async_entries_for_device(registry_entities, gateway_device.id)
                    self.assertEqual(
                        {entity.unique_id for entity in gateway_entities},
                        {
                            f"{gateway.identity}_sent",
                            f"{gateway.identity}_received",
                            f"{gateway.identity}_errors",
                            f"{gateway.identity}_connection_type",
                            f"{gateway.identity}_reset_errors",
                            f"{gateway.identity}_modbus_1_last_received",
                            f"{gateway.identity}_modbus_2_last_received",
                            f"{gateway.identity}_modbus_1_errors",
                            f"{gateway.identity}_modbus_2_errors",
                        },
                    )
                    for device_id in (1, 2):
                        entity = next(
                            entity for entity in gateway_entities
                            if entity.unique_id.endswith(f"_modbus_{device_id}_last_received")
                        )
                        state = hass.states.get(entity.entity_id)
                        self.assertEqual(state.attributes["device_class"], "timestamp")
                        self.assertNotIn(state.state, ("unknown", "unavailable"))

                    error_entities = {
                        device_id: next(
                            entity for entity in gateway_entities
                            if entity.unique_id == f"{gateway.identity}_modbus_{device_id}_errors"
                        )
                        for device_id in (1, 2)
                    }
                    self.assertEqual(hass.states.get(error_entities[1].entity_id).state, "0")
                    self.assertEqual(hass.states.get(error_entities[2].entity_id).state, "1")
                    with self.assertRaises(ModbusExceptionError):
                        await gateway.stores[2].write_register(50, 7, False)
                    await hass.async_block_till_done(wait_background_tasks=True)
                    self.assertEqual(hass.states.get(error_entities[1].entity_id).state, "0")
                    self.assertEqual(hass.states.get(error_entities[2].entity_id).state, "2")
                    total_errors = next(
                        entity for entity in gateway_entities if entity.unique_id == f"{gateway.identity}_errors"
                    )
                    self.assertEqual(hass.states.get(total_errors.entity_id).state, "2")

                    target = next(device for device in devices if device.name == "Offline")
                    ping = next(
                        entity for entity in er.async_entries_for_device(registry_entities, target.id)
                        if entity.unique_id == f"{gateway.stores[2].device_identifier}_ping"
                    )
                    self.assertEqual(ping.entity_category.value, "diagnostic")
                    self.assertNotEqual(hass.states.get(ping.entity_id).state, "unavailable")
                    with self.assertRaises(HomeAssistantError):
                        await hass.services.async_call(
                            "button", "press", {"entity_id": ping.entity_id}, blocking=True
                        )
                    self.assertNotEqual(hass.states.get(ping.entity_id).state, "unavailable")
                    self.assertEqual(gateway.stores[2].errors, 3)

                    connection.for_unit(2).fail_requests(None)
                    await hass.services.async_call(
                        "button", "press", {"entity_id": ping.entity_id}, blocking=True
                    )
                    await hass.async_block_till_done(wait_background_tasks=True)
                    self.assertEqual(hass.states.get("binary_sensor.offline_accessible").state, "on")
                    self.assertIsNone(gateway.stores[2].device_type)
                    await gateway.stores[2].async_update()
                    await hass.async_block_till_done(wait_background_tasks=True)
                    self.assertEqual(hass.states.get("binary_sensor.offline_accessible").state, "on")
                    self.assertEqual(hass.states.get(error_entities[2].entity_id).state, "3")
                    self.assertEqual(len(hass.states.async_all("climate")), 1)
                    self.assertEqual(len(hass.states.async_all("switch")), 1)
                    await hass.services.async_call(
                        "heatmiser_edge", "write_register",
                        {"device": [target.id], "register": 50, "value": 7},
                        blocking=True,
                    )
                    self.assertEqual(connection.for_unit(2).holding[50], 7)

                    async with async_get_temporary_unit(hass, ModbusTcpParams(host="test-gateway", port=502), 3) as other_unit:
                        self.assertEqual(await other_unit.read_holding_registers(0, 1), [0])
                        self.assertEqual(factory.call_count, 1)
                        flow = await hass.config_entries.flow.async_init(
                            "heatmiser_edge", context={"source": "reconfigure", "entry_id": entry.entry_id}
                        )
                        flow = await hass.config_entries.flow.async_configure(
                            flow["flow_id"], {"next_step_id": "tcp"}
                        )
                        flow = await hass.config_entries.flow.async_configure(
                            flow["flow_id"], {"host": "test-gateway", "port": 502}
                        )
                        result = await hass.config_entries.flow.async_configure(
                            flow["flow_id"], {"device_1": True, "name_1": "Online", "device_2": False}
                        )
                        self.assertEqual(result["type"], "abort")
                        await hass.async_block_till_done(wait_background_tasks=True)
                        self.assertEqual(len(dr.async_entries_for_config_entry(registry, entry.entry_id)), 2)
                        self.assertIsNone(hass.states.get("binary_sensor.offline_accessible"))
                        self.assertIsNone(hass.states.get(error_entities[2].entity_id))
                        self.assertIsNone(registry_entities.async_get(error_entities[2].entity_id))
                        self.assertIsNone(connection.for_unit(2).required_timeout)
                        self.assertEqual(connection.for_unit(2).message_spacing, 0)
                        self.assertEqual(factory.call_count, 1)
                        self.assertTrue(await hass.config_entries.async_unload(entry.entry_id))
                        self.assertIsNone(connection.for_unit(1).required_timeout)
                        self.assertEqual(connection.for_unit(1).message_spacing, 0)
                        self.assertEqual(await other_unit.read_holding_registers(0, 1), [0])
                        self.assertEqual(len(modbus_connection.async_get_connection_info(hass)), 1)
                    self.assertEqual(modbus_connection.async_get_connection_info(hass), [])
                finally:
                    await hass.async_stop(force=True)
