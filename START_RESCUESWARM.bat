@echo off
REM Double-click launcher for RescueSwarm GCS. All logic is in START_RESCUESWARM.ps1.
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0START_RESCUESWARM.ps1" %*
if errorlevel 1 (
  echo.
  echo Startup failed. Read the [FAIL] line above.
)
pause
