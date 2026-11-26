# RescueSwarm GCS — Operator User Guide

*Plain-English guide for running the ground station on your own.*
*Written 25 November 2026. Fleet: ArduPilot drones D1, D2, D3.*

---

## Read this first — what works today and what does not

| You can do this today | You cannot do this yet |
|---|---|
| Connect a drone by USB and see its live state | **Fly** a drone from the GCS |
| Check the drone is the right one (identity) | **Start a mission** (the Launch button will refuse) |
| Read the drone's safety settings (read-only) | Send any command (arm, take off, return home, land, hold) |
| Plan a mission: draw the area, sectors, paths, geofence | Upload missions or a geofence to the drone |
| Run the preflight check and see what is blocking | Drop a payload |
| See alerts, events and the audit log | Use cameras or live survivor detection (no hardware yet) |

**Why:** the drones run ArduPilot, and the GCS has only been proven for
*watching* ArduPilot so far. Every command is switched off until it has been
built and tested on the bench, step by step (see
`ARDUPILOT_MIGRATION_PLAN.md`). The console shows this: command buttons are
greyed out with the reason.

**Until then, the RC transmitter (and your safety pilot) is the only way to
control a drone.**

---

## 1. Safety rules (always)

1. **Propellers OFF** for all bench work. Look before you plug in.
2. Keep the **RC transmitter** on, bound, with a kill switch.
3. **Close QGroundControl / Mission Planner** before starting RescueSwarm.
   Only one program can use a USB port at a time.
4. Never change drone settings (parameters) unless the team has agreed the
   exact change and writes it in `REAL_HARDWARE_VALIDATION_LOG.md`.
5. Never stop the GCS while a drone is flying.
6. If anything looks strange — stop and check. The GCS never guesses.

---

## 2. Words you will see

| Word | Simple meaning |
|---|---|
| **COM port** | The "door" Windows gives a USB device, e.g. COM12. |
| **MAVLink** | The language the drone and the GCS speak. |
| **Heartbeat** | A "I'm alive, I am drone 1" message the drone sends every second. |
| **System ID** | The drone's number: D1 = 1, D2 = 2, D3 = 3 (ArduPilot setting `SYSID_THISMAV`). |
| **Identity verified** | The GCS heard the heartbeat and the number and firmware (ArduPilot) match. |
| **Telemetry** | Live data: mode, armed, attitude, heading, GPS, battery, position. |
| **FRESH / STALE / NO DATA** | Value is current / getting old / not available. NO DATA is never shown as 0. |
| **Pre-arm** | ArduPilot's own checks. While any fails, the drone refuses to arm. |
| **Geofence** | An invisible boundary the drone must not cross. |
| **RTL** | Return To Launch — fly home and land. |

---

## 3. One-time setup of the computer

Done already on this PC. Only needed on a new computer:

1. Install Python 3.11+, Node.js and PostgreSQL with PostGIS.
2. In PowerShell:
   ```powershell
   cd D:\GCS
   py -3.11 -m venv .venv
   .venv\Scripts\python.exe -m pip install -r requirements.txt
   cd frontend; npm ci; cd ..
   ```
3. Create the bench database and `.env` — follow `REAL_DRONE_USB_SETUP.md`
   steps 3–4. Then create your own login:
   ```powershell
   .venv\Scripts\python.exe -m alembic upgrade head
   .venv\Scripts\python.exe -m scripts.bootstrap --username <your-name> --full-name "Your Name"
   ```
   Type the password when asked (nothing shows while typing). **Remember the
   exact username** — it is case-sensitive.

---

## 4. Every session — connect a drone and start the GCS

### Step 1 — Prepare the drone

1. Propellers off. RC transmitter on.
2. Plug the flight controller into the PC with the **USB data cable**.
3. Wait about 20 seconds. The big centre LED flashes (normal when disarmed).

### Step 2 — Check the COM port (only if something changed)

D1 is mapped to **COM12** in `D:\GCS\.env`. To check:

- **Device Manager → Ports (COM & LPT)** → you should see *USB Serial Device (COM12)*, or
- ```powershell
  cd D:\GCS
  .venv\Scripts\python.exe -m scripts.bench_env ports
  ```

If the number changed (e.g. COM13), edit `.env`:
`DRONE_D1_CONNECTION=serial://COM13:115200`, save, and restart the GCS.
The GCS **never** picks a port by itself.

### Step 3 — Start RescueSwarm

Double-click **`D:\GCS\START_RESCUESWARM.bat`**.

It checks everything, starts the GCS and opens the browser. At the end you
should read:

```
[ OK ] D1 CONNECTED, identity verified
RescueSwarm is running.
  Console : http://127.0.0.1:8000/console/
```

If you see `[FAIL]`, read the line — it says what to fix (see section 11).

### Step 4 — Sign in

Open **http://127.0.0.1:8000/console/** and sign in with **your own**
username and password. Never use the demo accounts for real drones.

---

## 5. Validate the drone (do this every time)

Open **Fleet → D1**. Check each line:

