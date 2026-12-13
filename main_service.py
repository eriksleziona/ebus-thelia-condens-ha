#!/usr/bin/env python3
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from ebus_core.connection import ConnectionConfig, SerialConnection
from thelia.adapter_reset import AdapterResetConfig, AdapterResetController
from thelia.mqtt import HAMqttClient, STATUS_SENSOR_MAX_AGE_SECONDS
from thelia.parser import (
    B509_DIAGNOSTIC_BY_NAME,
    DataAggregator,
    MIPRO_B524_TARGET_ADDRS,
    MIPRO_ROOM_HUMIDITY_B524_QUERY,
    MIPRO_ROOM_TEMP_B524_QUERY,
    MIPRO_CONTROLLER_ADDR,
    ROOM_CONTROLLER_ADDR,
    TheliaParser,
    decode_b509_diagnostic,
)

# Configuration
MQTT_BROKER = "192.168.1.84"
MQTT_PORT = 1883
MQTT_USER = "mqtt_user"  # Update these values.
MQTT_PASS = "mqtt_password"  # Update these values.
SERIAL_PORT = "/dev/ttyAMA0"
RUNTIME_STATE_FILE = "config/runtime_state.json"
FLAME_DEBOUNCE_SECONDS = 8.0
STATUS_STALE_THRESHOLD_SECONDS = STATUS_SENSOR_MAX_AGE_SECONDS

PUBLISH_INTERVAL_SECONDS = 5
STATUS_POLL_INTERVAL_SECONDS = 60
TEMPERATURE_POLL_INTERVAL_SECONDS = 65
SETPOINT_POLL_INTERVAL_SECONDS = 75
MIPRO_B524_POLL_INTERVAL_SECONDS = 60
STATISTICS_POLL_INTERVAL_SECONDS = 2.0
STATISTICS_REFRESH_INTERVAL_SECONDS = 24 * 60 * 60.0
MQTT_HEALTHCHECK_INTERVAL_SECONDS = 60
SERIAL_IDLE_RECONNECT_SECONDS = 180.0
MAIN_LOOP_SLEEP_SECONDS = 0.1
ADAPTER_RESET_COMMAND = os.getenv("EBUS_ADAPTER_RESET_COMMAND", "").strip()
ADAPTER_RESET_AFTER_IDLE_DISCONNECTS = max(1, int(os.getenv("EBUS_ADAPTER_RESET_AFTER_IDLE_DISCONNECTS", "2")))
ADAPTER_RESET_COOLDOWN_SECONDS = max(0.0, float(os.getenv("EBUS_ADAPTER_RESET_COOLDOWN_SECONDS", "900")))
ADAPTER_RESET_SETTLE_SECONDS = max(0.0, float(os.getenv("EBUS_ADAPTER_RESET_SETTLE_SECONDS", "20")))
ADAPTER_RESET_TIMEOUT_SECONDS = max(1.0, float(os.getenv("EBUS_ADAPTER_RESET_TIMEOUT_SECONDS", "30")))

# Use the standard ebusd master address. 0x30 can collide with installed
# eBUS participants, which leaves active reads without a slave response.
POLL_SOURCE_ADDR = 0x31
POLL_DEST_ADDR = 0x08
STATUS_QUERY_TYPE_0 = bytes([0x00])  # B511/00: status, pressure, flags
STATUS_QUERY_TYPE_1 = bytes([0x01])  # B511/01: live temperatures
STATUS_QUERY_TYPE_2 = bytes([0x02])  # B511/02: boiler setpoints/status
MIPRO_B524_QUERIES = (
    (ROOM_CONTROLLER_ADDR, MIPRO_ROOM_TEMP_B524_QUERY, "MiPro B524 room temperature at 0x15"),
    (ROOM_CONTROLLER_ADDR, MIPRO_ROOM_HUMIDITY_B524_QUERY, "MiPro B524 room humidity at 0x15"),
    (MIPRO_CONTROLLER_ADDR, MIPRO_ROOM_TEMP_B524_QUERY, "MiPro B524 room temperature at 0x10"),
    (MIPRO_CONTROLLER_ADDR, MIPRO_ROOM_HUMIDITY_B524_QUERY, "MiPro B524 room humidity at 0x10"),
)


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler()],
)


