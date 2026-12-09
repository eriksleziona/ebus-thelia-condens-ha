"""
Thelia boiler parser and sensor aggregator.
"""

import logging
import json
import math
import struct
from typing import Dict, Any, Optional, List, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from ebus_core.telegram import EbusTelegram
from .messages import MessageDefinition, get_message_definition

EBUS_ADDRESSES = {
    0x00: "broadcast_0",
    0x08: "boiler",
    0x10: "mipro",
    0x15: "room_unit",
    0xFE: "broadcast",
}

ROOM_CONTROLLER_ADDR = 0x15
MIPRO_CONTROLLER_ADDR = 0x10
MIPRO_B524_TARGET_ADDRS = (ROOM_CONTROLLER_ADDR, MIPRO_CONTROLLER_ADDR)
MIPRO_ROOM_TEMP_B524_QUERY = bytes.fromhex("020003000F00")
MIPRO_ROOM_HUMIDITY_B524_QUERY = bytes.fromhex("020003002800")
MIPRO_B524_QUERIES = {
    MIPRO_ROOM_TEMP_B524_QUERY: {
        "name": "mipro_room_temperature_b524",
        "label": "MiPro zone 1 room temperature",
        "sensor_key": "mipro.room_temperature_b524",
        "min": -20.0,
        "max": 60.0,
        "unit": "°C",
        "description": "MiPro zone 1 room temperature (B524)",
    },
    MIPRO_ROOM_HUMIDITY_B524_QUERY: {
        "name": "mipro_room_humidity_b524",
        "label": "MiPro zone 1 room humidity",
        "sensor_key": "mipro.room_humidity",
        "min": 0.0,
        "max": 100.0,
        "unit": "%",
        "description": "MiPro zone 1 relative humidity (B524)",
    },
}

# Read-only BAI00 diagnostic registers. Keep each request separate and poll
# them slowly: some boiler/controller combinations reject B509 master reads.
B509_DIAGNOSTIC_REGISTERS = (
    {
        "query": bytes([0x0D, 0xFB, 0x00]),
        "name": "primary_circuit_flow_rate",
        "label": "d.29 primary circuit flow rate",
    },
    {
        "query": bytes([0x0D, 0x73, 0x00]),
        "name": "heating_pump_pwm",
        "label": "d.15 heating pump PWM",
    },
    {
        "query": bytes([0x0D, 0x54, 0x00]),
        "name": "diverter_valve_position",
        "label": "d.35 diverter valve position",
    },
    {
        "query": bytes([0x0D, 0xA4, 0x00]),
        "name": "ionisation_signal_level",
        "label": "d.44 ionisation signal level",
    },
    {
        "query": bytes([0x0D, 0x24, 0x00]),
        "name": "fan_target_speed",
        "label": "d.33 target fan speed",
    },
)
B509_DIAGNOSTIC_BY_QUERY = {item["query"]: item for item in B509_DIAGNOSTIC_REGISTERS}
B509_DIAGNOSTIC_BY_NAME = {item["name"]: item for item in B509_DIAGNOSTIC_REGISTERS}


def decode_b509_diagnostic(name: str, response: bytes):
    """Decode a supported BAI00 diagnostic register, returning None if invalid."""
    if not response:
        return None

    if name == "primary_circuit_flow_rate":
        if len(response) < 2:
            return None
        raw = int.from_bytes(response[:2], "little")
        value = raw / 100.0  # ebusd uin100; the BAI00 register is in m³/h.
        return value if raw != 0xFFFF and value <= 20.0 else None

    if name == "heating_pump_pwm":
        value = response[0]
        return value if value <= 100 else None

    if name == "diverter_valve_position":
        value = response[0]
        return value if value <= 100 else None

    if name == "ionisation_signal_level":
        if len(response) < 2:
            return None
        raw = int.from_bytes(response[:2], "little", signed=True)
        value = raw / 10.0
        return value if 0.0 <= value <= 200.0 else None

    if name == "fan_target_speed":
        if len(response) < 2:
            return None
        value = int.from_bytes(response[:2], "little")
        return value if value <= 12000 else None

    return None


def get_device_name(addr: int) -> str:
    return EBUS_ADDRESSES.get(addr, f"device_{addr:02X}")


@dataclass
class ParsedMessage:
    name: str
    timestamp: datetime
    source: int
    destination: int
    source_name: str
    dest_name: str
    command: tuple
    query_data: Dict[str, Any] = field(default_factory=dict)
    response_data: Dict[str, Any] = field(default_factory=dict)
    units: Dict[str, str] = field(default_factory=dict)
    raw_telegram: Optional[EbusTelegram] = None

    def __repr__(self) -> str:
        parts = []
        all_data = {**self.query_data, **self.response_data}
        for k, v in all_data.items():
            if v is None:
                continue
            unit = self.units.get(k, "")
            if isinstance(v, float):
                parts.append(f"{k}={v:.1f}{unit}")
            elif isinstance(v, bool):
                parts.append(f"{k}={'ON' if v else 'OFF'}")
            else:
                parts.append(f"{k}={v}{unit}")
        direction = f"{self.source_name}â†’{self.dest_name}"
        return f"{self.name} [{direction}]: {', '.join(parts)}"

    def get(self, key: str, default=None) -> Any:
        if key in self.response_data and self.response_data[key] is not None:
            return self.response_data[key]
        return self.query_data.get(key, default)