| Check | Where | Pass when |
|---|---|---|
| Link | Top of D1 page | **CONNECTED** (green) |
| Identity | Top of D1 page | **IDENTITY VERIFIED** |
| Port | Link & identity tab | `COM12 @ 115200` (your port) |
| System ID | Link & identity tab | `1 configured · 1 observed` |
| Firmware | Link & identity tab | ArduPilot, version shown |
| Armed | Overview tab | **NO** (on the bench it must be NO) |
| Mode | Overview tab | An ArduPilot mode, e.g. STABILIZE |
| Heading | Overview tab compass | **Changes when you turn the drone by hand** |
| Roll / pitch | Overview → Position | Changes when you tilt the drone gently |
| GPS / Battery | Overview | Real values, or **NO DATA / NO_GPS** if that hardware is missing |
| Pre-arm checks | Health & failsafe tab | List of what ArduPilot says is not ready |
| Safety settings | Health & failsafe tab | "BLOCKS LAUNCH: N" with the reasons |
| D2 / D3 | Fleet roster | NOT CONFIGURED (until they are set up) |

**Link test (optional, monthly or after changes):** unplug the USB cable.
After ~3 s the link shows **DEGRADED**, after ~10 s **DISCONNECTED** and all
values go to **NO DATA**. Plug it back in at the **PC end**: it reconnects by
itself within a few seconds.

**Read-only safety check:** Health & failsafe → **Re-read**. It only reads;
it changes nothing on the drone. Use it after the team fixes hardware — the
fixed item should leave the "blocks launch" list.

**Listen-only diagnostic (GCS stopped):**
```powershell
cd D:\GCS
.venv\Scripts\python.exe -m scripts.hw_diagnose
```
It listens for 10 s and sends nothing. Good for "is the drone talking at all?".

---

## 6. Reading the screens

| Screen | What it is for | What to look at |
|---|---|---|
| **Overview** | One-glance status | Mission, aircraft linked/verified, alerts |
| **Tactical** | Live map | Aircraft positions (needs GPS), mission area, geofence |
| **Planning** | Build a mission | Steps 1–7 (section 7) |
| **Live Ops** | Run a launched mission | Only active after launch (not possible yet) |
| **Fleet** | Each drone in detail | Link, identity, telemetry, health, commands |
| **Cameras** | Video feeds | Shows "source unreachable" until camera hardware exists |
| **Survivors** | Detections to review | Empty until the detector hardware is running |
| **Events** | Alerts, history, audit log | Every alert and every command attempt is recorded |
| **System** | GCS health, your account | Environment **bench**, database OK, change password |

Colours: **green** = good, **amber** = warning or not validated, **red** =
problem or blocked, **grey/hatched** = no data or not configured.

---

## 7. Plan a mission (works today)

Open **Planning**. Click **+ New** (or **Create mission**) to start a mission, or pick one from the **Mission** list.
The left panel has 7 steps. Do them in order.

### Step 1 — Mission details
- **Mission name** (required), optional description.
- **Search altitude (m)** — height the scouts search at.
- **Delivery altitude (m)** — height D3 flies to deliver.
- **Maximum duration** — leave blank for the default.
- **Launch latitude / longitude** — where the drones take off.
- Click **Save details**.

### Step 2 — Search area (draw on the map)
1. Type the area's coordinates in **Centre map at (lat, lon)** to move the map there.
2. Choose a drawing tool (top of the map), or press its key:
   - **Polygon (P):** click to add corners. **Drag** a corner to move it,
     **right-click** a corner to delete it, drag a **+** handle to add one.
   - **Rectangle (R):** click one corner, then the opposite corner.
   - **Circle (C):** click the centre, then a point on the edge.
3. Mistakes: **Ctrl+Z** undo, **Ctrl+Y** redo, **Backspace** removes the last point.
4. Or click **"Import coordinates, GeoJSON or KML…"** to paste an area.
5. **Clear points** removes the whole shape and starts again.
6. The panel shows the area size and warns if the shape is invalid or the
   launch point is far away. When it says **"Boundary is valid"**, click
   **Save search area**.

### Step 3 — Aircraft
Select the drones for this mission (D1, D2 scouts; D3 delivery) and click
**Assign …** (the button names the drones, e.g. *Assign D1, D2*). Assigning
only adds aircraft; there is no un-assign.

### Step 4 — Search sectors
Enter the **Number of sectors** (usually one per scout) and click
**Generate sectors**. Then, in the sector table, choose a scout (D1 / D2) in
each sector's drop-down. Clearing the sector plan (confirm **Delete
sectors**) starts this step again.

### Step 5 — Search paths
Choose **From camera footprint** (enter the camera's **Horizontal FOV (°)**
and **Side overlap (%)**) or **Explicit spacing** (enter **Line spacing (m)**),
and optionally **Speed (m/s)**. Click **Generate** on each sector (later
**Regenerate**), then use the eye button to review its zig-zag path on the map.