@dataclass
class BridgeLoopState:
    last_publish_monotonic: float = 0.0
    last_status_poll_monotonic: float = 0.0
    last_temperature_poll_monotonic: float = 0.0
    last_setpoint_poll_monotonic: float = 0.0
    last_mipro_b524_poll_monotonic: float = 0.0
    mipro_b524_query_index: int = 0
    last_statistics_poll_monotonic: float = 0.0
    next_statistics_refresh_monotonic: float = 0.0
    statistics_query_index: int = 0
    statistics_cycle_queries: list = field(default_factory=list)
    raw_candidate_signatures: dict = field(default_factory=dict)
    status_response_signatures: dict = field(default_factory=dict)
    last_mqtt_healthcheck_monotonic: float = 0.0
    adapter_reset_resume_at_monotonic: float = 0.0
    last_serial_connect_attempt_monotonic: float = 0.0
    consecutive_idle_disconnects: int = 0


def _sensor_value(sensors: dict, key: str):
    if key not in sensors:
        return None
    return sensors[key].get("value")


def _is_modulation_demand_update(message) -> bool:
    telegram = message.raw_telegram
    response = telegram.response_data if telegram is not None else None
    if not response:
        return False

    if message.name == "status_temps" and message.query_data.get("query_type") == 2:
        return len(response) >= 2 and response[0] != 0xFF and response[1] <= 100

    if message.name == "burner_modulation" and len(response) >= 2:
        raw_value = int.from_bytes(response[:2], "little", signed=True)
        return 0 <= raw_value / 10.0 <= 100.0

    return False


def _is_fan_speed_update(message) -> bool:
    if message.name != "burner_fan_speed":
        return False

    telegram = message.raw_telegram
    response = telegram.response_data if telegram is not None else None
    return bool(response and len(response) >= 2 and int.from_bytes(response[:2], "little") <= 12000)


def _is_setpoint_update(message) -> bool:
    if message.name != "status_temps" or message.query_data.get("query_type") != 2:
        return False

    telegram = message.raw_telegram
    response = telegram.response_data if telegram is not None else None
    return bool(response and response[0] != 0xFF)


def _publish_sensors_safe(mqtt_client: HAMqttClient, sensors: dict, logger: logging.Logger, reason: str) -> bool:
    if not sensors:
        return True

    try:
        return bool(mqtt_client.publish_sensors(sensors))
    except Exception:
        logger.exception("MQTT publish failed during %s", reason)
        try:
            mqtt_client.restart(f"exception during {reason}")
        except Exception:
            logger.exception("MQTT restart after publish exception also failed")
        return False


