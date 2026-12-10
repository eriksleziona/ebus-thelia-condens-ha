# eBUS Thelia Condens Home Assistant Bridge

A read-only eBUS bridge for Saunier Duval Thelia Condens boilers. It reads boiler and MiPro traffic through a serial eBUS adapter, decodes supported telegrams, and publishes sensor values to Home Assistant over MQTT.

## Contents

- [Features and data sources](#features-and-data-sources)
- [Install and run](#install-and-run)
- [Configure the bridge](#configure-the-bridge)
- [MQTT and Home Assistant](#mqtt-and-home-assistant)
- [Gas statistics and bill estimate](#gas-statistics-and-bill-estimate)
- [Example Lovelace dashboard](#example-lovelace-dashboard)
- [Diagnostics and troubleshooting](#diagnostics-and-troubleshooting)
- [Repository layout and tests](#repository-layout-and-tests)

## Features and data sources

The long-running Home Assistant bridge is `main_service.py`. It supports:

| Data | Source and behavior |
| --- | --- |
| Boiler temperatures, pressure, operating state, pump, flame, and heating/DHW flags | Passive eBUS traffic plus active `B511/00`, `B511/01`, and `B511/02` reads |
| Room temperature | Boiler/controller `B509` traffic; its reading can differ from the value shown by MiPro |
| Burner modulation demand | Valid `B511/02` data or a valid BAI00 `B509` D.2E00 telegram |
| Fan speed and BAI00 diagnostics | Decoded when the relevant `B509` telegrams are present on the bus |
| Burner starts and runtime | Calculated from flame-state changes and stored locally across bridge restarts |
| MiPro fuel statistics | `B516` replies, when supported by the boiler firmware |
| MiPro zone 1 temperature and humidity | Experimental, read-only `B524` probes; see [known device limitations](#known-device-limitations) |

Supported passive BAI00 diagnostics include primary-circuit flow (`d.29`), heating-pump PWM (`d.15`), diverter-valve position (`d.35`), ionisation signal (`d.44`), and target fan speed (`d.33`). These values are not actively polled by the current service; they appear only if matching traffic is seen on the bus. Actual fan speed (`d.34`) is also decoded when present.

### Gas counter retention

The bridge publishes `boiler.gas_consumption*` MQTT states as retained values. It also saves persistent B516 sensor values in `config/runtime_state.json`. This gives Home Assistant the last known counters after an HA restart and lets the bridge republish them after an RPi/bridge restart. A newly deployed version must first receive a valid B516 reply to seed counters that were not present in the old runtime-state file.

Software-calculated daily use is derived from changes in B516 lifetime totals. The statistics cycle runs about once per day, so the value is approximately the previous 24 hours and is assigned to the date of the new snapshot. The first valid lifetime snapshot establishes a baseline and does not produce a daily delta.

## Install and run

### Requirements

- Python 3.9 or newer
- A serial eBUS adapter and access to its serial device
- An MQTT broker for Home Assistant publishing
- `paho-mqtt` for the MQTT bridge

Install the project dependencies in the same Python environment that will run the service:

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
pip install paho-mqtt
```

On Windows, activate the environment with:

```powershell
.\.venv\Scripts\Activate.ps1
```

The `pyproject.toml` dependencies install `pyserial` and PyYAML. `paho-mqtt` is currently separate from the project dependencies, so install it explicitly for `main_service.py`. A virtual environment is recommended; on a Raspberry Pi without one, make sure these packages are installed for the exact Python interpreter used by the service.

### Run the Home Assistant bridge

From the repository root, after configuring the constants described below:

```bash
python main_service.py
```

The service reads passive bus traffic, publishes sensor updates every few seconds, polls status/temperature/setpoints as needed, and reconnects after prolonged serial silence. B516 statistics are requested in a paced, read-only cycle about once every 24 hours. The path `config/runtime_state.json` is relative to the working directory, so run the service with the repository root as its working directory.

### Other entry points

The simpler YAML-configured parser/logger is separate from the MQTT bridge:

```bash
python main.py
```

Raw traffic capture and reverse-engineering examples:

```bash
python tools/capture.py -m monitor
python tools/capture.py -m telegrams -c 50
python tools/capture.py -m raw -d 120 -o cap.bin
```

If installed in editable mode, the console script `ebus-capture` provides the same capture tool.

## Configure the bridge

`main_service.py` currently uses module-level constants rather than `config/config.yaml`. Review these before running it:

| Constant | Purpose |
| --- | --- |
| `MQTT_BROKER`, `MQTT_PORT`, `MQTT_USER`, `MQTT_PASS` | MQTT connection |
| `SERIAL_PORT` | eBUS adapter device; defaults to `/dev/ttyAMA0` |
| `RUNTIME_STATE_FILE` | Local persistent runtime state; defaults to `config/runtime_state.json` |
| Polling and reconnect interval constants | Timing for status, B524, B516, and recovery behavior |

The active eBUS poll uses source address `0x31`; the boiler is at destination `0x08`. `config/config.yaml` is used by `main.py`, not by the long-running MQTT bridge.

An optional adapter reset hook can run an external command after repeated idle disconnects. Configure it with these environment variables:

- `EBUS_ADAPTER_RESET_COMMAND`
- `EBUS_ADAPTER_RESET_AFTER_IDLE_DISCONNECTS`
- `EBUS_ADAPTER_RESET_COOLDOWN_SECONDS`
- `EBUS_ADAPTER_RESET_SETTLE_SECONDS`
- `EBUS_ADAPTER_RESET_TIMEOUT_SECONDS`

Example:

```bash
export EBUS_ADAPTER_RESET_COMMAND="/usr/local/bin/reset-ebus-adapter"
export EBUS_ADAPTER_RESET_AFTER_IDLE_DISCONNECTS=2
python main_service.py
```

The reset command runs through `/bin/sh -lc`.

## MQTT and Home Assistant

The bridge publishes:

- Home Assistant MQTT discovery under `homeassistant/...`
- Sensor states under `ebus/thelia/<sensor_key>`
- Bridge availability at `ebus/thelia/status`
- A heartbeat at `ebus/thelia/bridge_heartbeat`

Discovery and bridge availability are retained. Sensor states are retained for gas-consumption entities; other sensor states are refreshed by the running bridge and may be unavailable until the next update after an HA restart.

## Gas statistics and bill estimate

### B516 counters

When the boiler supports B516 statistics, the bridge requests total, heating, and DHW consumption for:

- Lifetime totals and the current day
- The current and previous 11 calendar months
- The current and previous calendar years

The 48-query statistics cycle is paced at roughly one request every two seconds and refreshed about once per day. Unsupported or malformed replies are ignored, so these entities appear only after valid replies from the device.

### Editable bill estimate in Home Assistant

The gas cost calculation lives in Home Assistant, not in the RPi bridge. The example package is [`home_assistant/packages/gas_bill_estimate.yaml`](home_assistant/packages/gas_bill_estimate.yaml). Copy **only this file** to `<HA config>/packages/gas_bill_estimate.yaml`. Do not copy the whole repository `home_assistant/packages` tree into the HA packages directory: it also contains a Lovelace dashboard export, which is not an HA configuration package.

If packages are not enabled, add this under the existing `homeassistant:` section in `configuration.yaml` (do not create a duplicate `homeassistant:` key):

```yaml
homeassistant:
  packages: !include_dir_named packages
```

Check the HA configuration and restart Home Assistant. On first setup, set the package's number helpers to the values from the supplied invoice. Enter the rates net of VAT:

| HA helper | Invoice item | Initial value |
| --- | --- | ---: |
| `input_number.gas_subscription_net_monthly` | Subscription fee, monthly | `10.02 PLN` |
| `input_number.gas_distribution_fixed_net_monthly` | Fixed distribution fee, monthly | `37.82 PLN` |
| `input_number.gas_fuel_net_per_kwh` | Gas fuel, per kWh | `0.19729 PLN/kWh` |
| `input_number.gas_distribution_variable_net_per_kwh` | Variable distribution, per kWh | `0.06087 PLN/kWh` |
| `input_number.gas_vat_percent` | VAT | `23%` |

The helpers keep their last values after HA restarts and can be changed in Home Assistant when tariff rates change. The estimate sensor is `sensor.gas_bill_estimate_this_month`. It reads `sensor.thelia_boiler_gas_consumption_this_month_kwh`, includes one full month of fixed charges, rounds the variable invoice lines to cents, and then applies VAT. At `2193 kWh`, the example rates calculate to `755.21 PLN` gross, matching the invoice.

The B516 source is already in kWh, so the invoice's `11.480 kWh/m³` conversion factor is not applied again. The estimate follows a calendar month; the meter-reading period on the supplied invoice runs from the 2nd to the 1st, so dates may not align exactly. If HA has assigned a different entity ID to the B516 monthly sensor, update its references in the package file.

## Example Lovelace dashboard

The repository includes a raw Lovelace dashboard export at `home_assistant/packages/dashboard/ogrzewanie/dashboard_v1.yaml`. Import it as a dashboard configuration in Home Assistant; it is not an HA package. It uses Mushroom cards and ApexCharts Card, which must be installed in the frontend (for example through HACS).

The dashboard references specific entity IDs and a fixed monthly chart range from January 2025 through December 2026. Adjust those IDs to match your HA entity registry and extend the chart's month list as time advances. The gas-cost estimate is available as a separate entity and is not currently included in this dashboard example.

## Diagnostics and troubleshooting

If the bridge runs as the `ebus-bridge` systemd service, follow its logs with:

```bash
sudo journalctl -u ebus-bridge -f
```

For B524 polling and responses:

```bash
sudo journalctl -u ebus-bridge --since "30 minutes ago" --no-pager | grep -E "MiPro B524|B524 room-controller response"
```

To capture raw traffic, stop the bridge first so the capture tool is the only process using the serial port, then run `python tools/capture.py -m monitor` or `python tools/capture.py -m raw -d 120 -o cap.bin`.

### Known device limitations

- B524 room-temperature query: `020003000F00`; zone 1 humidity query: `020003002800`. The bridge cycles these read-only queries across candidate destinations `0x15` and `0x10`. On the currently tested MiPro installation, all four probes returned `ack=255` with no payload, so the B524 room-temperature and humidity entities have no values. Support depends on the exact controller model and firmware.
- Active reads for BAI00 diagnostic registers were not answered by the tested boiler. The parser can still decode `d.29`, `d.15`, `d.35`, `d.44`, and `d.33` when those telegrams occur passively.
- The tested boiler's `B511/02` modulation byte stayed at `20%`; active BAI00 modulation reads did not provide a valid value. Treat modulation as unverified on this installation until the raw response changes or another valid source appears.
- The boiler's B509 room-temperature reading was `20°C` while the MiPro display showed `21°C`; the values may differ because they come from different sources.
- B516 counters depend on boiler firmware support. After installing the persistence change, the bridge needs valid B516 replies once to populate the new local snapshot.
- Main bridge settings are hard-coded in `main_service.py`; only adapter-reset settings are read from environment variables.
- `config/config.yaml` has database and MQTT sections for the simple reader, but the main bridge does not currently load those sections. Its database integration is not wired into the runtime.

## Repository layout and tests

- `ebus_core/` — serial connection, telegram framing, query handling, and CRC support.
- `thelia/` — message definitions, parser/aggregator, MQTT discovery and publishing, and adapter reset support.
- `home_assistant/packages/` — the editable gas-bill HA package and example dashboard export.
- `config/` — simple-reader configuration and the runtime-state file created by the bridge.
- `tools/` — raw traffic capture utility.
- `tests/` — automated tests plus manual capture/debug scripts.
- `services/` — placeholder modules; `main_service.py` is the primary MQTT bridge runtime.

Run the automated tests with:

```bash
python -m pytest -q tests
```

GitHub Actions currently runs Pylint on `ebus_core`, `thelia`, and `main_service.py`; it does not validate the Home Assistant YAML package or dashboard.

## License

MIT. See [`LICENSE`](LICENSE).
