# Heatmiser Edge Modbus Integration for Home Assistant

## Overview

This custom Home Assistant integration enables control and monitoring of [Heatmiser Edge thermostats and timers](https://www.heatmiser.com/modbus-thermostat-series/) via Modbus TCP or serial Modbus RTU (RS-485). It supports temperature management, schedule editing, diagnostics, and more.

<!-- ha-marketplace:exclude-start -->

## Installation

[![Open your Home Assistant instance and open a repository inside the Home Assistant Marketplace.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=sftgunner&repository=heatmiseredge-integration&category=integration)

Then follow the steps in ["Configuration"](#configuration) below.

This method allows for installing updates directly through HomeAssistant.

<!-- ha-marketplace:exclude-end -->

## Configuration

Configuration is handled via the Home Assistant UI:

1. Go to **Settings > Devices & Services > Integrations**.
2. Click **Add Integration** and search for "Heatmiser Edge".
3. Choose **Modbus TCP** and enter the bridge hostname/IP address and port
   (usually `502`), or choose **Serial (RS-485)** and select a serial port.
   The serial connection uses Modbus RTU at 9600 baud, 8 data bits, no parity,
   and 1 stop bit. Configure the maximum attempts and communication timings
   as needed; the defaults are five total attempts, a 0.051 s request interval,
    a 0.1 s response timeout, and 0.05 s message spacing. These defaults also
    apply to existing entries; TCP entries previously had no request interval.
4. Select each attached device (Modbus ID 1–32) and enter its friendly name.
   Use one integration entry per gateway. Reconfigure the entry to change its
   connection settings or the selected devices. Deselecting a device removes
   its device and entities from the registry.

For [Connect AUX-2](https://support.nabucasa.com/hc/en-us/articles/40528804425245-Using-Connect-AUX-2-with-Modbus-devices),
Home Assistant 2026.9 or newer, an AUX-2 configured through ESPHome, and its
supported Waveshare USB TO RS485 (B) adapter are required. Wire the adapter to
the Heatmiser RS-485 bus, then select the AUX-2 **USB Serial Port** in the
serial connection step. Existing TCP entries continue to work and can be
reconfigured to use serial while retaining their existing device identities.

Existing per-device entries must be removed and recreated as a single gateway
entry; they are not migrated automatically. Removing entries may remove Home
Assistant registry customizations and affect automations, so back up your
configuration first and check entity IDs afterwards.

See [`custom_components/heatmiser_edge/config_flow.py`](custom_components/heatmiser_edge/config_flow.py) for details.

## Features

- **Thermostat & Timer Support**: Detects device type automatically.
- **Temperature Control**: Set target temperature, override, schedule, hold,
  away, and frost protection modes. Thermostat HVAC action shows heating when
  the relay is on, or idle/off according to the mode when it is off.
- **Schedule Editing**: Modify daily schedules and temperature setpoints.
- **Diagnostics**: The gateway counts this integration's Modbus API requests,
  completed responses, and errors since it loaded, and reports its configured
  connection type (Serial or TCP). Serial includes Modbus RTU over a socket.
  Each device reports its Modbus device ID, accessibility, and the times of its
  last API request and completed response. The gateway also exposes each
  downstream Modbus ID's last received message time and communication error count.
  The counters support graphs and long-term statistics. They reset when the
  integration reloads; the reset button also resets the error counters.
  Long-term totals accumulate across these resets.
  Each device also has a diagnostic **Ping** button that remains available
  when it is offline and reads its relay status register. Ping updates the
  communication diagnostics but does not refresh the device's cached values.
  Ping, code version and raw board temperature are hidden (not disabled) by
  default for newly registered entities; existing visibility choices are preserved.
  Exception responses count as responses and errors. Requests may be queued
  or retried by the shared connection, so counts and timestamps are not
  necessarily wire-level message counts or times.
- **Gateway communication**: Home Assistant shares and serializes the Modbus
  TCP or serial connection with other integrations using the same connection. Devices are
  polled sequentially approximately once a minute. A timed-out read or write
  is retried up to the configured total number of attempts before moving on.
  Each timed-out attempt increments the error counters; a subsequent success
  leaves the device accessible. Other errors are not retried. The request
  interval applies between attempts across this gateway. The response
  timeout and per-device message spacing are requested on the shared
  connection; another consumer may require a longer timeout, and reducing a
  timeout on an open shared connection takes effect on reconnection. A short
  timeout may cause errors for slow responses. A timed-out write may already
  have taken effect, so retrying it can repeat the command.
- **Keylock Configuration**: Set or clear keylock password.
- **Entity Types**: Climate, Number, Time, Button, Sensor, Binary Sensor, Switch, Select.

## Services

The integration provides the following services:

### Cached schedules

`heatmiser_edge.get_schedules` returns cached schedule registers and status for
a list of device registry IDs in `devices`. Devices must all be thermostats or
all timers. It does not read from the devices. Devices that have not yet been
read are returned with `type` and `registers` set to `null`; their type cannot
be checked until a read succeeds.

`heatmiser_edge.stage_schedules` accepts an `updates` list containing one entry
per selected device, each with `device`, `expected_mode`, and `changes`. Each
change contains a schedule `register`, its new `value`, and the cached
`expected` value. The integration validates all entries and checks for
conflicts before updating any cache values. A later poll writes staged changes
to the devices; failures remain queued for retry on the next poll. The queue is
in memory and is lost on integration unload or Home Assistant restart.

`heatmiser_edge.align_schedule_modes` immediately changes the `mode` of the
selected `devices` to a mode already used by one of them. It does not convert
or copy their daily schedules. If a device write fails, earlier device writes
may already have succeeded.

### Write Register
Write a single value to a specific register on a Heatmiser Edge device.

```yaml
service: heatmiser_edge.write_register
target:
  device:
    - device_id_here
data:
  register: 100  # Register address (50-217)
  value: 1      # Value to write (0-65535)
  refresh_values_after_writing: true  # Optional, defaults to false
```

### Write Register Range
Write multiple values to consecutive registers starting from a specific address.

```yaml
service: heatmiser_edge.write_register_range
target:
  device:
    - device_id_here
data:
  register: 100          # Starting register address (50-217)
  values: "1,2,3,4,5"   # Comma-separated values to write
  refresh_values_after_writing: true  # Optional, defaults to false
```

**Note**: Register writes are restricted to the schedule area (registers 50-217) for safety.

## Tools

Additional utilities are provided in the `tools/` directory:

- [`tools/backup_and_restore.py`](tools/backup_and_restore.py): Command-line tool to backup and restore all Modbus registers.
- [`tools/backup_and_restore_gui.py`](tools/backup_and_restore_gui.py): GUI tool for register backup/restore.
- [`tools/modbus_gui.py`](tools/modbus_gui.py): GUI tool to decode and display register files using built-in register maps.
- [`tools/rs485_monitor.py`](tools/rs485_monitor.py): Standalone, passive Modbus RTU monitor.

To run the monitor on a laptop with Python, Tkinter and pyserial installed:

```sh
python3 -m pip install pyserial
python3 tools/rs485_monitor.py /dev/cu.usbserial-XXXXX
```

Replace the example with the USB adapter's serial port, or enter the port in
the window. Click **Start** to monitor 9600 baud, 8N1 traffic. The monitor
does not transmit and writes a uniquely named `rs485-capture-*.log` file in
the current directory, with UTC timestamps and one byte per line. Stop the
capture before disconnecting the adapter.

The display decodes common read and write functions (01-06, 0F and 10), marks
requests red when no matching response is seen within 100 ms or before the
next request, and reports unparsed bytes. A capture ending before a response
or timeout is marked separately. The monitor assumes one master and that both
directions are visible; a function-05/06 response is identical to its request,
so a repeated request or local echo can be mistaken for a response. An absent
response does not prove the device failed to transmit: the monitor, wiring or
capture location may have missed it. The response time column measures from
the first captured request byte to the first captured response byte; it is
blank when no matching response is seen. USB buffering makes this unsuitable
for precise electrical timing measurements.

## Frontend interface (custom card)

Please see https://github.com/sftgunner/heatmiser-edge-frontend

## Example Devices

- [Waveshare RS485 TO POE ETH (B)](https://www.waveshare.com/wiki/RS485_TO_POE_ETH_(B)) is recommended for bridging MODBUS to Ethernet.

## Troubleshooting

- If you cannot connect, check wiring, serial port or IP address and port, and Modbus ID.
- For advanced diagnostics, use the backup/restore tools in the `tools/` folder.

## Development

- See [`custom_components/heatmiser_edge`](custom_components/heatmiser_edge) for source code.
- Issues and contributions: [GitHub Issue Tracker](https://github.com/sftgunner/heatmiseredge-integration/issues)

---

**Note:** This integration is under active development. Breaking changes may occur; backup your configuration