def _process_telegrams(telegrams, parser: TheliaParser, logger: logging.Logger, loop_now: float, state: BridgeLoopState) -> bool:
    force_publish = False
    if telegrams:
        state.consecutive_idle_disconnects = 0

    for telegram in telegrams:
        try:
            message = parser.parse(telegram)
        except Exception:
            logger.exception("Unexpected parser failure for telegram %s", telegram)
            continue

        if (
            telegram.primary_command == 0xB5
            and telegram.secondary_command == 0x16
            and telegram.destination == 0x08
            and telegram.data[:1] == b"\x10"
        ):
            query = telegram.data
            response = telegram.response_data or b""
            period = query[1] if len(query) > 1 else None
            usage = query[5] if len(query) > 5 else None
            requested_period = "unknown"
            if len(query) >= 8 and period in (1, 2, 3):
                packed_date = int.from_bytes(query[6:8], "little")
                year = 2000 + ((packed_date >> 9) & 0x7F)
                month = (packed_date >> 5) & 0x0F
                day = packed_date & 0x1F
                requested_period = (
                    f"{year:04d}-{month:02d}-{day:02d}"
                    if period == 1
                    else f"{year:04d}-{month:02d}"
                    if period == 2
                    else f"{year:04d}"
                )
            logger.info(
                "B516 fuel statistics response src=0x%02X ack=%s query=%s period=%s usage=%s requested=%s raw=%s",
                telegram.source,
                telegram.slave_ack,
                query.hex().upper(),
                period,
                usage,
                requested_period,
                response.hex().upper() if response else "none",
            )

        # Log every room-temperature B509 telegram, including repeated values.
        # The generic raw-candidate logger below intentionally logs only when
        # a payload changes, which hides a steady (possibly stale) reading.
        if (
            telegram.primary_command == 0xB5
            and telegram.secondary_command == 0x09
            and len(telegram.data) == 2
            and telegram.source in (0x00, 0x10)
            and telegram.destination == 0x08
            and telegram.data[0] != 0xFF
        ):
            logger.info(
                "B509 room temperature src=0x%02X dst=0x%02X data=%s temp=%.1fC offset_raw=0x%02X",
                telegram.source,
                telegram.destination,
                telegram.data.hex().upper(),
                telegram.data[0] / 2.0,
                telegram.data[1],
            )

        is_mipro_telegram = telegram.source == 0x10
        is_existing_raw_candidate = (
            telegram.primary_command == 0xB5
            and telegram.secondary_command in (0x04, 0x09, 0x11, 0x24)
        )
        if is_mipro_telegram or is_existing_raw_candidate:
            raw_response = telegram.response_data
            signature = (telegram.data, telegram.slave_ack, raw_response)
            source_key = (
                telegram.source,
                telegram.destination,
                telegram.primary_command,
                telegram.secondary_command,
            )
            if state.raw_candidate_signatures.get(source_key) != signature:
                logger.info(
                    "Raw candidate eBUS src=0x%02X dst=0x%02X cmd=%02X%02X data=%s ack=%s resp=%s",
                    telegram.source,
                    telegram.destination,
                    telegram.primary_command,
                    telegram.secondary_command,
                    telegram.data.hex().upper() or "none",
                    telegram.slave_ack,
                    raw_response.hex().upper() if raw_response else "none",
                )
                state.raw_candidate_signatures[source_key] = signature

        if (
            telegram.source == POLL_SOURCE_ADDR
            and telegram.destination in MIPRO_B524_TARGET_ADDRS
            and telegram.primary_command == 0xB5
            and telegram.secondary_command == 0x24
            and telegram.data in (MIPRO_ROOM_TEMP_B524_QUERY, MIPRO_ROOM_HUMIDITY_B524_QUERY)
        ):
            response_hex = telegram.response_data.hex().upper() if telegram.response_data else "none"
            logger.info(
                "B524 room-controller response dst=0x%02X query=%s ack=%s raw=%s",
                telegram.destination,
                telegram.data.hex().upper(),
                telegram.slave_ack,
                response_hex,
            )

        if message.name == "burner_modulation":
            register_telegram = message.raw_telegram
            response = register_telegram.response_data if register_telegram is not None else None
            response_hex = response.hex().upper() if response is not None else "none"
            if _is_modulation_demand_update(message):
                raw_value = int.from_bytes(response[:2], "little", signed=True)
                logger.info(
                    "B509 D.2E00 demand src=0x%02X ack=%s raw=%s demand=%.1f%%",
                    register_telegram.source,
                    register_telegram.slave_ack,
                    response_hex,
                    raw_value / 10.0,
                )
            else:
                logger.warning(
                    "Ignoring invalid B509 D.2E00 demand src=0x%02X ack=%s raw=%s",
                    register_telegram.source,
                    register_telegram.slave_ack,
                    response_hex,
                )

        if message.name == "status_temps" and message.query_data.get("query_type") in (0, 1):
            status_telegram = message.raw_telegram
            query_type = message.query_data["query_type"]
            response = status_telegram.response_data if status_telegram is not None else None
            signature = (status_telegram.slave_ack, response)
            signature_key = (status_telegram.source, query_type)
            if state.status_response_signatures.get(signature_key) != signature:
                response_hex = response.hex().upper() if response else "none"
                if query_type == 0:
                    burner_flag = (
                        f"0x{response[3]:02X}"
                        if response and len(response) > 3 and response[3] != 0xFF
                        else "invalid/missing"
                    )
                    state_code = (
                        f"S.{response[4]:02d}"
                        if response and len(response) > 4 and response[4] != 0xFF
                        else "invalid/missing"
                    )
                    mode_flags = (
                        f"0x{response[7]:02X}"
                        if response and len(response) > 7 and response[7] != 0xFF
                        else "invalid/missing"
                    )
                    logger.info(
                        "B511/00 response src=0x%02X ack=%s raw=%s burner_flag=%s state=%s mode_flags=%s",
                        status_telegram.source,
                        status_telegram.slave_ack,
                        response_hex,
                        burner_flag,
                        state_code,
                        mode_flags,
                    )
                else:
                    flow = (
                        f"{response[0] / 2.0:.1f}C"
                        if response and len(response) > 0 and response[0] != 0xFF
                        else "invalid/missing"
                    )
                    return_temp = (
                        f"{response[1] / 2.0:.1f}C"
                        if response and len(response) > 1 and response[1] != 0xFF
                        else "invalid/missing"
                    )
                    dhw = (
                        f"{response[5] / 2.0:.1f}C"
                        if response and len(response) > 5 and response[5] != 0xFF
                        else "invalid/missing"
                    )
                    logger.info(
                        "B511/01 response src=0x%02X ack=%s raw=%s flow=%s return=%s dhw=%s",
                        status_telegram.source,
                        status_telegram.slave_ack,
                        response_hex,
                        flow,
                        return_temp,
                        dhw,
                    )
                state.status_response_signatures[signature_key] = signature

        if message.name == "status_temps" and message.query_data.get("query_type") == 2:
            q2_telegram = message.raw_telegram
            response = q2_telegram.response_data if q2_telegram is not None else None
            response_hex = response.hex().upper() if response else "none"
            if response and len(response) >= 2 and response[0] != 0xFF and response[1] <= 100:
                modulation_text = f"{response[1]}%"
            else:
                modulation_text = "invalid/missing"
            logger.info(
                "B511/02 response src=0x%02X ack=%s raw=%s modulation_field_byte1=%s",
                q2_telegram.source,
                q2_telegram.slave_ack,
                response_hex,
                modulation_text,
            )

        if message.name == "param_write":
            force_publish = True

        if message.name == "status_temps" and message.query_data.get("query_type") == 0:
            telegram = message.raw_telegram
            response = telegram.response_data if telegram is not None else None
            has_status_data = response is not None and len(response) >= 8 and any(
                response[index] != 0xFF for index in (2, 3, 4, 7)
            )
            if has_status_data:
                # A query without a valid slave response must not suppress the
                # next active status poll.
                state.last_status_poll_monotonic = loop_now
                force_publish = True

        if message.name == "status_temps" and message.query_data.get("query_type") == 1:
            state.last_temperature_poll_monotonic = loop_now

        if _is_modulation_demand_update(message):
            force_publish = True

        if message.name == "burner_fan_speed":
            fan_telegram = message.raw_telegram
            response = fan_telegram.response_data if fan_telegram is not None else None
            response_hex = response.hex().upper() if response else "none"
            if _is_fan_speed_update(message):
                fan_speed_rpm = int.from_bytes(response[:2], "little")
                logger.info(
                    "B509 d.34 fan speed src=0x%02X ack=%s raw=%s rpm=%d",
                    fan_telegram.source,
                    fan_telegram.slave_ack,
                    response_hex,
                    fan_speed_rpm,
                )
                force_publish = True
            else:
                logger.warning(
                    "B509 d.34 fan speed response invalid/missing src=0x%02X ack=%s raw=%s",
                    fan_telegram.source,
                    fan_telegram.slave_ack,
                    response_hex,
                )

        if message.name in B509_DIAGNOSTIC_BY_NAME:
            register = B509_DIAGNOSTIC_BY_NAME[message.name]
            diagnostic_telegram = message.raw_telegram
            response = diagnostic_telegram.response_data if diagnostic_telegram is not None else None
            response_hex = response.hex().upper() if response else "none"
            value = decode_b509_diagnostic(message.name, response or b"")
            if value is not None:
                logger.info(
                    "B509 %s src=0x%02X ack=%s raw=%s value=%s",
                    register["label"],
                    diagnostic_telegram.source,
                    diagnostic_telegram.slave_ack,
                    response_hex,
                    value,
                )
                force_publish = True
            else:
                logger.warning(
                    "B509 %s response invalid/missing src=0x%02X ack=%s raw=%s",
                    register["label"],
                    diagnostic_telegram.source,
                    diagnostic_telegram.slave_ack,
                    response_hex,
                )

        if _is_setpoint_update(message):
            state.last_setpoint_poll_monotonic = loop_now
            force_publish = True

    return force_publish


