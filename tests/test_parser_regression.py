#!/usr/bin/env python3
"""Regression tests for parser/aggregator edge cases."""

import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from ebus_core.telegram import EbusTelegram
from thelia.parser import DataAggregator, ParsedMessage


def _make_message(
    name: str,
    data: bytes,
    resp: bytes,
    ts: datetime,
    primary: int,
    secondary: int,
    query_data=None,
    source: int = 0x08,
    destination: int = 0x10,
):
    telegram = EbusTelegram(
        source=source,
        destination=destination,
        primary_command=primary,
        secondary_command=secondary,
        data=data,
        response_data=resp,
        timestamp=ts.timestamp(),
    )
    return ParsedMessage(
        name=name,
        timestamp=ts,
        source=telegram.source,
        destination=telegram.destination,
        source_name="mipro" if source == 0x10 else "boiler",
        dest_name="mipro" if destination == 0x10 else "boiler",
        command=(primary, secondary),
        query_data=query_data or {},
        response_data={},
        units={},
        raw_telegram=telegram,
    )


def _msg_status_q2(ts: datetime, resp: bytes):
    return _make_message(
        name="status_temps",
        data=bytes([0x02]),
        resp=resp,
        ts=ts,
        primary=0xB5,
        secondary=0x11,
        query_data={"query_type": 2},
    )


def _msg_b509_modulation(ts: datetime, value_tenths: int):
    raw = int(value_tenths).to_bytes(2, "little", signed=True)
    return _make_message(
        name="burner_modulation",
        data=bytes([0x0D, 0x2E, 0x00]),
        resp=raw,
        ts=ts,
        primary=0xB5,
        secondary=0x09,
    )


def _msg_status_q0(ts: datetime, ext_status: int):
    # Need at least 8 response bytes for the parser's type-0 branch.
    resp = bytes([0x00, 0x00, 0x10, 0x28, 0x02, 0x00, 0x00, ext_status & 0xFF])
    return _make_message(
        name="status_temps",
        data=bytes([0x00]),
        resp=resp,
        ts=ts,
        primary=0xB5,
        secondary=0x11,
        query_data={"query_type": 0},
    )


def _msg_b504(ts: datetime, resp: bytes):
    return _make_message(
        name="outdoor_status",
        data=bytes([0x00]),
        resp=resp,
        ts=ts,
        primary=0xB5,
        secondary=0x04,
    )


def _msg_b509_from_mipro(ts: datetime, room_temp_half_deg: int):
    return _make_message(
        name="room_temp",
        data=bytes([room_temp_half_deg, 0x00]),
        resp=b"",
        ts=ts,
        primary=0xB5,
        secondary=0x09,
        source=0x10,
        destination=0x08,
    )


def test_b511_q2_byte_one_is_modulation_and_byte_zero_is_mode(tmp_path):
    aggregator = DataAggregator(state_file=str(tmp_path / "runtime_state.json"), flame_debounce_seconds=0)
    now = datetime.now()

    aggregator.update(_msg_status_q2(now, bytes([3])))
    assert aggregator.get_sensor("boiler.burner_modulation_q2") == 3
    assert aggregator.get_sensor("boiler.burner_modulation") is None

    # Captured Status02 payload: mode=3, modulation=20%, byte 4=120.
    aggregator.update(_msg_status_q2(now + timedelta(seconds=1), bytes([3, 20, 0x96, 0x5A, 120, 0x5A])))
    assert aggregator.get_sensor("boiler.burner_modulation_q2") == 3
    assert aggregator.get_sensor("boiler.modulation_demand_percent") == 20
    assert aggregator.get_sensor("boiler.burner_modulation") is None
    assert aggregator.get_sensor("boiler.burner_power_percent") is None
    assert aggregator.get_sensor("boiler.modulation_source") == "B511_Q2_B1"
    assert aggregator.get_sensor("boiler.modulation_raw_hex") == "0x14"


def test_modulation_source_and_raw_hex_updates(tmp_path):
    aggregator = DataAggregator(state_file=str(tmp_path / "runtime_state.json"), flame_debounce_seconds=0)
    now = datetime.now()

    aggregator.update(_msg_status_q2(now, bytes([3])))
    assert aggregator.get_sensor("boiler.modulation_source") == "unknown"

    aggregator.update(_msg_b509_modulation(now + timedelta(seconds=1), 533))
    assert aggregator.get_sensor("boiler.modulation_demand_percent") == 53.3
    assert aggregator.get_sensor("boiler.burner_modulation") is None
    assert aggregator.get_sensor("boiler.modulation_source") == "B509_0D2E00"
    assert aggregator.get_sensor("boiler.modulation_raw_hex") == "0x0215"


