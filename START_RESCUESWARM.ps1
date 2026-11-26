<#
.SYNOPSIS
  One-click start of the RescueSwarm GCS on Windows (bench / real PX4 hardware).

.DESCRIPTION
  1. Checks Python venv, packages, mavsdk_server and (if a rebuild is needed) Node.js.
  2. Refuses to start twice; checks the web port and the MAVSDK gRPC ports are free
     and that no leftover mavsdk_server.exe is holding a COM port.
  3. Validates .env and the separate bench database (read-only).
  4. Lists COM ports against the configured aircraft (missing port = warning:
     the GCS still starts and shows the aircraft as disconnected).
  5. Builds the operator console if it is missing or out of date.
  6. Starts the backend, which starts one mavsdk_server per enabled aircraft,
     probes each aircraft's MAVLink identity, then receives telemetry.
  7. Waits for backend health and the console, opens the browser, prints a summary.

  This script NEVER arms, takes off, uploads a mission, releases a payload or
  sends any movement command. Connecting only listens for identity and
  telemetry; commands are always an operator action in the console.

.PARAMETER Development
  Start without hardware: skips the bench checks and disables aircraft links.

.EXAMPLE
  .\START_RESCUESWARM.ps1
  .\START_RESCUESWARM.ps1 -NoBrowser
#>
[CmdletBinding()]
param(
    [string]$BindHost = "127.0.0.1",
    [int]$Port = 8000,
    [int]$HealthTimeoutSeconds = 60,
    [int]$AircraftWaitSeconds = 25,
    [switch]$NoBrowser,
    [switch]$Development,
    [switch]$SkipBuild
)

# Native programs (python, npm, taskkill) are judged by their exit codes below.
# "Stop" would make Windows PowerShell 5.1 abort on any text they write to
# stderr (e.g. an npm warning), so it is not used globally.
$ErrorActionPreference = "Continue"
$Root = $PSScriptRoot
Set-Location $Root
$RunDir = Join-Path $Root "run"
New-Item -ItemType Directory -Force -Path $RunDir -ErrorAction Stop | Out-Null
$PidFile = Join-Path $RunDir "backend.pid"
$OutLog = Join-Path $RunDir "backend.out.log"
$ErrLog = Join-Path $RunDir "backend.err.log"
$Py = Join-Path $Root ".venv\Scripts\python.exe"
$Base = "http://$($BindHost):$Port"
if ($BindHost -eq "0.0.0.0") { $Base = "http://127.0.0.1:$Port" }

function Write-Step([string]$text) { Write-Host ""; Write-Host "== $text" -ForegroundColor Cyan }
function Write-Ok([string]$text) { Write-Host "  [ OK ] $text" -ForegroundColor Green }
function Write-Warn2([string]$text) { Write-Host "  [WARN] $text" -ForegroundColor Yellow }
function Stop-WithError([string]$text) {
    Write-Host "  [FAIL] $text" -ForegroundColor Red
    Write-Host ""
    Write-Host "RescueSwarm was NOT started. Fix the item above and run the script again." -ForegroundColor Red
    exit 1
}
function Test-PortListening([int]$p) {
    $c = Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue
    return ($null -ne $c)
}
function Get-PortOwner([int]$p) {
    $c = Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -eq $c) { return $null }
    $proc = Get-Process -Id $c.OwningProcess -ErrorAction SilentlyContinue
    if ($null -eq $proc) { return "PID $($c.OwningProcess)" }
    return "$($proc.ProcessName) (PID $($proc.Id))"
}

Write-Host "RescueSwarm GCS - one-click start" -ForegroundColor White
if ($Development) { Write-Host "Mode: DEVELOPMENT (no aircraft links)" -ForegroundColor Yellow }
else { Write-Host "Mode: BENCH / real hardware. Propellers must be OFF." -ForegroundColor Yellow }

