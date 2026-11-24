# Telemetry reference

Every value the console shows comes from a PX4 telemetry stream received over
MAVSDK. Nothing is interpolated, predicted or defaulted. A field is FRESH,
STALE or NO_DATA, and those three are never merged.

## Streams

| Stream (MAVSDK) | DroneState field | Card fields | Validation |
|---|---|---|---|
| `telemetry.position()` | `position` | `latitude`, `longitude`, `altitude_relative_m`, `position_status` (AMSL in Fleet) | `check_position` |
| `telemetry.velocity_ned()` | `velocity` | `ground_speed_mps`, `vertical_speed_mps`, `speed_status` | `check_velocity` |
| `telemetry.attitude_euler()` | `attitude` | roll, pitch (Fleet) | `check_attitude` |
| `telemetry.heading()` | `heading` | `heading_deg`, `heading_status` | `check_heading` |
| `telemetry.battery()` | `battery` | `battery_percent`, `battery_voltage_v`, `battery_status` | `check_battery` |
| `telemetry.gps_info()` | `gps` | `gps_fix`, `satellites`, `gps_status` | `check_gps` |
| `telemetry.health()` | `health` | Fleet health list | `check_health` |
| `telemetry.armed()` | `armed` | `armed`, `armed_status` | `check_flag` |
| `telemetry.in_air()` | `in_air` | `in_air`, `in_air_status` | `check_flag` |
| `telemetry.flight_mode()` | `flight_mode` | `flight_mode`, `flight_mode_status` | `check_label` |
| `telemetry.landed_state()` | `landed_state` | `landed_state`, `landed_state_status` | `check_label` |
| `telemetry.home()` | `home` | Fleet freshness table | `check_position` |
| `mission.mission_progress()` | `mission_progress` | Fleet freshness table | `check_mission_progress` |
| `telemetry.status_text()` | event log | `MISSION_EVENT` | — |

MAVSDK-Python 3.x reports battery as 0–100 %; the GCS does not rescale it.

Requested rates (`TELEMETRY_RATES__*`): position 4 Hz, velocity 2 Hz,
attitude 2 Hz, battery 1 Hz, GPS 1 Hz, health 1 Hz, landed state 1 Hz,
home 0.2 Hz. PX4 grants rates best-effort. A refused rate request is logged and
tolerated (`tolerate_rate_failures`).

## Plausibility bounds

From `app/drone/telemetry_validation.py`. A rejected sample is **not** stored.
The field's previous value is cleared, so the field shows NO_DATA rather than an
older reading that looks current.

| Check | Rejects |
|---|---|
| Position | NaN or ±inf; latitude outside ±90 or longitude outside ±180; exactly (0, 0), the uninitialised-GPS signature. Relative altitude outside −1000…10000 m or AMSL outside −500…12000 m drops **that altitude** to None and keeps the fix. |
| Velocity | Any component non-finite or beyond ±150 m/s. |
| Attitude | Roll outside ±180°, pitch outside ±90°, yaw outside ±360°, or non-finite. |
| Heading | Non-finite, or outside −360…720°. Accepted values are normalised to 0–360°. |
| Battery | Never rejects the whole report. Each unusable field (percent outside 0–100, voltage outside 0–100 V, current beyond ±1000 A, temperature outside −60…150 °C, consumed capacity outside 0–1000 Ah, non-finite) becomes None, so a missing percentage raises its own alert instead of hiding behind a stale one. |
| GPS | Fix type not an integer 0–8, or satellites not an integer 0–100. Booleans are not accepted as integers. Implausible accuracies become None. |
| Flags (armed, in air) | Anything that is not a real `bool`. |
| Labels (flight mode, landed state) | Empty or non-string values. |
| Mission progress | Negative counts, or current greater than total. |

A rejected sample still counts as contact: the link is alive, the data was bad.
Rejections are counted per stream in `rejected_samples`, with the latest in
`last_rejection`, both shown in the Fleet link panel. The first rejection and
every 100th are logged.

## Freshness

Each value is a `TimedValue` (value, monotonic receive time, wall-clock time).
`FreshnessPolicy` classifies its age:

| Stream | FRESH up to | STALE up to | then |
|---|---|---|---|
| Position, attitude, velocity | 2 s | 10 s | NO_DATA |
| Battery, GPS, flight mode | 5 s | 30 s | NO_DATA |
| Health | 10 s | 60 s | NO_DATA |
| Armed, in air, landed state | 5 s | 30 s | NO_DATA (these use flight mode's limits) |
| Anything else | 5 s | 30 s | NO_DATA |

The limits are configurable under `FRESHNESS__*` (for example `FRESHNESS__POSITION_STALE_S`).

- **Link loss** (`DISCONNECTED` / `ERROR`) clears every value immediately. The last position is kept as `last_known_position` and is always labelled as last known.
- **NO_DATA** means nothing usable has been received, or it has aged out. It is never shown as zero.
- **STALE** values are shown with their status chip, never as live.
- No command is authorised on telemetry older than `SAFETY__COMMAND_REQUIRES_TELEMETRY_AGE_S` (5 s).

## Where it reaches the console

`TelemetryService` publishes a full aircraft card as `TELEMETRY_UPDATED` on the
FLEET channel. The console also receives a `FLEET_SNAPSHOT` every second. A
frame-sequence gap makes the console re-sync from REST instead of guessing.