def test_burner_start_window_counters(tmp_path):
    aggregator = DataAggregator(state_file=str(tmp_path / "runtime_state.json"), flame_debounce_seconds=0)
    now = datetime.now()

    event_times = [
        now - timedelta(days=8),   # outside 7d
        now - timedelta(days=3),   # inside 7d
        now - timedelta(hours=3),  # inside 24h
        now,                       # inside 24h
    ]

    aggregator.update(_msg_status_q0(event_times[0] - timedelta(seconds=1), ext_status=0x00))
    for ev in event_times:
        aggregator.update(_msg_status_q0(ev, ext_status=0x81))  # flame+heating
        aggregator.update(_msg_status_q0(ev + timedelta(seconds=1), ext_status=0x00))

    sensors = aggregator.get_all_sensors()
    assert sensors["boiler.burner_starts_24h"]["value"] == 2
    assert sensors["boiler.burner_starts_7d"]["value"] == 3
    assert sensors["boiler.burner_starts_today"]["value"] >= 1


def test_status_stale_and_ages(tmp_path):
    aggregator = DataAggregator(
        state_file=str(tmp_path / "runtime_state.json"),
        flame_debounce_seconds=0,
        status_stale_threshold_seconds=10,
    )
    now = datetime.now()

    old = now - timedelta(seconds=30)
    aggregator.update(_msg_status_q0(old, ext_status=0x00))
    aggregator.update(_msg_status_q2(old + timedelta(seconds=1), bytes([22])))

    stale_view = aggregator.get_all_sensors()
    assert stale_view["boiler.status_stale"]["value"] is True
    assert stale_view["boiler.modulation_last_update_s"]["value"] >= 20
    assert stale_view["boiler.ebus_last_seen_s"]["value"] >= 20

    aggregator.update(_msg_status_q0(datetime.now(), ext_status=0x00))
    fresh_view = aggregator.get_all_sensors()
    assert fresh_view["boiler.status_stale"]["value"] is False


def test_modulation_comes_from_b511_q2_with_b509_fallback(tmp_path):
    aggregator = DataAggregator(state_file=str(tmp_path / "runtime_state.json"), flame_debounce_seconds=0)
    now = datetime.now()

    # B504 byte 0 is clock status and must not be used as modulation.
    aggregator.update(_msg_b504(now, bytes([8])))
    assert aggregator.get_sensor("boiler.burner_modulation") is None
    assert aggregator.get_sensor("boiler.modulation_source") == "unknown"

    # B511 Q2 byte 0 is mode (commonly 3); byte 1 contains modulation.
    aggregator.update(_msg_status_q2(now + timedelta(seconds=2), bytes([3, 20, 0, 0, 0, 0])))
    assert aggregator.get_sensor("boiler.modulation_demand_percent") == 20
    assert aggregator.get_sensor("boiler.burner_modulation") is None
    assert aggregator.get_sensor("boiler.burner_modulation_q2") == 3
    assert aggregator.get_sensor("boiler.modulation_source") == "B511_Q2_B1"

    # B509 D.2E00 remains a fallback on models which answer that register.
    aggregator.update(_msg_b509_modulation(now + timedelta(seconds=3), 350))
    assert aggregator.get_sensor("boiler.modulation_demand_percent") == 35
    assert aggregator.get_sensor("boiler.burner_modulation") is None
    assert aggregator.get_sensor("boiler.burner_power_percent") is None
    assert aggregator.get_sensor("boiler.modulation_source") == "B509_0D2E00"

def test_modulation_demand_does_not_claim_actual_burner_power(tmp_path):
    aggregator = DataAggregator(state_file=str(tmp_path / "runtime_state.json"), flame_debounce_seconds=0)
    now = datetime.now()

    aggregator.update(_msg_b509_modulation(now, 420))
    assert aggregator.get_sensor("boiler.modulation_demand_percent") == 42
    assert aggregator.get_sensor("boiler.burner_modulation") is None
    assert aggregator.get_sensor("boiler.burner_power_percent") is None


def test_mipro_room_temperature_is_published(tmp_path):
    aggregator = DataAggregator(state_file=str(tmp_path / "runtime_state.json"), flame_debounce_seconds=0)
    now = datetime.now()

    aggregator.update(_msg_b509_from_mipro(now, 43))
    assert aggregator.get_sensor("boiler.room_temperature") == 21.5
    assert aggregator.get_sensor("mipro.room_temperature") == 21.5
