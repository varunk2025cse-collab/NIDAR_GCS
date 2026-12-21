# Connecting a real ArduPilot drone over USB (Windows 11)

This guide connects **one** flight controller (D1) to RescueSwarm by USB and
shows its telemetry in the Fleet screen. D2 and D3 are added the same way
later. Nothing here flies, arms or moves the aircraft.

> **Safety first.** Remove all propellers before you power the aircraft.
> Keep the RC transmitter on, bound and with a kill switch. For a strict
> receive-only session, use the setting in Step 6; it disables all outbound
> MAVLink packets, including telemetry requests.

---

## What you need

- The flight controller (PX4 firmware) with its USB cable. Use a data cable;
  some cables only charge.
- A power source for the aircraft, or USB power for a bench test.
- QGroundControl (to set the system ID), Python 3.11+ and Node.js already set
  up for this repository (see [WINDOWS_ONE_CLICK_STARTUP.md](WINDOWS_ONE_CLICK_STARTUP.md)).
- PostgreSQL with administrator (superuser) access, to create the bench database once.

---

## Step 1 — Set the aircraft's MAVLink system ID (QGroundControl)

Each aircraft has a number, its **system ID**. The GCS uses it to check it is
talking to the aircraft it thinks it is.

| Aircraft | Role | `SYSID_THISMAV` |
|---|---|---|
| D1 | scout | 1 |
| D2 | scout | 2 |
| D3 | delivery | 3 |

1. Open QGroundControl and plug in the flight controller by USB.
2. **Vehicle Setup → Parameters**, search `SYSID_THISMAV`, set it to **1** for D1.
3. Reboot the flight controller (**Tools → Reboot Vehicle**).
4. **Close QGroundControl completely** (also from the system tray).

**Why close QGroundControl?** A COM port can be open in only one program at a
time. While QGroundControl holds it, RescueSwarm sees *PORT BUSY* and cannot
connect. The same applies to Mission Planner, MAVProxy and serial terminals.

A system ID is only a setting, so it is not proof of *which* physical board
you have. Step 7 records the board's hardware UID for that.

## Step 2 — Find the COM port

1. Plug the flight controller in by USB.
2. Open **Device Manager** (right-click Start) → **Ports (COM & LPT)**.
3. Note the port, e.g. `PX4 FMU (COM3)` → **COM3**. Unplug and replug to see
   which entry is yours if there are several.

Or let RescueSwarm list them (it opens nothing):

```powershell
.venv\Scripts\python.exe -m scripts.bench_env ports
```

Ports that are not mapped to an aircraft are listed as *will NOT be used*. The
GCS never picks a port by itself.

## Step 3 — The bench database (once)

Hardware sessions use their **own** database, never `nidar_gcs` (development)
or `nidar_gcs_test`. That keeps real test records separate, and keeps the demo
accounts — whose password is published — away from real aircraft. The
RescueSwarm user cannot install PostGIS itself, so an administrator does
step 3a.

**3a. As the PostgreSQL superuser, in pgAdmin** (two Query Tool windows —
`\c` is a psql command and does not work in pgAdmin):

1. Query Tool on the **postgres** database:
   `CREATE DATABASE rescueswarm_bench OWNER gcs;`
2. Refresh *Databases*, select **rescueswarm_bench**, open a new Query Tool on it:
   `CREATE EXTENSION postgis;`
3. In the same window, verify:
   `SELECT current_database(), postgis_full_version();`

(With `psql -U postgres` instead: the same two statements with
`\c rescueswarm_bench` between them.)

**3b. Create the tables and your own admin account** (after step 4 has written
`.env`, because both commands read it):

```powershell
.venv\Scripts\python.exe -m alembic upgrade head   # not alembic.exe: Smart App Control blocks it
.venv\Scripts\python.exe -m scripts.bootstrap --username <your-name>
```

The password is asked for and never shown. In bench mode no demo accounts are
created. Never use the demo `commander` / `operator` / `observer` logins for
hardware.