class TheliaParser:
    def __init__(self):
        self.logger = logging.getLogger(self.__class__.__name__)
        self._callbacks: List[Callable[[ParsedMessage], None]] = []
        self.stats = {"total": 0, "parsed": 0, "unknown": 0}

    def register_callback(self, callback: Callable[[ParsedMessage], None]) -> None:
        self._callbacks.append(callback)

    def _notify(self, message: ParsedMessage) -> None:
        for cb in self._callbacks:
            try:
                cb(message)
            except Exception as e:
                self.logger.error(f"Callback error: {e}")

    def parse(self, telegram: EbusTelegram) -> ParsedMessage:
        self.stats["total"] += 1
        ts = datetime.fromtimestamp(telegram.timestamp)

        source_name = get_device_name(telegram.source)
        dest_name = get_device_name(telegram.destination)

        msg_def = get_message_definition(telegram.primary_command, telegram.secondary_command)

        # B516 is polymorphic: the 0xFE broadcast carries date/time, while a
        # unicast request to the boiler with data[0] == 0x10 asks for energy
        # statistics. The message table's B516 entry represents the broadcast,
        # so select the statistics variant from the telegram header/payload.
        if (
            telegram.primary_command == 0xB5
            and telegram.secondary_command == 0x16
            and telegram.destination == 0x08
            and telegram.data[:1] == b"\x10"
        ):
            msg_def = MessageDefinition(
                name="energy_statistics",
                primary_command=0xB5,
                secondary_command=0x16,
                description="Historical energy and fuel consumption statistics",
            )

        # BAI00 exposes a modulation demand through B509 register 0D2E00.
        if (
            telegram.primary_command == 0xB5
            and telegram.secondary_command == 0x09
            and telegram.data == b"\x0D\x2E\x00"
        ):
            msg_def = MessageDefinition(
                name="burner_modulation",
                primary_command=0xB5,
                secondary_command=0x09,
                description="Boiler modulation register 0D2E00",
            )

        # BAI00 d.34 is the actual fan speed, in rpm.
        if (
            telegram.primary_command == 0xB5
            and telegram.secondary_command == 0x09
            and telegram.data == b"\x0D\x83\x00"
        ):
            msg_def = MessageDefinition(
                name="burner_fan_speed",
                primary_command=0xB5,
                secondary_command=0x09,
                description="Boiler fan actual speed register d.34",
            )

        # Additional BAI00 diagnostics identified from the d-register map.
        if (
            telegram.primary_command == 0xB5
            and telegram.secondary_command == 0x09
            and telegram.data in B509_DIAGNOSTIC_BY_QUERY
        ):
            register = B509_DIAGNOSTIC_BY_QUERY[telegram.data]
            msg_def = MessageDefinition(
                name=register["name"],
                primary_command=0xB5,
                secondary_command=0x09,
                description=f"Boiler {register['label']} register",
            )

        # B524 zone measurements are read from the MiPro room-controller
        # address. Their response echoes the final four request bytes and then
        # carries the value as an EXP (little-endian float).
        if (
            telegram.primary_command == 0xB5
            and telegram.secondary_command == 0x24
            and telegram.destination in MIPRO_B524_TARGET_ADDRS
            and telegram.data in MIPRO_B524_QUERIES
        ):
            register = MIPRO_B524_QUERIES[telegram.data]
            msg_def = MessageDefinition(
                name=register["name"],
                primary_command=0xB5,
                secondary_command=0x24,
                description=register["label"],
            )

        if not msg_def:
            self.stats["unknown"] += 1
            raw_resp = telegram.response_data.hex() if telegram.response_data else ""
            msg = ParsedMessage(
                name="unknown",
                timestamp=ts,
                source=telegram.source,
                destination=telegram.destination,
                source_name=source_name,
                dest_name=dest_name,
                command=telegram.command,
                query_data={"raw": telegram.data.hex()},
                response_data={"raw": raw_resp} if raw_resp else {},
                raw_telegram=telegram,
            )
            self._notify(msg)
            return msg

        query_values = {}
        response_values = {}
        units = {}

        # Decode Query Fields
        for field_def in msg_def.fields:
            value = field_def.decode(telegram.data)
            if value is not None:
                query_values[field_def.name] = value
                if field_def.unit:
                    units[field_def.name] = field_def.unit

        # Decode Response Fields
        if telegram.response_data and msg_def.response_fields:
            for field_def in msg_def.response_fields:
                value = field_def.decode(telegram.response_data)
                if value is not None:
                    response_values[field_def.name] = value
                    if field_def.unit:
                        units[field_def.name] = field_def.unit

        self.stats["parsed"] += 1

        msg = ParsedMessage(
            name=msg_def.name,
            timestamp=ts,
            source=telegram.source,
            destination=telegram.destination,
            source_name=source_name,
            dest_name=dest_name,
            command=telegram.command,
            query_data=query_values,
            response_data=response_values,
            units=units,
            raw_telegram=telegram,
        )

        self._notify(msg)
        return msg

    def get_stats(self) -> Dict[str, int]:
        return dict(self.stats)