def _send_active_poll(
    connection: SerialConnection,
    logger: logging.Logger,
    label: str,
    payload: bytes,
    primary_command: int = 0xB5,
    secondary_command: int = 0x11,
    destination: int = POLL_DEST_ADDR,
) -> bool:
    if connection.send_query(
        source=POLL_SOURCE_ADDR,
        destination=destination,
        primary_command=primary_command,
        secondary_command=secondary_command,
        data=payload,
        prepend_sync=True,
        # A master-slave transaction continues with the slave ACK and reply;
        # don't terminate our master part with SYNC before the slave responds.
        append_sync=False,
    ):
        logger.info("Sent active poll %s", label)
        return True
    return False


def _build_statistics_queries(now: datetime = None) -> list:
    """Build read-only B516 gas-statistics requests for recent billing periods."""
    current = now or datetime.now()
    usage_types = (0x00, 0x03, 0x04)  # all, heating, hot water
    requests = []

    def add(period: int, usage: int, date_value: datetime = None) -> None:
        if date_value is None:
            packed_date = 0
        else:
            # B516 uses the Windows/DOS 16-bit date layout: YYYYYYYMMMMDDDDD.
            packed_date = (date_value.year - 2000) << 9
            if period != 3:  # Month/day bits are unused for yearly statistics.
                packed_date |= (date_value.month << 5) | date_value.day
        payload = bytes(
            [0x10, period, 0xFF, 0xFF, 0x04, usage, packed_date & 0xFF, (packed_date >> 8) & 0xFF]
        )
        requests.append(payload)

    # Lifetime and current day totals.
    for usage in usage_types:
        add(0, usage)
    for usage in usage_types:
        add(1, usage, current)

    # Current and previous eleven months, from the controller's historical table.
    current_month_index = current.year * 12 + current.month - 1
    for month_offset in range(12):
        month_index = current_month_index - month_offset
        year, month_zero_based = divmod(month_index, 12)
        month_date = datetime(year, month_zero_based + 1, 1)
        for usage in usage_types:
            add(2, usage, month_date)

    # Current and previous calendar year.
    for year in (current.year, current.year - 1):
        year_date = datetime(year, 1, 1)
        for usage in usage_types:
            add(3, usage, year_date)

    return requests


