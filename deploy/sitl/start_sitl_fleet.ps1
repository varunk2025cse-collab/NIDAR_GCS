<#
.SYNOPSIS
  Start three ArduCopter SITL vehicles (D1, D2, D3) for RescueSwarm validation.

.DESCRIPTION
  SIMULATION ONLY. Runs ArduPilot's Windows SITL build (ArduCopter.elf, the
  same build Mission Planner's "Simulation" tab downloads) three times:

    instance 0 -> system id 1 -> MAVLink on tcp 127.0.0.1:5760   (D1)
    instance 1 -> system id 2 -> MAVLink on tcp 127.0.0.1:5770   (D2)
    instance 2 -> system id 3 -> MAVLink on tcp 127.0.0.1:5780   (D3)

  Each instance has its own working folder (its own eeprom.bin / logs), so the
  three vehicles share nothing. Parameters: ArduPilot's copter.parm, then
  deploy/sitl/rescueswarm-sitl.parm (SYSID_MYGCS 245 only).

  Prerequisites (one-time; see docs/ARDUPILOT_SITL_VALIDATION.md):
    * ArduCopter.elf and its cygwin*.dll files in -SitlDir, from
      https://firmware.ardupilot.org/Tools/MissionPlanner/sitl/CopterStable/
    * copter.parm from ArduPilot (Tools/autotest/default_params/copter.parm)
      in -SitlDir.
    * Windows must allow the binary to run (Smart App Control may block an
      unsigned executable; that is your decision, not this script's).

.EXAMPLE
  .\deploy\sitl\start_sitl_fleet.ps1 -SitlDir D:\ardupilot-sitl\CopterStable
  .\deploy\sitl\start_sitl_fleet.ps1 -Stop
#>
param(
  [string]$SitlDir = "D:\ardupilot-sitl\CopterStable",
  [string]$RunDir = "D:\ardupilot-sitl\run",
  # Canberra model airfield (ArduPilot's default SITL location); spaced 20 m apart.
  [double]$Lat = -35.363261,
  [double]$Lon = 149.165230,
  [double]$Alt = 584,
  [switch]$Wipe,
  [switch]$Stop
)
$ErrorActionPreference = "Stop"
$pidFile = Join-Path $RunDir "sitl.pids"

if ($Stop) {
  if (Test-Path $pidFile) {
    Get-Content $pidFile | ForEach-Object {
      try { Stop-Process -Id ([int]$_) -Force -ErrorAction Stop; Write-Host "stopped $_" } catch {}
    }
    Remove-Item $pidFile -Force
  } else { Write-Host "no SITL instances recorded" }
  return
}

$exe = Join-Path $SitlDir "ArduCopter.elf"
$copterParm = Join-Path $SitlDir "copter.parm"
$overlay = Join-Path $PSScriptRoot "rescueswarm-sitl.parm"
foreach ($f in @($exe, $copterParm, $overlay)) {
  if (-not (Test-Path $f)) { throw "Missing $f -- see docs/ARDUPILOT_SITL_VALIDATION.md" }
}
New-Item -ItemType Directory -Force $RunDir | Out-Null
$pids = @()
for ($i = 0; $i -lt 3; $i++) {
  $sysid = $i + 1
  $dir = Join-Path $RunDir "D$sysid"
  New-Item -ItemType Directory -Force $dir | Out-Null
  $homeLat = $Lat + 0.00018 * $i   # ~20 m apart: separate vehicles, no shared position
  $argList = @("--model", "+", "--speedup", "1", "--instance", "$i", "--sysid", "$sysid",
            "--home", ("{0},{1},{2},0" -f $homeLat, $Lon, $Alt),
            "--defaults", ("{0},{1}" -f $copterParm, $overlay))
  if ($Wipe) { $argList += "-w" }
  $p = Start-Process -FilePath $exe -ArgumentList $argList -WorkingDirectory $dir `
        -RedirectStandardOutput (Join-Path $dir "sitl.out.log") `
        -RedirectStandardError (Join-Path $dir "sitl.err.log") -PassThru -WindowStyle Hidden
  $pids += $p.Id
  Write-Host ("D{0}: SITL instance {1}, system id {0}, tcp 127.0.0.1:{2} (pid {3})" -f `
              $sysid, $i, (5760 + 10 * $i), $p.Id)
}
$pids | Set-Content $pidFile
Write-Host "Started. Validate with:  .venv\Scripts\python.exe -m scripts.sitl_validate"