class DataAggregator:
    """
    Aggregates sensor values for Thelia Condens boiler.
    """

    def __init__(
        self,
        max_age: float = 300.0,
        state_file: str = "config/runtime_state.json",
        flame_debounce_seconds: float = 8.0,
        status_stale_threshold_seconds: float = 120.0,
    ):
        self.max_age = max_age
        self._sensors: Dict[str, Dict] = {}
        self.logger = logging.getLogger(self.__class__.__name__)
        self._state_file = Path(state_file) if state_file else None
        self._flame_debounce_seconds = max(0.0, flame_debounce_seconds)
        self._status_stale_threshold_seconds = max(1.0, status_stale_threshold_seconds)
        self._last_flame_state: Optional[bool] = None
        self._pending_flame_state: Optional[bool] = None
        self._pending_flame_since: Optional[datetime] = None
        self._burner_start_count = 0
        self._burner_runtime_total_s = 0.0
        self._burner_last_cycle_s = 0.0
        self._burner_start_events: List[datetime] = []
        self._last_flame_on: Optional[datetime] = None
        self._last_flame_off: Optional[datetime] = None
        self._active_cycle_started_at: Optional[datetime] = None
        self._last_telegram_at: Optional[datetime] = None
        self._last_status_at: Optional[datetime] = None
        self._last_modulation_update_at: Optional[datetime] = None
        self._modulation_source = "unknown"
        self._modulation_raw_hex = "0x00"
        self._gas_daily_calculation_day: Optional[str] = None
        self._gas_daily_calculation = {
            usage: {"last_total_kwh": None, "daily_kwh": 0.0, "observed": False}
            for usage in ("", "_heating", "_dhw")
        }

        self._load_runtime_state()

    def update(self, message: ParsedMessage) -> None:
        self._last_telegram_at = message.timestamp

        if message.name == "device_id":
            self._publish_runtime_metrics(message.timestamp)
            return

        telegram = message.raw_telegram
        if telegram is None:
            self._publish_runtime_metrics(message.timestamp)
            return

        if message.name == "unknown":
            self._publish_runtime_metrics(message.timestamp)
            return

        self._extract_sensors(message, telegram)
        self._publish_runtime_metrics(message.timestamp)

    def _to_iso8601(self, ts: datetime) -> str:
        if ts.tzinfo is not None:
            ts = ts.astimezone().replace(tzinfo=None)
        return ts.isoformat(timespec="seconds")

    def _parse_iso8601(self, value: Optional[str]) -> Optional[datetime]:
        if not value:
            return None
        try:
            normalized = value.replace("Z", "+00:00")
            parsed = datetime.fromisoformat(normalized)
            if parsed.tzinfo is not None:
                parsed = parsed.astimezone().replace(tzinfo=None)
            return parsed
        except ValueError:
            return None

    def _load_runtime_state(self) -> None:
        if self._state_file is None or not self._state_file.exists():
            return

        try:
            data = json.loads(self._state_file.read_text(encoding="utf-8"))
            self._burner_start_count = int(data.get("burner_start_count", 0))
            self._burner_runtime_total_s = float(data.get("burner_runtime_total_s", 0.0))
            self._burner_last_cycle_s = float(data.get("burner_last_cycle_s", 0.0))
            self._last_flame_on = self._parse_iso8601(data.get("last_flame_on"))
            self._last_flame_off = self._parse_iso8601(data.get("last_flame_off"))
            self._burner_start_events = []
            for item in data.get("burner_start_events", []):
                parsed = self._parse_iso8601(item)
                if parsed is not None:
                    self._burner_start_events.append(parsed)
            self._prune_start_events(datetime.now())

            persistent_sensors = data.get("persistent_sensors", {})
            if isinstance(persistent_sensors, dict):
                for name, stored in persistent_sensors.items():
                    if not isinstance(name, str) or not isinstance(stored, dict):
                        continue
                    value = stored.get("value")
                    if isinstance(value, bool) or not isinstance(value, (int, float)):
                        continue
                    if not math.isfinite(value):
                        continue
                    timestamp = self._parse_iso8601(stored.get("timestamp")) or datetime.now()
                    self._set_sensor(
                        name,
                        value,
                        str(stored.get("unit", "")),
                        timestamp,
                        str(stored.get("description", "")),
                        persistent=True,
                    )

            last_flame_state = data.get("last_flame_state")
            if isinstance(last_flame_state, bool):
                self._last_flame_state = last_flame_state
            elif isinstance(last_flame_state, str):
                normalized = last_flame_state.strip().lower()
                if normalized in ("on", "true", "1"):
                    self._last_flame_state = True
                elif normalized in ("off", "false", "0"):
                    self._last_flame_state = False

            gas_state = data.get("gas_daily_calculation", {})
            if isinstance(gas_state, dict):
                day = gas_state.get("day")
                if isinstance(day, str):
                    self._gas_daily_calculation_day = day
                counters = gas_state.get("counters", {})
                if isinstance(counters, dict):
                    for usage, state in self._gas_daily_calculation.items():
                        stored = counters.get(usage)
                        if not isinstance(stored, dict):
                            continue
                        last_total = stored.get("last_total_kwh")
                        daily_total = stored.get("daily_kwh", 0.0)
                        if isinstance(last_total, (int, float)) and math.isfinite(last_total) and last_total >= 0:
                            state["last_total_kwh"] = float(last_total)
                        if isinstance(daily_total, (int, float)) and math.isfinite(daily_total) and daily_total >= 0:
                            state["daily_kwh"] = float(daily_total)
                        state["observed"] = bool(stored.get("observed", False))

                if self._gas_daily_calculation_day == datetime.now().date().isoformat():
                    restored_at = datetime.now()
                    for usage, state in self._gas_daily_calculation.items():
                        if state["observed"]:
                            self._set_sensor(
                                self._calculated_daily_gas_sensor_key(usage),
                                state["daily_kwh"],
                                "kWh",
                                restored_at,
                                "Calculated daily gas use from lifetime B516 counter deltas; approximately since the previous daily snapshot",
                                min_v=0,
                                persistent=True,
                            )
        except Exception as e:
            self.logger.warning(f"Could not load runtime state from {self._state_file}: {e}")

    def _save_runtime_state(self) -> None:
        if self._state_file is None:
            return

        self._prune_start_events(datetime.now())

        payload = {
            "burner_start_count": self._burner_start_count,
            "burner_runtime_total_s": round(self._burner_runtime_total_s, 1),
            "burner_last_cycle_s": round(self._burner_last_cycle_s, 1),
            "last_flame_on": self._to_iso8601(self._last_flame_on) if self._last_flame_on else None,
            "last_flame_off": self._to_iso8601(self._last_flame_off) if self._last_flame_off else None,
            "last_flame_state": self._last_flame_state,
            "burner_start_events": [self._to_iso8601(ev) for ev in self._burner_start_events],
            "persistent_sensors": {
                name: {
                    "value": sensor["value"],
                    "unit": sensor.get("unit", ""),
                    "timestamp": self._to_iso8601(sensor["timestamp"]),
                    "description": sensor.get("description", ""),
                }
                for name, sensor in self._sensors.items()
                if sensor.get("persistent")
                and isinstance(sensor.get("value"), (int, float))
                and not isinstance(sensor.get("value"), bool)
                and math.isfinite(sensor["value"])
            },
            "gas_daily_calculation": {
                "day": self._gas_daily_calculation_day,
                "counters": self._gas_daily_calculation,
            },
        }

        try:
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self._state_file.with_suffix(self._state_file.suffix + ".tmp")
            tmp_path.write_text(json.dumps(payload, ensure_ascii=True), encoding="utf-8")
            tmp_path.replace(self._state_file)
        except Exception as e:
            self.logger.warning(f"Could not persist runtime state to {self._state_file}: {e}")

    def _prune_start_events(self, now: datetime) -> None:
        cutoff = now - timedelta(days=8)
        self._burner_start_events = [ev for ev in self._burner_start_events if ev >= cutoff]

    def _count_starts_since(self, since: datetime, now: datetime) -> int:
        return sum(1 for ev in self._burner_start_events if since <= ev <= now)

    def _set_modulation_demand(self, modulation: float, timestamp: datetime, source: str, raw_hex: str) -> None:
        normalized = round(float(modulation), 1)
        if not math.isfinite(normalized) or not 0.0 <= normalized <= 100.0:
            return

        self._last_modulation_update_at = timestamp
        self._modulation_source = source
        self._modulation_raw_hex = raw_hex
        self._set_sensor(
            "boiler.modulation_demand_percent",
            normalized,
            "%",
            timestamp,
            "Modulation demand",
            min_v=0,
            max_v=100,
        )

    def _publish_runtime_metrics(self, timestamp: datetime) -> None:
        self._prune_start_events(timestamp)
        self._rollover_calculated_gas_day(timestamp)
        self._publish_flame_metrics(timestamp)

        if self._last_telegram_at is not None:
            ebus_age_s = max(0.0, (timestamp - self._last_telegram_at).total_seconds())
            self._set_sensor("boiler.ebus_last_seen_s", int(round(ebus_age_s)), "s", timestamp, "Age of last eBUS telegram")

        if self._last_modulation_update_at is not None:
            modulation_age_s = max(0.0, (timestamp - self._last_modulation_update_at).total_seconds())
            self._set_sensor("boiler.modulation_last_update_s", int(round(modulation_age_s)), "s", timestamp, "Age of last modulation demand update")

        status_age_s: Optional[float] = None
        if self._last_status_at is not None:
            status_age_s = max(0.0, (timestamp - self._last_status_at).total_seconds())
        status_stale = status_age_s is None or status_age_s > self._status_stale_threshold_seconds
        if status_age_s is not None:
            self._set_sensor("boiler.status_last_update_s", int(round(status_age_s)), "s", timestamp, "Age of last status type 0 update")
        self._set_sensor("boiler.status_stale", status_stale, "", timestamp, "Status telegram is stale")

        day_start = timestamp.replace(hour=0, minute=0, second=0, microsecond=0)
        starts_today = self._count_starts_since(day_start, timestamp)
        starts_24h = self._count_starts_since(timestamp - timedelta(hours=24), timestamp)
        starts_7d = self._count_starts_since(timestamp - timedelta(days=7), timestamp)
        self._set_sensor("boiler.burner_starts_today", starts_today, "", timestamp, "Burner starts today")
        self._set_sensor("boiler.burner_starts_24h", starts_24h, "", timestamp, "Burner starts last 24h")
        self._set_sensor("boiler.burner_starts_7d", starts_7d, "", timestamp, "Burner starts last 7d")

        self._set_sensor("boiler.modulation_source", self._modulation_source, "", timestamp, "Last modulation demand source")
        self._set_sensor("boiler.modulation_raw_hex", self._modulation_raw_hex, "", timestamp, "Last modulation demand raw value")

    def _publish_flame_metrics(self, timestamp: datetime) -> None:
        current_cycle_s = 0.0
        if self._last_flame_state and self._active_cycle_started_at is not None:
            current_cycle_s = max(0.0, (timestamp - self._active_cycle_started_at).total_seconds())

        total_runtime_s = self._burner_runtime_total_s + current_cycle_s

        self._set_sensor("boiler.flame_on", bool(self._last_flame_state), "", timestamp, "Burner Flame")
        self._set_sensor("boiler.burner_start_count", int(self._burner_start_count), "", timestamp, "Burner start count")
        self._set_sensor("boiler.burner_runtime_total_s", int(round(total_runtime_s)), "s", timestamp, "Burner runtime total")
        self._set_sensor("boiler.burner_runtime_current_cycle_s", int(round(current_cycle_s)), "s", timestamp, "Burner runtime current cycle")
        self._set_sensor("boiler.burner_last_cycle_s", int(round(self._burner_last_cycle_s)), "s", timestamp, "Burner runtime last cycle")

        if self._last_flame_on is not None:
            self._set_sensor("boiler.last_flame_on", self._to_iso8601(self._last_flame_on), "", timestamp, "Last burner ON")
        if self._last_flame_off is not None:
            self._set_sensor("boiler.last_flame_off", self._to_iso8601(self._last_flame_off), "", timestamp, "Last burner OFF")

    def _commit_flame_state(self, flame_on: bool, timestamp: datetime) -> None:
        previous_state = self._last_flame_state
        self._pending_flame_state = None
        self._pending_flame_since = None

        if previous_state is None:
            if flame_on:
                self._last_flame_on = timestamp
                self._active_cycle_started_at = timestamp
            else:
                self._last_flame_off = timestamp
        elif previous_state != flame_on:
            if flame_on:
                self._burner_start_count += 1
                self._burner_start_events.append(timestamp)
                self._prune_start_events(timestamp)
                self._last_flame_on = timestamp
                self._active_cycle_started_at = timestamp
                self.logger.info(f"Burner start detected. Count={self._burner_start_count}")
            else:
                self._last_flame_off = timestamp
                if self._active_cycle_started_at is not None:
                    cycle_s = max(0.0, (timestamp - self._active_cycle_started_at).total_seconds())
                    self._burner_last_cycle_s = cycle_s
                    self._burner_runtime_total_s += cycle_s
                self._active_cycle_started_at = None

        self._last_flame_state = flame_on
        self._save_runtime_state()

    def _set_flame_state(self, flame_on: bool, timestamp: datetime) -> None:
        if self._last_flame_state is None:
            self._commit_flame_state(flame_on, timestamp)
            self._publish_flame_metrics(timestamp)
            return

        if flame_on == self._last_flame_state:
            self._pending_flame_state = None
            self._pending_flame_since = None
            if flame_on and self._active_cycle_started_at is None:
                # After restart we may know flame is ON from persisted state but not cycle start.
                self._active_cycle_started_at = timestamp
            self._publish_flame_metrics(timestamp)
            return

        if self._flame_debounce_seconds <= 0:
            self._commit_flame_state(flame_on, timestamp)
            self._publish_flame_metrics(timestamp)
            return

        if self._pending_flame_state != flame_on:
            self._pending_flame_state = flame_on
            self._pending_flame_since = timestamp
            self._publish_flame_metrics(timestamp)
            return

        if self._pending_flame_since is None:
            self._pending_flame_since = timestamp
            self._publish_flame_metrics(timestamp)
            return

        pending_for = (timestamp - self._pending_flame_since).total_seconds()
        if pending_for >= self._flame_debounce_seconds:
            self._commit_flame_state(flame_on, timestamp)

        self._publish_flame_metrics(timestamp)

    def _extract_sensors(self, msg: ParsedMessage, telegram: EbusTelegram) -> None:
        ts = msg.timestamp
        data = telegram.data or b''
        resp = telegram.response_data or b''

        # === B524: MiPro room measurements ===
        if msg.name in (item["name"] for item in MIPRO_B524_QUERIES.values()):
            register = MIPRO_B524_QUERIES.get(data)
            if (
                register is not None
                and telegram.slave_ack == EbusTelegram.ACK
                and len(resp) >= 8
                and resp[:4] == data[2:6]
            ):
                try:
                    value = struct.unpack("<f", resp[4:8])[0]
                except struct.error:
                    value = float("nan")
                if math.isfinite(value) and register["min"] <= value <= register["max"]:
                    self._set_sensor(
                        register["sensor_key"],
                        round(value, 2),
                        register["unit"],
                        ts,
                        register["description"],
                        min_v=register["min"],
                        max_v=register["max"],
                    )

        # === B511: Status/Temps ===
        elif msg.name == "status_temps" and len(data) >= 1:
            query_type = data[0]

            if query_type == 1 and len(resp) >= 6:
                # Type 1: Live Temperatures
                if resp[0] != 0xFF:
                    self._set_sensor("boiler.flow_temperature", resp[0] / 2.0, "Â°C", ts,
                                   "Flow temperature", min_v=5.0, max_v=95.0)

                if resp[1] != 0xFF:
                    self._set_sensor("boiler.return_temperature", resp[1] / 2.0, "Â°C", ts,
                                   "Return temperature", min_v=5.0, max_v=95.0)

                # DHW Tank (Try Byte 5 first, then Byte 2)
                if resp[5] != 0xFF:
                    self._set_sensor("boiler.dhw_tank_temperature", resp[5] / 2.0, "Â°C", ts,
                                   "DHW Cylinder Temp", min_v=5.0, max_v=85.0)
                elif resp[2] != 0xFF:
                    self._set_sensor("boiler.dhw_tank_temperature", resp[2] / 2.0, "Â°C", ts,
                                   "DHW Cylinder Temp (Aux)", min_v=5.0, max_v=85.0)

                # Calc Delta T (Only if we have valid Flow/Return)
                flow_val = self.get_sensor("boiler.flow_temperature")
                ret_val = self.get_sensor("boiler.return_temperature")
                if flow_val is not None and ret_val is not None:
                    delta = flow_val - ret_val
                    self._set_sensor("boiler.delta_t", round(delta, 1), "Â°C", ts, "Flow-Return Delta")

                # Raw bytes for reverse engineering (e.g. fan-speed mapping).
                if len(resp) >= 4 and resp[3] != 0xFF:
                    self._set_sensor("boiler.b511_q1_byte3_raw", resp[3], "", ts, "Raw B511/Q1 byte 3")
                if len(resp) >= 5 and resp[4] != 0xFF:
                    self._set_sensor("boiler.b511_q1_byte4_raw", resp[4], "", ts, "Raw B511/Q1 byte 4")

            elif query_type == 0 and len(resp) >= 8:
                # Type 0: Status/Pressure/State
                # A short/empty response is not evidence that the boiler's status
                # was refreshed. Keep the stale timer running until at least one
                # status field contains a real value.
                if any(resp[index] != 0xFF for index in (2, 3, 4, 7)):
                    self._last_status_at = ts

                # BAI00 B511/00 layout: offset 3 is the burner indicator (non-zero
                # while lit), not room temperature. Room temperature comes from
                # B509; interpreting this status byte as a temperature produced
                # plausible-looking but incorrect values.
                if resp[3] != 0xFF:
                    self._set_sensor("boiler.b511_q0_burner_raw", resp[3], "", ts,
                                   "Raw B511/00 burner indicator")
                    self._set_flame_state(resp[3] != 0, ts)

                # The first B511/00 response byte changes during burner
                # operation on this installation, but its meaning is unknown.
                if resp[0] != 0xFF:
                    self._set_sensor(
                        "boiler.b511_q0_byte1_raw",
                        resp[0],
                        "",
                        ts,
                        "Unclassified raw B511/00 response byte 1",
                        min_v=0,
                        max_v=255,
                    )

                # Pump Status (from State Code Byte 4)
                if resp[4] != 0xFF:
                    state_code = resp[4]
                    # Common Saunier Duval States:
                    # S.00 (0) = Standby
                    # S.02-S.08 = Heating (Pump Running)
                    # S.10-S.17 = DHW (Pump Running)
                    # Thelia Condens status codes distinguish pump overrun from
                    # fan-only overrun. S.06 and S.08 are not pump-running
                    # states; S.15 is pump/fan overrun in DHW mode.
                    pump_running = state_code in {
                        2, 3, 4, 5, 7,
                        13, 14, 15, 17,
                        22, 23, 24, 25, 27,
                    }
                    self._set_sensor("boiler.state_code", state_code, "", ts, "Boiler state code (S.xx)")
                    self._set_sensor("boiler.pump_status", pump_running, "", ts, f"Pump State (S.{state_code:02d})")

                # SANITY CHECK: Water Pressure (0.0 to 3.5 bar)
                if resp[2] != 0xFF:
                    self._set_sensor("boiler.water_pressure", resp[2] / 10.0, "bar", ts,
                                   "Water Pressure", min_v=0.0, max_v=3.5)

                if resp[7] != 0xFF:
                    ext_status = resp[7]
                    heating_active = bool(ext_status & 0x80)
                    dhw_active = bool(ext_status & 0x04)
                    self._set_sensor("boiler.b511_q0_flags_raw", ext_status, "",
                                   ts, "Raw B511/00 byte 7 (mode flags)")
                    self._set_sensor("boiler.dhw_active", dhw_active, "", ts, "DHW Mode")
                    self._set_sensor("boiler.heating_active", heating_active, "", ts, "Heating Mode")

            elif query_type == 2 and len(resp) >= 1:
                # Byte 1 is the modulation field reported in Status02. It can
                # remain nonzero while the burner is off, so treat it as a
                # controller demand/status value, not instantaneous output.
                if len(resp) >= 1 and resp[0] != 0xFF:
                    self._set_sensor("boiler.burner_modulation_q2", resp[0], "", ts,
                                   "B511 Q2 mode raw")

                if len(resp) >= 2 and resp[0] != 0xFF and resp[1] <= 100:
                    self._set_modulation_demand(
                        resp[1],
                        ts,
                        "B511_Q2_B1",
                        raw_hex=f"0x{resp[1]:02X}",
                    )

                if len(resp) >= 3 and resp[2] != 0xFF:
                    self._set_sensor("boiler.max_flow_temp_limit", resp[2] / 2.0, "Â°C", ts, "Max Flow Limit")

                if len(resp) >= 4 and resp[3] != 0xFF:
                    self._set_sensor("boiler.dhw_setpoint_local", resp[3] / 2.0, "Â°C", ts, "Boiler Dial Setpoint")

                if len(resp) >= 6 and resp[5] != 0xFF:
                    val = resp[5] / 2.0
                    if 30 <= val <= 75:
                        self._set_sensor("boiler.dhw_setpoint_active", val, "Â°C", ts, "DHW Setpoint (Active)")

                if len(resp) >= 5 and resp[4] != 0xFF:
                    self._set_sensor("boiler.b511_q2_byte4_raw", resp[4], "", ts, "Raw B511/Q2 byte 4")

        # === B516: Energy statistics ===
        elif msg.name == "energy_statistics":
            self._extract_energy_statistics(data, resp, ts)

        # === B512: INSTANT WRITE COMMAND ===
        elif msg.name == "param_write" and len(data) >= 2:
            param_id = data[0]
            val_raw = data[1]
            if param_id == 0x00:
                dhw_new = val_raw / 2.0
                if 30 <= dhw_new <= 75:
                    self._set_sensor("boiler.dhw_setpoint_active", dhw_new, "Â°C", ts, "DHW Setpoint (Instant Write)")

        # === B504: Clock and outdoor data ===
        elif msg.name == "outdoor_status":
            # B504 byte 0 is the clock/DCF status, not burner modulation.
            # Outdoor temperature is carried in response bytes 8-9.
            if len(resp) >= 10:
                val = int.from_bytes(resp[8:10], 'little', signed=True) / 256.0
                self._set_sensor("boiler.outdoor_temperature", round(val, 1), "Â°C", ts,
                               "Outdoor Temp", min_v=-40.0, max_v=50.0)

        # === B509: BAI00 modulation demand register 0D2E00 ===
        elif msg.name == "burner_modulation" and len(resp) >= 2:
            raw_value = int.from_bytes(resp[:2], "little", signed=True)
            modulation = raw_value / 10.0
            if 0.0 <= modulation <= 100.0:
                self._set_modulation_demand(
                    modulation,
                    ts,
                    "B509_0D2E00",
                    raw_hex=f"0x{resp[1]:02X}{resp[0]:02X}",
                )

        # === B509: Actual burner fan speed, d.34 ===
        elif msg.name == "burner_fan_speed" and len(resp) >= 2:
            fan_speed_rpm = int.from_bytes(resp[:2], "little", signed=False)
            if fan_speed_rpm <= 12000:
                self._set_sensor(
                    "boiler.fan_speed_rpm",
                    fan_speed_rpm,
                    "rpm",
                    ts,
                    "Burner fan speed",
                    min_v=0,
                    max_v=12000,
                )

        elif msg.name in B509_DIAGNOSTIC_BY_NAME:
            value = decode_b509_diagnostic(msg.name, resp)
            if value is not None:
                if msg.name == "primary_circuit_flow_rate":
                    self._set_sensor(
                        "boiler.primary_circuit_flow_rate",
                        value,
                        "m³/h",
                        ts,
                        "Primary circuit water flow rate",
                        min_v=0,
                        max_v=20,
                    )
                elif msg.name == "heating_pump_pwm":
                    self._set_sensor(
                        "boiler.heating_pump_pwm_percent",
                        value,
                        "%",
                        ts,
                        "Heating pump PWM output",
                        min_v=0,
                        max_v=100,
                    )
                elif msg.name == "diverter_valve_position":
                    self._set_sensor(
                        "boiler.diverter_valve_position_percent",
                        value,
                        "%",
                        ts,
                        "Diverter valve position (0 heating, 100 DHW)",
                        min_v=0,
                        max_v=100,
                    )
                elif msg.name == "ionisation_signal_level":
                    self._set_sensor(
                        "boiler.ionisation_signal_level",
                        value,
                        "",
                        ts,
                        "Ionisation signal level",
                        min_v=0,
                        max_v=200,
                    )
                elif msg.name == "fan_target_speed":
                    self._set_sensor(
                        "boiler.fan_target_speed_rpm",
                        value,
                        "rpm",
                        ts,
                        "Burner fan target speed",
                        min_v=0,
                        max_v=12000,
                    )

        # === B509: Direct Room Temp (Primary Source) ===
        elif msg.name == "room_temp" and len(data) >= 2:
            # The captured Thelia/MiPro installation sends its room reading
            # from address 0x00; other MiPro installations use 0x10.
            if msg.source in (0x00, 0x10) and msg.destination == 0x08 and data[0] != 0xFF:
                self._set_sensor("boiler.room_temperature", data[0] / 2.0, "Â°C", ts,
                               "Room Temperature (MiPro/controller)", min_v=1.0, max_v=40.0)
                self._set_sensor("mipro.room_temperature", data[0] / 2.0, "Â°C", ts,
                               "Room Temperature (MiPro)", min_v=1.0, max_v=40.0)

    def _extract_energy_statistics(self, data: bytes, resp: bytes, timestamp: datetime) -> None:
        """Decode B516 fuel statistics (the response value is an EXP float in Wh)."""
        if len(data) < 8 or data[0] != 0x10 or len(resp) < 11:
            return

        period = data[1]
        source = data[4]
        usage = data[5]
        # Replies for an unavailable period use a different first byte (for
        # example 0x12/0x13). Ignore those instead of publishing a bogus float.
        if period not in (0, 1, 2, 3) or resp[0] != period or source != 0x04:
            return
        if usage not in (0, 3, 4):
            return

        try:
            energy_wh = struct.unpack("<f", resp[-4:])[0]
        except struct.error:
            return
        if not math.isfinite(energy_wh) or energy_wh < 0 or energy_wh > 1_000_000_000:
            return

        usage_name = {0: "", 3: "_heating", 4: "_dhw"}[usage]
        if period == 0:
            period_name = "total"
            description_period = "total"
        else:
            packed_date = int.from_bytes(data[6:8], "little")
            year = 2000 + ((packed_date >> 9) & 0x7F)
            month = (packed_date >> 5) & 0x0F
            day = packed_date & 0x1F

            if period == 1:
                if not (1 <= month <= 12 and 1 <= day <= 31):
                    return
                period_name = "today" if (year, month, day) == (timestamp.year, timestamp.month, timestamp.day) else f"day_{year:04d}_{month:02d}_{day:02d}"
                description_period = f"{year:04d}-{month:02d}-{day:02d}"
            elif period == 2:
                if not 1 <= month <= 12:
                    return
                period_name = f"month_{year:04d}_{month:02d}"
                description_period = f"{year:04d}-{month:02d}"
            else:
                if not 2000 <= year <= 2127:
                    return
                period_name = f"year_{year:04d}"
                description_period = str(year)

        energy_kwh = round(energy_wh / 1000.0, 3)
        sensor_key = f"boiler.gas_consumption{usage_name}_{period_name}_kwh"
        self._set_sensor(
            sensor_key,
            energy_kwh,
            "kWh",
            timestamp,
            f"MiPro gas consumption ({description_period})",
            persistent=True,
        )

        # Derive a software daily-use value from the lifetime counters. The
        # stats cycle currently runs once a day, so the delta represents use
        # since the previous daily snapshot and is assigned to this snapshot's
        # local calendar date.
        if period == 0:
            self._update_calculated_daily_gas(usage_name, energy_kwh, timestamp)

        if period == 2:
            current_month = (timestamp.year, timestamp.month)
            previous_month = (
                (timestamp.year - 1, 12)
                if timestamp.month == 1
                else (timestamp.year, timestamp.month - 1)
            )
            requested_month = (year, month)
            alias = "this_month" if requested_month == current_month else "last_month" if requested_month == previous_month else None
            if alias:
                alias_key = f"boiler.gas_consumption{usage_name}_{alias}_kwh"
                self._set_sensor(
                    alias_key,
                    energy_kwh,
                    "kWh",
                    timestamp,
                    f"MiPro gas consumption ({alias.replace('_', ' ')})",
                    persistent=True,
                )

        # Preserve B516 lifetime, daily, monthly, and yearly values across a
        # bridge restart. MQTT retained states independently cover HA restarts.
        self._save_runtime_state()

    def _calculated_daily_gas_sensor_key(self, usage_name: str) -> str:
        return f"boiler.gas_consumption{usage_name}_today_calculated_kwh"

    def _rollover_calculated_gas_day(self, timestamp: datetime) -> None:
        day = timestamp.date().isoformat()
        if self._gas_daily_calculation_day == day:
            return

        self._gas_daily_calculation_day = day
        for usage, state in self._gas_daily_calculation.items():
            state["daily_kwh"] = 0.0
            if state["observed"]:
                self._set_sensor(
                    self._calculated_daily_gas_sensor_key(usage),
                    0.0,
                    "kWh",
                    timestamp,
                    "Calculated daily gas use; deltas from lifetime B516 snapshots are assigned to the snapshot date",
                    min_v=0,
                    persistent=True,
                )
        self._save_runtime_state()

    def _update_calculated_daily_gas(self, usage_name: str, total_kwh: float, timestamp: datetime) -> None:
        self._rollover_calculated_gas_day(timestamp)
        state = self._gas_daily_calculation[usage_name]
        previous_total = state["last_total_kwh"]
        state["last_total_kwh"] = total_kwh

        if previous_total is not None:
            delta_kwh = total_kwh - previous_total
            if 0.0 <= delta_kwh <= 1000.0:
                state["daily_kwh"] = round(state["daily_kwh"] + delta_kwh, 3)
                state["observed"] = True
                self._set_sensor(
                    self._calculated_daily_gas_sensor_key(usage_name),
                    state["daily_kwh"],
                    "kWh",
                    timestamp,
                    "Calculated daily gas use from lifetime B516 counter deltas; approximately since the previous daily snapshot",
                    min_v=0,
                    persistent=True,
                )
            elif delta_kwh < 0.0 or delta_kwh > 1000.0:
                self.logger.warning(
                    "Rebased B516 lifetime gas counter usage=%s previous=%.3f kWh current=%.3f kWh",
                    usage_name or "all",
                    previous_total,
                    total_kwh,
                )

        self._save_runtime_state()

    def _set_sensor(self, name: str, value: Any, unit: str,
                   timestamp: datetime, description: str = "",
                   min_v: float = None, max_v: float = None,
                   persistent: bool = False) -> None:

        # Apply Sanity Checks
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if min_v is not None and value < min_v:
                return
            if max_v is not None and value > max_v:
                return

        self._sensors[name] = {
            "value": value,
            "unit": unit,
            "timestamp": timestamp,
            "description": description,
            "persistent": bool(persistent),
        }

    def get_sensor(self, name: str) -> Optional[Any]:
        if name not in self._sensors:
            return None
        data = self._sensors[name]
        if data.get("persistent"):
            return data["value"]
        age = (datetime.now() - data["timestamp"]).total_seconds()
        if age > self.max_age:
            return None
        return data["value"]

    def get_all_sensors(self) -> Dict[str, Dict]:
        self._publish_runtime_metrics(datetime.now())
        result = {}
        now = datetime.now()
        for name, data in self._sensors.items():
            age = (now - data["timestamp"]).total_seconds()
            if age <= self.max_age or data.get("persistent"):
                result[name] = {
                    "value": data["value"],
                    "unit": data["unit"],
                    "age_seconds": round(age, 1),
                    "description": data.get("description", ""),
                }
        return result

    def print_status(self) -> None:
        sensors = self.get_all_sensors()
        print("\n" + "=" * 70)
        print("đź“Š HEATING SYSTEM STATUS (Fixed)")
        print("=" * 70)

        boiler = {k.replace("boiler.", ""): v for k, v in sensors.items() if k.startswith("boiler.")}

        if boiler:
            print("\nđź”Ą BOILER:")
            for k, v in boiler.items():
                self._print_sensor(k, v)

        print("\n" + "=" * 70)

    def _print_sensor(self, name: str, data: Dict) -> None:
        val = data["value"]
        unit = data["unit"]
        desc = data.get("description", "")
        if isinstance(val, bool):
            val_str = "âś… YES" if val else "âťŚ NO"
        else:
            val_str = f"{val}{unit}"
        print(f"   {name:25s}: {val_str:10s} | {desc}")