def _ensure_serial_connection(
    connection: SerialConnection,
    logger: logging.Logger,
    state: BridgeLoopState,
    loop_now: float,
) -> bool:
    if connection.connected:
        return True

    reconnect_delay = max(connection.config.reconnect_delay, MAIN_LOOP_SLEEP_SECONDS)
    if (loop_now - state.last_serial_connect_attempt_monotonic) < reconnect_delay:
        return False

    state.last_serial_connect_attempt_monotonic = loop_now
    logger.warning("eBUS serial disconnected. Attempting reconnect on %s", connection.config.port)

    if connection.connect():
        logger.info("eBUS serial connection is active again")
        state.last_publish_monotonic = 0.0
        state.last_status_poll_monotonic = 0.0
        state.last_temperature_poll_monotonic = 0.0
        state.last_setpoint_poll_monotonic = 0.0
        return True

    return False


def _bridge_paused_for_adapter_reset(state: BridgeLoopState, loop_now: float) -> bool:
    return loop_now < state.adapter_reset_resume_at_monotonic


def _maybe_reset_adapter(
    connection: SerialConnection,
    reset_controller: AdapterResetController,
    state: BridgeLoopState,
    logger: logging.Logger,
    loop_now: float,
) -> bool:
    if not reset_controller.enabled:
        return False

    if state.consecutive_idle_disconnects < ADAPTER_RESET_AFTER_IDLE_DISCONNECTS:
        return False

    if not reset_controller.can_reset(loop_now):
        logger.warning(
            "Adapter reset skipped due to cooldown, %.1fs remaining",
            reset_controller.seconds_until_reset_allowed(loop_now),
        )
        return False

    if reset_controller.reset(
        f"{state.consecutive_idle_disconnects} consecutive idle disconnects after no eBUS activity"
    ):
        state.adapter_reset_resume_at_monotonic = loop_now + reset_controller.config.settle_seconds
        state.consecutive_idle_disconnects = 0
        state.last_serial_connect_attempt_monotonic = loop_now
        state.last_publish_monotonic = 0.0
        state.last_status_poll_monotonic = 0.0
        state.last_temperature_poll_monotonic = 0.0
        state.last_setpoint_poll_monotonic = 0.0
        return True

    return False


