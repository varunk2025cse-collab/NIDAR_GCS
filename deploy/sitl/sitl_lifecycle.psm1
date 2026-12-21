Set-StrictMode -Version Latest

function Invoke-SitlFleetStartup {
  [CmdletBinding()]
  param(
    [Parameter(Mandatory)][object[]]$VehicleSpecs,
    [Parameter(Mandatory)][scriptblock]$StartProcess,
    [Parameter(Mandatory)][scriptblock]$CaptureProcess,
    [Parameter(Mandatory)][scriptblock]$WaitForListener,
    [Parameter(Mandatory)][scriptblock]$CreateVehicleRecord,
    [Parameter(Mandatory)][scriptblock]$WriteManifest,
    [Parameter(Mandatory)][scriptblock]$CleanupProcess
  )

  $owned = @()
  $records = @()
  try {
    foreach ($spec in $VehicleSpecs) {
      $processObject = & $StartProcess $spec
      if ($null -eq $processObject) { throw "StartProcess returned no process for $($spec.drone_id)." }
      # Register the process reference and PID before querying its metadata,
      # waiting on listeners, or constructing manifest rows.
      $process = [pscustomobject]@{
        process = $processObject
        pid = [int]$processObject.Id
        process_path = $null
        process_started_at = $null
      }
      $owned += $process
      $captured = & $CaptureProcess $process $spec
      if ($null -eq $captured) { throw "Could not attest $($spec.drone_id) after launch." }
      & $WaitForListener $captured $spec
      $record = & $CreateVehicleRecord $captured $spec
      if ($null -eq $record) { throw "Could not create the $($spec.drone_id) manifest record." }
      $records += $record
    }
    & $WriteManifest $records
    return ,$records
  } catch {
    $startupFailure = $_
    $cleanupFailures = @()
    foreach ($process in $owned) {
      try { & $CleanupProcess $process }
      catch { $cleanupFailures += $_.Exception.Message }
    }
    if ($cleanupFailures.Count -gt 0) {
      throw "SITL startup failed ($($startupFailure.Exception.Message)); cleanup incomplete: $($cleanupFailures -join '; ')"
    }
    throw $startupFailure.Exception
  }
}

function Stop-SitlProcessAndConfirm {
  [CmdletBinding()]
  param(
    [Parameter(Mandatory)][object]$ProcessObject,
    [Parameter(Mandatory)][scriptblock]$StopProcess,
    [Parameter(Mandatory)][scriptblock]$WaitForExit,
    [Parameter(Mandatory)][scriptblock]$HasExited
  )

  & $StopProcess $ProcessObject
  & $WaitForExit $ProcessObject
  if (-not (& $HasExited $ProcessObject)) {
    throw "Process $($ProcessObject.Id) did not exit before the shutdown timeout."
  }
}

Export-ModuleMember -Function Invoke-SitlFleetStartup, Stop-SitlProcessAndConfirm