# ---------------------------------------------------------------------------
Write-Step "1. Tools and packages"
if (-not (Test-Path $Py)) { Stop-WithError "Python virtual environment not found at .venv. See docs/WINDOWS_ONE_CLICK_STARTUP.md (first-time setup)." }
$pyVersion = (& $Py --version 2>&1 | Out-String).Trim()
Write-Ok "$pyVersion (.venv)"
& $Py -c "import fastapi, uvicorn, sqlalchemy, asyncpg, mavsdk, pymavlink, serial, dotenv" 2>$null
if ($LASTEXITCODE -ne 0) { Stop-WithError "Python packages are missing. Run: .venv\Scripts\python.exe -m pip install -r requirements.txt" }
Write-Ok "Backend packages (incl. mavsdk, pymavlink, pyserial)"
$mavsdkServer = Join-Path $Root ".venv\Lib\site-packages\mavsdk\bin\mavsdk_server.exe"
if (-not (Test-Path $mavsdkServer)) { Stop-WithError "mavsdk_server.exe not found in the mavsdk package. Reinstall: .venv\Scripts\python.exe -m pip install --force-reinstall mavsdk" }
Write-Ok "mavsdk_server.exe present"
$sac = (Get-ItemProperty -Path 'HKLM:\SYSTEM\CurrentControlSet\Control\CI\Policy' -Name VerifiedAndReputablePolicyState -ErrorAction SilentlyContinue).VerifiedAndReputablePolicyState
$signed = (Get-AuthenticodeSignature $mavsdkServer).Status -eq 'Valid'
$needsMavsdk = (& $Py -c "from app.core.config import Settings; print(any(d.enabled and d.link == 'mavsdk' for d in Settings().load_fleet().drones))" 2>$null | Out-String).Trim()
if ($sac -eq 1 -and -not $signed -and $needsMavsdk -eq "True") {
    if ($Development) { Write-Warn2 "Smart App Control blocks the unsigned mavsdk_server.exe; aircraft links could not start (development mode: ignored)." }
    else { Stop-WithError "Windows Smart App Control is ON and mavsdk_server.exe is not digitally signed, so Windows will block every aircraft link. See docs/REAL_DRONE_USB_SETUP.md, 'Windows blocked mavsdk_server'." }
}