## Step 4 — Create the bench `.env`

Put the bench database URL in a text file (so it never appears in your shell
history), for example `C:\Users\<you>\bench-db.txt`:

```
postgresql+asyncpg://gcs:<password>@localhost:5432/rescueswarm_bench
```

Then:

```powershell
.venv\Scripts\python.exe -m scripts.bench_env init --d1-port COM3 --database-url-file C:\Users\<you>\bench-db.txt
```

This writes `.env` with:

- `ENVIRONMENT=bench` and random secrets (`SECRET_KEY`, companion keys,
  gateway password), which are **not printed**;
- `DRONE_D1_CONNECTION=serial://COM3:57600`, D2 and D3 **disabled**;
- the identity probe on and fail-closed.

It refuses to overwrite an existing `.env` and refuses a development database.
Delete the URL text file afterwards. `.env` is in `.gitignore`; never commit it.

Then run step 3b, and check everything:

```powershell
.venv\Scripts\python.exe -m scripts.bench_env check
```

All lines should be `[ OK ]`. A `[WARN]` about the hardware UID is expected
until step 7.

**Baud rate:** over USB PX4 accepts 57600 or 115200 (the port is virtual).
Over a SiK telemetry radio use the radio's rate, usually 57600.

## Step 5 — Optional: listen first (read-only diagnostic)

With the GCS **stopped** and QGroundControl closed:

```powershell
.venv\Scripts\python.exe -m scripts.hw_diagnose
```

It opens the port, **listens** for 10 seconds and sends nothing. It reports:
heartbeats and system ID, autopilot type, armed state, telemetry heard, and
whether any other aircraft appears on this port. To test unplug/replug:

```powershell
.venv\Scripts\python.exe -m scripts.hw_diagnose --watch D1
```

## Step 6 — Start RescueSwarm

Double-click **`START_RESCUESWARM.bat`** (or run `.\START_RESCUESWARM.ps1`).
See [WINDOWS_ONE_CLICK_STARTUP.md](WINDOWS_ONE_CLICK_STARTUP.md). Sign in with
the account from step 3b and open **Fleet → D1**.

### Strict receive-only mode

The default pymavlink connection requests telemetry rates, autopilot version,
and home position. To transmit **no MAVLink packets at all**, set the
receive-only override in the same PowerShell session before starting:

```powershell
$env:CONNECTION__RECEIVE_ONLY = "true"
.\START_RESCUESWARM.ps1 -NoBrowser -SkipBuild
Remove-Item Env:\CONNECTION__RECEIVE_ONLY
```

In this mode, the GCS passively listens for the vehicle heartbeat and telemetry.
It does not request telemetry rates, autopilot version, home position, or
parameters; it also refuses command, mission/fence, and heartbeat transmission.
As a result, firmware/board details, sensor readings, or pre-arm text that the
flight controller does not broadcast on its own may be unavailable or stale.
The receive-only setting applies to the backend process started by that
PowerShell session and is not written to `.env`.

## Step 7 — Confirm it is really the aircraft

On **Fleet → D1**:

1. The card goes *IDENTIFYING* → **CONNECTED**, identity **VERIFIED**.
2. **Link & identity**: system ID shows *1 configured · 1 observed*; port shows `COM3 @ 57600`.
3. Copy the **Hardware UID** into `.env` as `DRONE_D1_HARDWARE_UID=<uid>` and
   restart. From now on a different board on that port is **rejected**.
4. **Telemetry**: battery % matches QGroundControl's, attitude follows when you
   tilt the aircraft by hand, heading follows rotation, armed = false,
   in air = false.
5. Unplug the USB cable: within about 3 s the link is **DEGRADED**, within about
   10 s **DISCONNECTED**, and every value goes to **NO DATA** (never a frozen
   number). Plug it back in: it reconnects on its own.

