<#
.SYNOPSIS
  Start or stop the isolated three-vehicle ArduPilot SITL fleet.

.DESCRIPTION
  SIMULATION ONLY. The launcher starts only ArduCopter.elf and writes a
  sitl_fleet.json manifest after all three expected loopback listeners are
  owned by the exact processes it started. Pass that manifest to the GCS and
  validation runner. It never reads or opens a physical serial port.

.EXAMPLE
  .\deploy\sitl\start_sitl_fleet.ps1 -SitlDir D:\ardupilot-sitl\CopterStable
  .\deploy\sitl\start_sitl_fleet.ps1 -Stop -RunDir D:\GCS\run\sitl\<run-id>
#>
param(
  [string]$SitlDir = "D:\ardupilot-sitl\CopterStable",
  [string]$TrustedExecutableSha256 = "",
  [string]$CopterParamFile = "",
  [string]$RunDir = "",
  [double]$Lat = -35.363261,
  [double]$Lon = 149.165230,
  [double]$Alt = 584,
  [switch]$Wipe,
  [switch]$Stop
)
$ErrorActionPreference = "Stop"

if ([string]::IsNullOrWhiteSpace($RunDir)) {
  if ($Stop) { throw "-Stop requires the exact -RunDir printed when the fleet started." }
  $stamp = Get-Date -Format "yyyyMMddTHHmmssfff"
  $RunDir = Join-Path $PSScriptRoot ("..\..\run\sitl\" + $stamp)
}
$RunDir = [IO.Path]::GetFullPath($RunDir)
$manifestPath = Join-Path $RunDir "sitl_fleet.json"
$ports = @(5760, 5770, 5780)
$ids = @(1, 2, 3)
$exe = [IO.Path]::GetFullPath((Join-Path $SitlDir "ArduCopter.elf"))
if ($TrustedExecutableSha256 -notmatch '^[0-9a-fA-F]{64}$') {
  throw "Supply -TrustedExecutableSha256 from verified build provenance; no trusted digest is built in."
}
$TrustedExecutableSha256 = $TrustedExecutableSha256.ToLowerInvariant()

function Get-CanonicalPath([string]$Path) {
  return [IO.Path]::GetFullPath((Resolve-Path -LiteralPath $Path -ErrorAction Stop).Path)
}

function Assert-TrustedExecutable {
  $canonical = Get-CanonicalPath $exe
  if ($canonical -ne $exe) { throw "Executable path is not canonical." }
  $actual = (Get-FileHash -LiteralPath $exe -Algorithm SHA256).Hash.ToLowerInvariant()
  if ($actual -ne $TrustedExecutableSha256) { throw "ArduCopter SHA-256 differs from the administrator-approved digest." }
}

function Test-ExactProperties($Object, [string[]]$Expected) {
  if ($null -eq $Object) { return $false }
  $actual = @($Object.PSObject.Properties.Name | Sort-Object)
  $wanted = @($Expected | Sort-Object)
  return (($actual -join "|") -ceq ($wanted -join "|"))
}

function Get-ProcessRecord([int]$ProcessId) {
  try {
    $p = Get-Process -Id $ProcessId -ErrorAction Stop
    return [pscustomobject]@{
      process_id = [int]$p.Id
      process_path = [string]$p.Path
      process_started_at = $p.StartTime.ToUniversalTime().ToString("o")
    }
  } catch { return $null }
}

function Get-ExpectedLoopbackListener([int]$Port, [int]$ProcessId) {
  $rows = @(Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue)
  return $rows | Where-Object {
    $_.OwningProcess -eq $ProcessId -and $_.LocalAddress -in @("127.0.0.1", "::1")
  } | Select-Object -First 1
}

Import-Module -Name (Join-Path $PSScriptRoot "sitl_lifecycle.psm1") -Force

if ($Stop) {
  Assert-TrustedExecutable
  if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) {
    throw "No SITL manifest at $manifestPath; no process was stopped."
  }
  $manifest = Get-Content -Raw -LiteralPath $manifestPath | ConvertFrom-Json
  if (-not (Test-ExactProperties $manifest @("version", "kind", "created_at", "executable",
        "executable_sha256", "gcs_system_id", "vehicles")) -or
      $manifest.version -ne 1 -or $manifest.kind -ne "ArduPilot SITL" -or
      $manifest.gcs_system_id -ne 245 -or $manifest.vehicles.Count -ne 3 -or
      $manifest.executable_sha256 -ne $TrustedExecutableSha256) {
    throw "Invalid SITL manifest; no process was stopped."
  }
  if ((Get-CanonicalPath ([string]$manifest.executable)) -ne $exe) {
    throw "Manifest executable differs from the trusted path; no process was stopped."
  }
  try { $createdAt = [DateTimeOffset]::Parse([string]$manifest.created_at).ToUniversalTime() }
  catch { throw "Invalid manifest creation timestamp; no process was stopped." }
  if ($createdAt -gt [DateTimeOffset]::UtcNow.AddMinutes(1)) {
    throw "Manifest creation timestamp is in the future; no process was stopped."
  }
  $validated = @()
  $seenIds = @{}
  $seenPids = @{}
  foreach ($vehicle in $manifest.vehicles) {
    if (-not (Test-ExactProperties $vehicle @("drone_id", "role", "system_id", "component_id",
          "instance", "endpoint", "pid", "process_path", "process_started_at"))) {
      throw "Malformed vehicle record; no process was stopped."
    }
    $id = [string]$vehicle.drone_id
    $expectedId = "D$([int]$vehicle.system_id)"
    $expectedRole = if ($id -eq "D3") { "DELIVERY" } else { "SCOUT" }
    $expectedPort = 5760 + 10 * ([int]$vehicle.system_id - 1)
    if ($id -notin @("D1", "D2", "D3") -or $id -ne $expectedId -or
        $seenIds.ContainsKey($id) -or $seenPids.ContainsKey([string]$vehicle.pid) -or
        [int]$vehicle.component_id -ne 1 -or [int]$vehicle.instance -ne ([int]$vehicle.system_id - 1) -or
        [string]$vehicle.role -ne $expectedRole -or
        [string]$vehicle.endpoint -ne "tcpout://127.0.0.1:$expectedPort" -or
        (Get-CanonicalPath ([string]$vehicle.process_path)) -ne $exe) {
      throw "Invalid or duplicate manifest vehicle identity; no process was stopped."
    }
    $seenIds[$id] = $true
    $seenPids[[string]$vehicle.pid] = $true
    $record = Get-ProcessRecord ([int]$vehicle.pid)
    if ($null -eq $record -or $record.process_path -ne $exe -or
        $record.process_started_at -ne [string]$vehicle.process_started_at) {
      throw "Stale or reused PID for $id; no process was stopped."
    }
    $startedAt = [DateTimeOffset]::Parse([string]$vehicle.process_started_at).ToUniversalTime()
    if ($startedAt -gt $createdAt) { throw "Invalid process start time for $id; no process was stopped." }
    $listener = Get-ExpectedLoopbackListener $expectedPort ([int]$vehicle.pid)
    if ($null -eq $listener) { throw "Expected listener missing for $id; no process was stopped." }
    $validated += [pscustomobject]@{ vehicle = $vehicle; record = $record }
  }
  if ($seenIds.Count -ne 3) {
    throw "Manifest must contain exactly D1, D2 and D3; no process was stopped."
  }
  foreach ($expectedId in @("D1", "D2", "D3")) {
    if (-not $seenIds.ContainsKey($expectedId)) {
      throw "Manifest must contain exactly D1, D2 and D3; no process was stopped."
    }
  }
  foreach ($entry in $validated) {
    $vehicle = $entry.vehicle
    $record = Get-ProcessRecord ([int]$vehicle.pid)
    if ($null -eq $record -or $record.process_path -ne $exe -or
        $record.process_started_at -ne [string]$vehicle.process_started_at) {
      throw "Process identity changed during stop validation; no further process was stopped."
    }
    $processObject = Get-Process -Id ([int]$vehicle.pid) -ErrorAction Stop
    try { $liveStart = $processObject.StartTime.ToUniversalTime().ToString("o") }
    catch { throw "Could not verify live process start time for $($vehicle.drone_id); no process was stopped." }
    if ([string]$processObject.Path -ne $exe -or
        $liveStart -ne [string]$vehicle.process_started_at) {
      throw "Live process identity changed for $($vehicle.drone_id); no process was stopped."
    }
    Stop-SitlProcessAndConfirm -ProcessObject $processObject `
      -StopProcess { param($p) Stop-Process -InputObject $p -Force -ErrorAction Stop } `
      -WaitForExit { param($p) [void]$p.WaitForExit(10000) } `
      -HasExited { param($p) $p.Refresh(); return $p.HasExited }
    Write-Host "$($vehicle.drone_id): stopped verified SITL PID $($vehicle.pid)"
  }
  return
}

Assert-TrustedExecutable
$copterParm = if ([string]::IsNullOrWhiteSpace($CopterParamFile)) {
  [IO.Path]::GetFullPath((Join-Path $SitlDir "copter.parm"))
} else { [IO.Path]::GetFullPath($CopterParamFile) }
$overlay = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot "rescueswarm-sitl.parm"))
foreach ($file in @($exe, $copterParm, $overlay)) {
  if (-not (Test-Path -LiteralPath $file -PathType Leaf)) {
    throw "Missing required SITL file: $file. No simulator was started."
  }
}
if ((Split-Path -Leaf $exe) -ne "ArduCopter.elf") { throw "Unexpected simulator executable." }
if (Test-Path -LiteralPath $manifestPath) {
  throw "Manifest already exists at $manifestPath. Choose a new -RunDir; prior evidence is preserved."
}
foreach ($port in $ports) {
  $listeners = @(Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue)
  if ($listeners.Count -gt 0) {
    throw "TCP port $port is already listening. No simulator was started."
  }
}

New-Item -ItemType Directory -Force -Path $RunDir | Out-Null
$vehicleSpecs = @(
  for ($i = 0; $i -lt 3; $i++) {
    $sysid = $ids[$i]
    [pscustomobject]@{
      index = $i
      drone_id = "D$sysid"
      role = if ($sysid -lt 3) { "SCOUT" } else { "DELIVERY" }
      system_id = $sysid
      port = $ports[$i]
      executable = $exe
      home_latitude = $Lat + 0.00018 * $i
      working_directory = Join-Path $RunDir "D$sysid"
    }
  }
)
$records = Invoke-SitlFleetStartup -VehicleSpecs $vehicleSpecs `
  -StartProcess {
    param($spec)
    New-Item -ItemType Directory -Force -Path $spec.working_directory | Out-Null
    $argList = @("--model", "+", "--speedup", "1", "--instance", "$($spec.index)",
      "--sysid", "$($spec.system_id)", "--home",
      ("{0},{1},{2},0" -f $spec.home_latitude, $Lon, $Alt),
      "--defaults", ("{0},{1}" -f $copterParm, $overlay))
    if ($Wipe) { $argList += "-w" }
    $quotedArgs = ($argList | ForEach-Object { '"' + ($_ -replace '"', '\"') + '"' }) -join ' '
    # Revalidate as late as this launcher can. An administrator-controlled,
    # write-protected staging directory is still required to reduce the
    # remaining hash-to-CreateProcess replacement window.
    Assert-TrustedExecutable
    return Start-Process -FilePath $exe -ArgumentList $quotedArgs `
      -WorkingDirectory $spec.working_directory `
      -RedirectStandardOutput (Join-Path $spec.working_directory "sitl.out.log") `
      -RedirectStandardError (Join-Path $spec.working_directory "sitl.err.log") `
      -PassThru -WindowStyle Hidden
  } -CaptureProcess {
    param($owned, $spec)
    $proc = $owned.process
    try { $startedAt = $proc.StartTime.ToUniversalTime().ToString("o") }
    catch { throw "Could not record $($spec.drone_id) start time immediately after process creation." }
    $record = Get-ProcessRecord ([int]$proc.Id)
    if ($null -eq $record) { throw "$($spec.drone_id) process disappeared during startup." }
    if ($record.process_path -ne $exe -or $record.process_started_at -ne $startedAt) {
      throw "$($spec.drone_id) process identity changed during startup."
    }
    $owned.process_path = $record.process_path
    $owned.process_started_at = $record.process_started_at
    return $owned
  } -WaitForListener {
    param($owned, $spec)
    $deadline = (Get-Date).AddSeconds(30)
    do {
      Start-Sleep -Milliseconds 250
      $record = Get-ProcessRecord $owned.pid
      if ($null -eq $record -or $record.process_path -ne $owned.process_path -or
          $record.process_started_at -ne $owned.process_started_at) {
        throw "$($spec.drone_id) process exited or changed identity during startup."
      }
      $listener = Get-ExpectedLoopbackListener $spec.port $owned.pid
    } while ($null -eq $listener -and (Get-Date) -lt $deadline)
    if ($null -eq $listener) {
      throw "$($spec.drone_id) did not own expected loopback TCP port $($spec.port)."
    }
    Write-Host "$($spec.drone_id): ArduPilot SITL system $($spec.system_id) on loopback TCP $($spec.port); PID $($owned.pid)"
  } -CreateVehicleRecord {
    param($owned, $spec)
    return [pscustomobject]@{
      drone_id = $spec.drone_id
      role = $spec.role
      system_id = $spec.system_id
      component_id = 1
      instance = $spec.index
      endpoint = "tcpout://127.0.0.1:$($spec.port)"
      pid = $owned.pid
      process_path = $owned.process_path
      process_started_at = $owned.process_started_at
    }
  } -WriteManifest {
    param($vehicleRecords)
    foreach ($vehicle in $vehicleRecords) {
      $actual = Get-ProcessRecord ([int]$vehicle.pid)
      $expectedPort = 5760 + 10 * ([int]$vehicle.system_id - 1)
      if ($null -eq $actual -or $actual.process_path -ne $exe -or
          $actual.process_started_at -ne [string]$vehicle.process_started_at -or
          $null -eq (Get-ExpectedLoopbackListener $expectedPort ([int]$vehicle.pid))) {
        throw "Fleet changed during startup; $($vehicle.drone_id) failed final process/listener validation."
      }
    }
    $manifest = [pscustomobject]@{
      version = 1
      kind = "ArduPilot SITL"
      created_at = [DateTime]::UtcNow.ToString("o")
      executable = $exe
      executable_sha256 = $TrustedExecutableSha256
      gcs_system_id = 245
      vehicles = $vehicleRecords
    }
    $json = ConvertTo-Json -InputObject $manifest -Depth 5
    [IO.File]::WriteAllText($manifestPath, $json, [Text.UTF8Encoding]::new($false))
  } -CleanupProcess {
    param($owned)
    $process = $owned.process
    try {
      $process.Refresh()
      if ($process.HasExited) { return }
      $startedAt = $process.StartTime.ToUniversalTime().ToString("o")
      $processPath = [string]$process.Path
    }
    catch { throw "Could not verify live launcher-owned PID $($owned.pid)." }
    if ($processPath -ne $exe -or
        ($null -ne $owned.process_started_at -and $owned.process_started_at -ne $startedAt) -or
        $owned.pid -ne [int]$process.Id) {
      throw "PID $($owned.pid) no longer matches the process started by this launcher."
    }
    Stop-SitlProcessAndConfirm -ProcessObject $process `
      -StopProcess {
        param($p)
        $p.Refresh()
        if (-not $p.HasExited) { Stop-Process -InputObject $p -Force -ErrorAction Stop }
      } `
      -WaitForExit {
        param($p)
        $p.Refresh()
        if (-not $p.HasExited) { [void]$p.WaitForExit(10000) }
      } `
      -HasExited { param($p) $p.Refresh(); return $p.HasExited }
  }

Write-Output "SITL manifest: $manifestPath"
Write-Host "Validate: .venv\Scripts\python.exe -m scripts.sitl_validate --manifest `"$manifestPath`""