# ---------------------------------------------------------------------------
Write-Step "2. Already running? Ports free?"
if (Test-Path $PidFile) {
    $oldPid = [int](Get-Content $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
    if ($oldPid -and (Get-Process -Id $oldPid -ErrorAction SilentlyContinue)) {
        Write-Warn2 "RescueSwarm is already running (backend PID $oldPid). Not starting a second copy."
        if (-not $NoBrowser) { Start-Process "$Base/console/" }
        exit 0
    }
    Remove-Item $PidFile -Force
}
if (Test-PortListening $Port) { Stop-WithError "Port $Port is already in use by $(Get-PortOwner $Port). Close it or run with -Port <other>." }
Write-Ok "Web port $Port free"
foreach ($g in 50051, 50052, 50053) {
    if (Test-PortListening $g) { Stop-WithError "MAVSDK gRPC port $g is in use by $(Get-PortOwner $g). A leftover mavsdk_server may be holding a COM port: run .\STOP_RESCUESWARM.ps1 -CleanupStrays" }
}
$venvBin = (Join-Path $Root ".venv").ToLower()
$strays = Get-CimInstance Win32_Process -Filter "Name = 'mavsdk_server.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.ExecutablePath -and $_.ExecutablePath.ToLower().StartsWith($venvBin) }
if ($strays) { Stop-WithError "Leftover mavsdk_server.exe from an earlier run (PID $($strays.ProcessId -join ', ')) may hold a COM port. Run: .\STOP_RESCUESWARM.ps1 -CleanupStrays" }
Write-Ok "MAVSDK ports 50051-50053 free, no leftover mavsdk_server"

# ---------------------------------------------------------------------------
if ($Development) {
    Write-Step "3. Configuration (development)"
    $env:ENABLE_DRONE_CONNECTIONS = "false"
    Write-Warn2 "Aircraft links disabled. Use this mode for console work only."
} else {
    Write-Step "3. Configuration and bench database (read-only checks)"
    & $Py -m scripts.bench_env check
    if ($LASTEXITCODE -ne 0) { Stop-WithError "Bench configuration is not safe to use (see [FAIL] lines). Guide: docs/REAL_DRONE_USB_SETUP.md" }

    Write-Step "4. Serial ports (USB)"
    & $Py -m scripts.bench_env ports --open-check
    if ($LASTEXITCODE -ne 0) {
        Write-Warn2 "A configured aircraft port is missing or busy. The GCS will still start and show it as disconnected, and keeps retrying. Close QGroundControl if it is open."
    }
}

# ---------------------------------------------------------------------------
Write-Step "5. Operator console"
$index = Join-Path $Root "frontend\dist\index.html"
$needBuild = -not (Test-Path $index)
if (-not $needBuild) {
    $built = (Get-Item $index).LastWriteTime
    $newer = Get-ChildItem (Join-Path $Root "frontend\src") -Recurse -File | Where-Object { $_.LastWriteTime -gt $built } | Select-Object -First 1
    if ($newer) { $needBuild = $true }
}
if ($needBuild -and -not $SkipBuild) {
    if (-not (Get-Command node -ErrorAction SilentlyContinue)) { Stop-WithError "The console needs building but Node.js is not installed (https://nodejs.org, LTS)." }
    if (-not (Test-Path (Join-Path $Root "frontend\node_modules"))) { Stop-WithError "frontend\node_modules missing. Run once: cd frontend; npm ci" }
    Write-Host "  building console (npm run build)..."
    Push-Location (Join-Path $Root "frontend")
    try {
        $buildLog = Join-Path $RunDir "frontend-build.log"
        & cmd.exe /c "npm run build > ""$buildLog"" 2>&1"
        if ($LASTEXITCODE -ne 0) { Stop-WithError "Console build failed. See run\frontend-build.log" }
    } finally { Pop-Location }
    Write-Ok "Console built"
} else {
    Write-Ok "Console up to date (served by the backend at /console)"
}

# ---------------------------------------------------------------------------
Write-Step "6. Starting backend (MAVSDK links start inside it)"
$env:LOG_JSON = "false"
$proc = Start-Process -FilePath $Py `
    -ArgumentList @("-m", "uvicorn", "app.main:app", "--host", $BindHost, "--port", "$Port") `
    -WorkingDirectory $Root -RedirectStandardOutput $OutLog -RedirectStandardError $ErrLog `
    -WindowStyle Hidden -PassThru -ErrorAction Stop
Set-Content -Path $PidFile -Value $proc.Id
Write-Ok "Backend PID $($proc.Id); logs in run\backend.out.log (and backend.err.log)"

$deadline = (Get-Date).AddSeconds($HealthTimeoutSeconds)
$healthy = $false
while ((Get-Date) -lt $deadline) {
    if ($proc.HasExited) { break }
    try {
        $r = Invoke-WebRequest -Uri "$Base/api/v1/system/liveness" -UseBasicParsing -TimeoutSec 2
        if ($r.StatusCode -eq 200) { $healthy = $true; break }
    } catch { Start-Sleep -Milliseconds 700 }
}
if (-not $healthy) {
    Write-Host "  last backend log lines:" -ForegroundColor Yellow
    foreach ($log in $OutLog, $ErrLog) { if (Test-Path $log) { Get-Content $log -Tail 15 | ForEach-Object { Write-Host "    $_" } } }
    if (-not $proc.HasExited) { & taskkill /PID $proc.Id /T /F | Out-Null }
    Remove-Item $PidFile -Force -ErrorAction SilentlyContinue
    Stop-WithError "Backend did not become healthy within $HealthTimeoutSeconds s."
}
Write-Ok "Backend healthy ($Base/api/v1/system/liveness)"
try {
    $c = Invoke-WebRequest -Uri "$Base/console/" -UseBasicParsing -TimeoutSec 5
    if ($c.StatusCode -eq 200) { Write-Ok "Console available ($Base/console/)" }
} catch { Write-Warn2 "Console page did not load: $($_.Exception.Message)" }

# ---------------------------------------------------------------------------
if (-not $Development) {
    Write-Step "7. Aircraft (up to $AircraftWaitSeconds s; the GCS keeps trying after this)"
    $deadline = (Get-Date).AddSeconds($AircraftWaitSeconds)
    $seen = @{}
    while ((Get-Date) -lt $deadline) {
        # The backend's structured log goes to stdout (backend.out.log).
        $lines = @(Get-Content $OutLog -ErrorAction SilentlyContinue) + @(Get-Content $ErrLog -ErrorAction SilentlyContinue)
        foreach ($line in $lines) {
            if ($line -match "drone_id=(D\d+)") {
                $id = $Matches[1]
                if ($line -match "\]\s+connected\s") { $seen[$id] = "CONNECTED, identity verified" }
                elseif ($line -match "identity_check_failed") {
                    $reason = ""
                    if ($line -match "reason='([^']*)'") { $reason = $Matches[1] } elseif ($line -match 'reason="([^"]*)"') { $reason = $Matches[1] }
                    $seen[$id] = "NOT CONNECTED: $reason"
                }
            }
        }
        if ($seen.Count -gt 0 -and ($seen.Values | Where-Object { $_ -like "CONNECTED*" })) { break }
        Start-Sleep -Seconds 2
    }
    if ($seen.Count -eq 0) { Write-Warn2 "No aircraft result yet. Watch Fleet in the console." }
    foreach ($k in ($seen.Keys | Sort-Object)) {
        if ($seen[$k] -like "CONNECTED*") { Write-Ok "$k $($seen[$k])" } else { Write-Warn2 "$k $($seen[$k])" }
    }
}

# ---------------------------------------------------------------------------
Write-Host ""
Write-Host "RescueSwarm is running." -ForegroundColor Green
Write-Host "  Console : $Base/console/"
Write-Host "  Logs    : run\backend.out.log (aircraft, alerts) and run\backend.err.log (web server)"
Write-Host "  Stop    : .\STOP_RESCUESWARM.ps1   (never while an aircraft is flying)"
Write-Host "  Nothing has been commanded. Aircraft are only monitored until an operator acts."
if (-not $NoBrowser) { Start-Process "$Base/console/" }
exit 0

