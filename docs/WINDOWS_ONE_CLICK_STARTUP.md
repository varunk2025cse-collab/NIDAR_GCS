# One-click startup on Windows 11

`START_RESCUESWARM.bat` (double-click) runs `START_RESCUESWARM.ps1`.
`STOP_RESCUESWARM.ps1` stops everything.

The start script **never** arms, takes off, uploads a mission, releases a
payload or sends any movement command. Connecting to an aircraft only listens
for its identity and telemetry.

## First-time setup (once per computer)

```powershell
cd D:\GCS
py -3.11 -m venv .venv                      # or python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
cd frontend; npm ci; cd ..
```

Then follow [REAL_DRONE_USB_SETUP.md](REAL_DRONE_USB_SETUP.md) steps 1–4 (system
ID, COM port, bench database, `.env`).

If Windows blocks the script: the `.bat` already uses
`-ExecutionPolicy Bypass` for this one script, so double-clicking it works
without changing the machine policy.

A desktop shortcut: right-click `START_RESCUESWARM.bat` → *Send to → Desktop
(create shortcut)*.

## What the start script does

| Step | Check | On failure |
|---|---|---|
| 1 | `.venv` Python, backend packages (incl. mavsdk, pymavlink, pyserial), `mavsdk_server.exe` | stops, tells you the install command |
| 2 | Not already running (`run\backend.pid`); web port 8000 and MAVSDK ports 50051–50053 free; no leftover `mavsdk_server.exe` | already running → opens the console instead of starting twice; otherwise stops with the owner of the port |
| 3 | `.env` and bench database (`scripts.bench_env check`, read-only): bench mode, strong secrets, identity probe on, not a development database, PostGIS + tables, no active demo accounts, an admin exists | stops |
| 4 | COM ports vs. configured aircraft (`scripts.bench_env ports --open-check`; opens and closes, sends nothing) | **warning only**: the GCS still starts and shows the aircraft as disconnected |
| 5 | Builds the console if missing or older than its source | stops if the build fails |
| 6 | Starts the backend hidden, writes `run\backend.pid`, waits for `/api/v1/system/liveness` (60 s) and `/console/` | prints the last log lines, stops |
| 7 | Waits up to 25 s for each aircraft's first connection result | never waits forever; the GCS keeps retrying |

Then it prints a summary and opens `http://127.0.0.1:8000/console/`.

The backend starts **one `mavsdk_server.exe` per enabled aircraft** itself,
each on its own gRPC port (50051 for D1). The script does not start them
separately, so there is never a second MAVLink path.

### Options

```powershell
.\START_RESCUESWARM.ps1 -NoBrowser
.\START_RESCUESWARM.ps1 -Development        # no aircraft links, no bench checks (console work)
.\START_RESCUESWARM.ps1 -Port 8080
.\START_RESCUESWARM.ps1 -BindHost 0.0.0.0   # only on a trusted mission network
```

## Stopping

```powershell
.\STOP_RESCUESWARM.ps1                 # backend + its mavsdk_server processes
.\STOP_RESCUESWARM.ps1 -CleanupStrays  # also leftovers from a crash (this project's .venv only)
```

Stopping releases the COM ports and sends nothing to any aircraft. Do not stop
the GCS while an aircraft is flying.

## Logs

- `run\backend.out.log` — the backend log (startup, connections, identity,
  alerts, errors). Secrets are not written to it.
- `run\backend.err.log` — web-server lines only.
- `run\frontend-build.log` — only when the console was rebuilt.

## When it says...

- **Port 8000 is already in use by …** — another program (or a backend started
  by hand). Stop it, or use `-Port`.
- **Leftover mavsdk_server.exe** — `.\STOP_RESCUESWARM.ps1 -CleanupStrays`.
- **Bench configuration is not safe to use** — read the `[FAIL]` lines; most
  are fixed by [REAL_DRONE_USB_SETUP.md](REAL_DRONE_USB_SETUP.md) steps 3–4.
- **D1 NOT CONNECTED: …** — the reason is the same as the Fleet screen's; see
  the table in REAL_DRONE_USB_SETUP.md.