### Step 6 — Geofence
Click **Start from search area** (copies the area outline) and drag the
points **outward** so the boundary has a safety margin — or **Draw geofence**
to draw it yourself. Give it a **Name**, choose the **Type**, set **Max
altitude (m)** (it must be above your search altitude), then **Create and
attach**.
*Note: **Upload to aircraft** is refused on ArduPilot for now, and D1's onboard
fence is currently switched off (`FENCE_ENABLE = 0`).*

### Step 7 — Preflight and launch
Click **Run preflight** (later **Re-run preflight**). It reads the real drones and lists every check as
PASS / WARN / FAIL with the reason. It sends nothing to the drones.

Today it will show **FAIL** items, for example:
- `AUTOPILOT_SAFETY_CONFIG` — D1's battery monitor, fence, return altitude, compass, GCS failsafe;
- GPS, battery, home position — hardware not fitted yet.

**Launch mission** stays greyed out until every check passes and the result
is less than 2 minutes old. There is no override. (When it is allowed, it
asks you to confirm with **Arm and launch**.)

---

## 8. Starting a mission (not available yet)

When all phases are finished and validated, **Launch mission** will:

1. re-run preflight;
2. upload the geofence and each scout's search path (if any drone refuses, nothing arms);
3. arm all drones, take off, start the scouts searching;
4. switch the mission to **SEARCHING** only when the drones' own telemetry shows they are flying their plans.

After launch you would use **Live Ops** (progress, pause/resume, return all,
**Abort**) and **Tactical** (map). Until then, the Launch button and all
command buttons stay greyed out — this is intentional.

---

## 9. Connecting to a drone that is flying (not available yet)

- Today the GCS connects by **USB on the bench only**.
- In the field, each drone will connect through its **own telemetry radio**
  (its own COM port, e.g. `serial://COM13:57600`), mapped in `.env` the same
  way. This has **not been tested** yet.
- Never connect the GCS to a flying drone for the first time. Every new link
  is validated on the bench first, propellers off.
- If the GCS loses a flying drone, ArduPilot's own failsafes act — the GCS
  only reports it. Make sure those failsafes are set and tested (section 12).

---

## 10. Emergencies

- **The RC transmitter and safety pilot are in charge.** The GCS cannot command
  ArduPilot drones yet.
- Watch **Events → Active alerts**. Critical alerts include link lost,
  uncommanded arming (armed without the GCS), and autopilot failsafe modes
  (RTL, SMART_RTL, LAND, BRAKE without a GCS command).
- Do not close the GCS during an emergency; it keeps recording what happens.

---

## 11. Problems and fixes

| You see | What it means | What to do |
|---|---|---|
| `PORT NOT FOUND` | Windows has no such COM port | Check cable (data cable), power, Device Manager; update `.env` if the number changed |
| `PORT BUSY` | Another program has the port | Close QGroundControl / Mission Planner; then `.\STOP_RESCUESWARM.ps1 -CleanupStrays` |
| `NO HEARTBEAT` | Port opens but the drone says nothing | Wait for boot; **unplug USB at the PC for 15 s** and replug |
| `IDENTITY REJECTED` | Wrong drone or wrong firmware on this port | Check `SYSID_THISMAV` on the drone and the port mapping |
| `Windows blocked the MAVLink service` | Smart App Control blocked a helper | ArduPilot drones use the pymavlink link, so this should not appear; tell the developer |
| `Invalid username or password` | Wrong login | Username is case-sensitive; ask an admin to create an account (System → Operator accounts) |
| Launcher `[FAIL] Bench configuration…` | `.env` or database problem | Read the [FAIL] lines; see `REAL_DRONE_USB_SETUP.md` |
| Drone connected, then silent | Board stopped sending over USB | Unplug at the **PC end** for 15 s, replug |

Logs: `D:\GCS\run\backend.out.log`.

---

## 12. Before any real flight (team checklist)

Not done yet — all needed:

1. D1 hardware: battery monitor, GPS, compass, RC receiver — pre-arm list empty.
2. Agreed and written safety settings: fence on, return altitude, battery
   failsafe, `SYSID_MYGCS` (each approved, read back, logged).
3. Phase 3 on the bench: GCS heartbeat and recovery commands tested props off.
4. D2 and D3 connected and validated the same way.
5. Missions tested on the bench, props off.
6. First flight: one drone, low altitude, safety pilot on the RC.

---

## 13. Shut down

1. Make sure no drone is flying and all are disarmed.
2. In PowerShell: `cd D:\GCS` then `.\STOP_RESCUESWARM.ps1`
   (it frees the COM ports and sends nothing to the drones).
3. Unplug the drones.

---

## Where to find more

| Topic | Document |
|---|---|
| USB setup in detail | `REAL_DRONE_USB_SETUP.md` |
| One-click start details | `WINDOWS_ONE_CLICK_STARTUP.md` |
| System design | `RESCUESWARM_SYSTEM_ARCHITECTURE.md`, `ARDUPILOT_FLEET_ARCHITECTURE.md` |
| What has been tested on real hardware | `REAL_HARDWARE_VALIDATION_LOG.md` |
| D1 safety settings found | `ARDUPILOT_PHASE2_PREFLIGHT_REPORT.md` |
| What comes next | `ARDUPILOT_MIGRATION_PLAN.md` |