def _run_maintenance_cycle(
    connection: SerialConnection,
    parser: TheliaParser,
    aggregator: DataAggregator,
    mqtt_client: HAMqttClient,
    reset_controller: AdapterResetController,
    state: BridgeLoopState,
    logger: logging.Logger,
    loop_now: float,
) -> None:
    idle_seconds = connection.seconds_since_last_activity(loop_now)
    if idle_seconds is not None and idle_seconds >= SERIAL_IDLE_RECONNECT_SECONDS:
        state.consecutive_idle_disconnects += 1
        logger.warning("No eBUS activity for %.1fs. Recycling serial connection.", idle_seconds)
        connection.disconnect()
        _maybe_reset_adapter(connection, reset_controller, state, logger, loop_now)
        return

    try:
        telegrams = connection.read_telegrams()
    except Exception:
        logger.exception("Unexpected failure while reading eBUS traffic")
        connection.disconnect()
        return

    force_publish = _process_telegrams(telegrams, parser, logger, loop_now, state)
    sensors = aggregator.get_all_sensors()

    if force_publish:
        if _publish_sensors_safe(mqtt_client, sensors, logger, "live update"):
            state.last_publish_monotonic = loop_now

    if (loop_now - state.last_publish_monotonic) >= PUBLISH_INTERVAL_SECONDS:
        if _publish_sensors_safe(mqtt_client, sensors, logger, "periodic refresh"):
            state.last_publish_monotonic = loop_now

    if (loop_now - state.last_mqtt_healthcheck_monotonic) >= MQTT_HEALTHCHECK_INTERVAL_SECONDS:
        try:
            if mqtt_client.publish_healthcheck():
                state.last_mqtt_healthcheck_monotonic = loop_now
        except Exception:
            logger.exception("MQTT healthcheck failed unexpectedly")
            try:
                mqtt_client.restart("healthcheck exception")
            except Exception:
                logger.exception("MQTT restart after healthcheck exception also failed")

    status_age_s = _sensor_value(sensors, "boiler.status_last_update_s")
    status_stale = bool(_sensor_value(sensors, "boiler.status_stale"))

    should_poll_status = (
        status_stale
        or status_age_s is None
        or (
            isinstance(status_age_s, (int, float))
            and status_age_s > STATUS_STALE_THRESHOLD_SECONDS
        )
    )
    regular_poll_sent = False
    if should_poll_status and (loop_now - state.last_status_poll_monotonic) >= STATUS_POLL_INTERVAL_SECONDS:
        if _send_active_poll(connection, logger, "B511/00", STATUS_QUERY_TYPE_0):
            state.last_status_poll_monotonic = loop_now
            regular_poll_sent = True

    if (loop_now - state.last_temperature_poll_monotonic) >= TEMPERATURE_POLL_INTERVAL_SECONDS:
        if _send_active_poll(connection, logger, "B511/01", STATUS_QUERY_TYPE_1):
            state.last_temperature_poll_monotonic = loop_now
            regular_poll_sent = True

    setpoint_poll_due = (
        loop_now - state.last_setpoint_poll_monotonic
    ) >= SETPOINT_POLL_INTERVAL_SECONDS
    if setpoint_poll_due:
        if _send_active_poll(connection, logger, "B511/02 setpoints", STATUS_QUERY_TYPE_2):
            state.last_setpoint_poll_monotonic = loop_now
            regular_poll_sent = True

    if (
        not regular_poll_sent
        and (loop_now - state.last_mipro_b524_poll_monotonic) >= MIPRO_B524_POLL_INTERVAL_SECONDS
    ):
        destination, query, label = MIPRO_B524_QUERIES[state.mipro_b524_query_index]
        if _send_active_poll(
            connection,
            logger,
            label,
            query,
            secondary_command=0x24,
            destination=destination,
        ):
            state.last_mipro_b524_poll_monotonic = loop_now
            state.mipro_b524_query_index = (state.mipro_b524_query_index + 1) % len(MIPRO_B524_QUERIES)
            regular_poll_sent = True

    if not state.statistics_cycle_queries and loop_now >= state.next_statistics_refresh_monotonic:
        state.statistics_cycle_queries = _build_statistics_queries()
        state.statistics_query_index = 0

    if (
        not regular_poll_sent
        and state.statistics_cycle_queries
        and (loop_now - state.last_statistics_poll_monotonic) >= STATISTICS_POLL_INTERVAL_SECONDS
    ):
        query_index = state.statistics_query_index
        payload = state.statistics_cycle_queries[query_index]
        label = f"B516 fuel statistics {query_index + 1}/{len(state.statistics_cycle_queries)}"
        sent = _send_active_poll(
            connection,
            logger,
            label,
            payload,
            secondary_command=0x16,
        )
        state.last_statistics_poll_monotonic = loop_now
        if sent:
            state.statistics_query_index += 1
            if state.statistics_query_index >= len(state.statistics_cycle_queries):
                state.statistics_query_index = 0
                state.statistics_cycle_queries = []
                state.next_statistics_refresh_monotonic = loop_now + STATISTICS_REFRESH_INTERVAL_SECONDS


