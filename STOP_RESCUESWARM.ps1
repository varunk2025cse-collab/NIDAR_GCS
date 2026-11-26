<#
.SYNOPSIS
  Stop the RescueSwarm GCS started by START_RESCUESWARM.ps1.

.DESCRIPTION
  Stops the backend and its child processes (one mavsdk_server.exe per
  aircraft), which releases the COM ports. Sends nothing to any aircraft.

  Never stop the GCS while an aircraft is flying: PX4 will treat it as a
  data-link loss and run its failsafe (NAV_DLL_ACT).

.PARAMETER CleanupStrays
  Also stop leftover mavsdk_server.exe processes from THIS project's .venv
  (e.g. after a crash) that keep a COM port busy. Other programs are untouched.
#>
[CmdletBinding()]
param([switch]$CleanupStrays)

$Root = $PSScriptRoot
$PidFile = Join-Path $Root "run\backend.pid"
$stopped = $false

if (Test-Path $PidFile) {
    $backendPid = [int](Get-Content $PidFile | Select-Object -First 1)
    $proc = Get-Process -Id $backendPid -ErrorAction SilentlyContinue
    if ($proc) {
        Write-Host "Stopping RescueSwarm backend (PID $backendPid) and its mavsdk_server children..."
        & taskkill /PID $backendPid /T /F | Out-Null
        $stopped = $true
    } else {
        Write-Host "Backend PID $backendPid is not running (stale PID file)."
    }
    Remove-Item $PidFile -Force -ErrorAction SilentlyContinue
} else {
    Write-Host "No run\backend.pid: RescueSwarm was not started by the one-click script."
}

$venv = (Join-Path $Root ".venv").ToLower()
$strays = Get-CimInstance Win32_Process -Filter "Name = 'mavsdk_server.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.ExecutablePath -and $_.ExecutablePath.ToLower().StartsWith($venv) }
if ($strays) {
    if ($CleanupStrays) {
        foreach ($s in $strays) {
            Write-Host "Stopping leftover mavsdk_server.exe (PID $($s.ProcessId))"
            Stop-Process -Id $s.ProcessId -Force -ErrorAction SilentlyContinue
        }
    } else {
        Write-Host "Leftover mavsdk_server.exe from this project: PID $($strays.ProcessId -join ', '). Run with -CleanupStrays to stop them." -ForegroundColor Yellow
    }
}
if ($stopped) { Write-Host "RescueSwarm stopped. COM ports are released." -ForegroundColor Green }
exit 0