Then continue with [PX4_BENCH_VALIDATION.md](PX4_BENCH_VALIDATION.md).

## What the Fleet screen tells you

| Shown | Meaning | What to do |
|---|---|---|
| NOT CONFIGURED | Disabled in `.env` (`DRONE_Dn_ENABLED=false`) | Give it a port and enable it |
| PORT NOT FOUND | The COM port does not exist | Cable, power, Device Manager, port number |
| PORT BUSY | Another program holds the port | Close QGroundControl / Mission Planner / MAVProxy; leftover processes: `.\STOP_RESCUESWARM.ps1 -CleanupStrays` |
| NO HEARTBEAT | Port opens but no MAVLink | Boot finished? Right port? Baud rate? |
| CONNECTING / IDENTIFYING | Probe listening for the aircraft | Wait up to ~15 s |
| IDENTITY REJECTED | A different system ID or hardware UID answered | Fix `SYSID_THISMAV` or the port mapping; commands stay blocked |
| CONNECTED + VERIFIED | Heartbeat heard, system ID matched, telemetry flowing | — |
| DEGRADED | Telemetry has gone quiet for ~3 s | Check cable / radio |
| DISCONNECTED | No contact for ~10 s; values are NO DATA | GCS keeps retrying |
| STALE (per value) | That value is older than its freshness limit | — |

A green CONNECTED never comes from a port merely opening: it needs a real
heartbeat, a matching system ID and the MAVSDK link up.

## Troubleshooting

- **PORT BUSY although QGroundControl is closed:** check the system tray; then
  `.\STOP_RESCUESWARM.ps1 -CleanupStrays` (stops leftover `mavsdk_server.exe`
  from this project only).
- **PORT NOT FOUND:** a charge-only cable, a driver missing (Device Manager
  shows a yellow triangle), or the port number changed after replugging into
  another USB socket. Update `DRONE_D1_CONNECTION`.
- **NO HEARTBEAT:** wait for the flight controller to finish booting; try
  115200; make sure the port is the flight controller and not a GPS or radio.
- **IDENTITY REJECTED (system id mismatch):** `SYSID_THISMAV` is not 1 on D1, or
  D1 is plugged into the port mapped to another aircraft.
- **`bench_env check` fails on SECRET_KEY / keys:** regenerate `.env` (move the
  old one aside) — bench mode refuses placeholder secrets by design.
- Backend log: `run\backend.out.log` (no secrets are written there).

## Windows blocked mavsdk_server

Symptom: Fleet shows **"Windows blocked the MAVLink service"** (cause
`MAVSDK_BLOCKED`), the backend log shows `WinError 4551 ... Application
Control policy has blocked this file`, or the launcher stops at step 1.

Why: the GCS talks MAVLink through `mavsdk_server.exe`, which ships inside the
`mavsdk` Python package and is **not digitally signed**. When Windows 11
**Smart App Control** is on, it refuses to run unsigned programs. The
aircraft is still heard by the identity probe, but the GCS cannot attach, so
it correctly stays not connected.

Check: Windows Security → App & browser control → Smart App Control.

Options (a decision for the computer's owner, not something the GCS does):

1. **Dedicated ground-station laptop:** set Smart App Control to *Off*. On
   many Windows 11 builds it cannot be switched back on without resetting
   Windows, so decide deliberately.
2. **Keep Smart App Control on:** the GCS needs a link layer that does not
   depend on the unsigned binary (a pymavlink-based adapter; see
   docs/REAL_HARDWARE_VALIDATION_LOG.md for status).

## Shutting down safely

1. Make sure the aircraft is **disarmed** (props are off anyway).
2. Run `.\STOP_RESCUESWARM.ps1`. It stops the backend and its MAVSDK
   processes and frees the COM port. It sends nothing to the aircraft.
3. Unplug the USB cable / power down the aircraft.

**Never stop the GCS while an aircraft is flying:** PX4 would treat it as a
lost data link and run its failsafe.