def main():
    logger = logging.getLogger("Main")
    logger.info("Starting Thelia eBUS bridge (active polling mode)")

    ebus_config = ConnectionConfig(port=SERIAL_PORT, baudrate=2400)
    connection = SerialConnection(ebus_config)

    parser = TheliaParser()
    aggregator = DataAggregator(
        state_file=RUNTIME_STATE_FILE,
        flame_debounce_seconds=FLAME_DEBOUNCE_SECONDS,
        status_stale_threshold_seconds=STATUS_STALE_THRESHOLD_SECONDS,
    )

    mqtt_client = HAMqttClient(MQTT_BROKER, MQTT_PORT, MQTT_USER, MQTT_PASS)
    mqtt_client.connect()
    reset_controller = AdapterResetController(
        AdapterResetConfig(
            command=ADAPTER_RESET_COMMAND,
            cooldown_seconds=ADAPTER_RESET_COOLDOWN_SECONDS,
            settle_seconds=ADAPTER_RESET_SETTLE_SECONDS,
            timeout_seconds=ADAPTER_RESET_TIMEOUT_SECONDS,
        )
    )

    parser.register_callback(aggregator.update)

    logger.info("System running. Monitoring traffic, polling stale data and auto-recovering after bus silence.")
    if reset_controller.enabled:
        logger.info(
            "Adapter hardware reset hook enabled after %s idle disconnects (cooldown %.0fs, settle %.0fs)",
            ADAPTER_RESET_AFTER_IDLE_DISCONNECTS,
            ADAPTER_RESET_COOLDOWN_SECONDS,
            ADAPTER_RESET_SETTLE_SECONDS,
        )
    state = BridgeLoopState()

    try:
        while True:
            loop_now = time.monotonic()

            if _bridge_paused_for_adapter_reset(state, loop_now):
                time.sleep(MAIN_LOOP_SLEEP_SECONDS)
                continue

            if not _ensure_serial_connection(connection, logger, state, loop_now):
                time.sleep(MAIN_LOOP_SLEEP_SECONDS)
                continue

            _run_maintenance_cycle(
                connection,
                parser,
                aggregator,
                mqtt_client,
                reset_controller,
                state,
                logger,
                loop_now,
            )
            time.sleep(MAIN_LOOP_SLEEP_SECONDS)

    except KeyboardInterrupt:
        logger.info("Stopping...")
    finally:
        mqtt_client.disconnect()
        connection.disconnect()


if __name__ == "__main__":
    main()
