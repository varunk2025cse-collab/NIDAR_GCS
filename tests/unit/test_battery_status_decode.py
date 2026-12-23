"""BATTERY_STATUS: per-pack battery detail, every "unknown" kept unknown.

Built from real pymavlink messages. The SYS_STATUS battery the safety checks
read is a separate stream and is not touched by any of this.
"""

from __future__ import annotations

from pymavlink.dialects.v20 import common as M

from app.core.config import ConnectionConfig, DroneConfig, DroneRole
from app.drone import telemetry_validation as tv
from app.drone.pymavlink_adapter import STREAMS, PymavlinkArduPilotAdapter, decode_battery_status
from app.drone.state import DroneState
from app.drone.types import BatteryStatus

NONE10 = [65535] * 10


def _msg(voltages=NONE10, *, bid=0, temp=32767, current=-1, consumed=-1, energy=-1, remaining=-1,
         time_remaining=0, charge=0, ext=(0, 0, 0, 0), fault=0, func=0, kind=0, mode=0):
    return M.MAVLink_battery_status_message(
        bid, func, kind, temp, list(voltages), current, consumed, energy, remaining,
        time_remaining, charge, list(ext), mode, fault,
    )


def test_battery_status_is_requested() -> None:
    assert M.MAVLINK_MSG_ID_BATTERY_STATUS in {i for i, _ in STREAMS}


def test_individual_cells_are_cells() -> None:
    b = decode_battery_status(_msg([4012, 4020, 4008, 4015] + [65535] * 6, current=1420,
                                   consumed=812, energy=4320, remaining=63, temp=3150,
                                   time_remaining=540, charge=1, kind=1, func=1))
    assert b.cell_voltages_v == (4.012, 4.02, 4.008, 4.015)
    assert b.pack_voltage_v == 16.055
    assert b.current_a == 14.2
    assert b.consumed_mah == 812.0
    assert abs(b.consumed_wh - 120.0) < 1e-9          # 4320 hJ = 432 kJ = 120 Wh
    assert b.remaining_percent == 63.0
    assert b.temperature_c == 31.5
    assert b.time_remaining_s == 540.0
    assert b.charge_state == "OK"
    assert b.battery_type == "LIPO"
    assert b.function == "ALL"


def test_ardupilot_pack_total_is_never_shown_as_a_cell() -> None:
    # No cell monitor: ArduPilot writes the total (15.62 V) into cell 1.
    b = decode_battery_status(_msg([15620] + [65535] * 9))
    assert b.cell_voltages_v is None
    assert b.pack_voltage_v == 15.62


def test_pack_above_65_v_split_across_fields() -> None:
    b = decode_battery_status(_msg([65534, 10466] + [65535] * 8))
    assert b.cell_voltages_v is None
    assert b.pack_voltage_v == 76.0


def test_unknown_sentinels_stay_unknown() -> None:
    b = decode_battery_status(_msg())
    for field in ("pack_voltage_v", "cell_voltages_v", "current_a", "consumed_mah", "consumed_wh",
                  "remaining_percent", "temperature_c", "time_remaining_s", "charge_state",
                  "function", "battery_type", "mode"):
        assert getattr(b, field) is None, field
    assert b.faults == ()


def test_extension_cells_and_faults() -> None:
    b = decode_battery_status(_msg([3900] * 10, ext=(3901, 3902, 0, 0), fault=1 | 16))
    assert b.cell_voltages_v is not None and len(b.cell_voltages_v) == 12
    assert b.faults == ("DEEP_DISCHARGE", "OVER_TEMPERATURE")


def test_adapter_publishes_and_battery_topic_is_untouched() -> None:
    cfg = DroneConfig(drone_id="D1", role=DroneRole.SCOUT, system_id=1,
                      connection_endpoint="serial://COM12:115200")
    a = PymavlinkArduPilotAdapter(cfg, ConnectionConfig())
    a._on_BATTERY_STATUS(_msg([15620] + [65535] * 9, bid=1, current=900))
    assert a._topics["battery_status"].last.battery_id == 1
    assert a._topics["battery"].last is None, "SYS_STATUS battery stays the only safety source"


def test_validation_drops_implausible_fields_only() -> None:
    bad = BatteryStatus(0, 400.0, (4.0, 9.9), -1e6, -5.0, None, 140.0, 400.0, None, None, None,
                        None, None)
    v = tv.check_battery_status(bad).value
    assert v is not None
    assert v.pack_voltage_v is None and v.cell_voltages_v is None and v.current_a is None
    assert v.consumed_mah is None and v.remaining_percent is None and v.temperature_c is None


def _state() -> DroneState:
    return DroneState(drone_id="D1", role=DroneRole.SCOUT, system_id=1, component_id=1,
                      endpoint="serial://COM12:115200")


def test_snapshot_reports_each_pack_with_freshness(policy) -> None:
    from app.core.freshness import TimedValue

    s = _state()
    snap = s.snapshot(policy)
    assert snap["telemetry"]["battery_status"]["status"] == "NO_DATA"
    assert snap["battery_packs"] == []
    for bid, volts in ((1, 22.1), (0, 15.6)):
        holder = s.battery_packs.setdefault(bid, TimedValue())
        holder.set(decode_battery_status(_msg([int(volts * 1000)] + [65535] * 9, bid=bid)))
    snap = s.snapshot(policy)
    assert snap["telemetry"]["battery_status"]["battery_id"] == 0, "primary = lowest id"
    assert snap["telemetry"]["battery_status"]["value"]["pack_voltage_v"] == 15.6
    assert [p["battery_id"] for p in snap["battery_packs"]] == [0, 1]
    assert all(p["status"] == "FRESH" for p in snap["battery_packs"])
    s.on_link_lost()
    packs = s.snapshot(policy)["battery_packs"]
    assert all(p["status"] == "NO_DATA" and p["value"] is None for p in packs)
