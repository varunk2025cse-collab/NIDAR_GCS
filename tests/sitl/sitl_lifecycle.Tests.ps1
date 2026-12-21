Import-Module (Join-Path $PSScriptRoot "..\..\deploy\sitl\sitl_lifecycle.psm1") -Force

Describe "Invoke-SitlFleetStartup offline lifecycle" {
  BeforeEach {
    $script:failureStage = ""
    $script:startedIds = @()
    $script:cleanedIds = @()
    $script:manifestCount = 0
    $script:specs = @(
      [pscustomobject]@{ drone_id = "D1"; system_id = 1 },
      [pscustomobject]@{ drone_id = "D2"; system_id = 2 },
      [pscustomobject]@{ drone_id = "D3"; system_id = 3 }
    )
  }

  It "cleans every process registered before a later startup stage fails" {
    foreach ($stage in @("start", "capture", "listener", "record", "manifest")) {
      $script:failureStage = $stage
      $script:startedIds = @()
      $script:cleanedIds = @()
      $script:manifestCount = 0
      $start = {
        param($spec)
        if ($script:failureStage -eq "start" -and $spec.drone_id -eq "D2") {
          throw "injected start failure"
        }
        $process = [pscustomobject]@{ Id = $spec.system_id + 100 }
        $script:startedIds += $process.Id
        return $process
      }
      $capture = {
        param($owned, $spec)
        if ($script:failureStage -eq "capture" -and $spec.drone_id -eq "D2") {
          throw "injected process capture failure"
        }
        $owned.process_path = "approved-test-path"
        $owned.process_started_at = "2026-01-01T00:00:00Z"
        return $owned
      }
      $listener = {
        param($owned, $spec)
        if ($script:failureStage -eq "listener" -and $spec.drone_id -eq "D2") {
          throw "injected listener timeout"
        }
      }
      $record = {
        param($owned, $spec)
        if ($script:failureStage -eq "record" -and $spec.drone_id -eq "D2") {
          throw "injected manifest row failure"
        }
        return [pscustomobject]@{ drone_id = $spec.drone_id; pid = $owned.pid }
      }
      $write = {
        param($records)
        if ($script:failureStage -eq "manifest") { throw "injected manifest write failure" }
        $script:manifestCount = $records.Count
      }
      $cleanup = {
        param($owned)
        $script:cleanedIds += $owned.pid
      }

      { Invoke-SitlFleetStartup -VehicleSpecs $script:specs -StartProcess $start `
          -CaptureProcess $capture -WaitForListener $listener `
          -CreateVehicleRecord $record -WriteManifest $write -CleanupProcess $cleanup } |
        Should Throw
      $script:cleanedIds | Should Be $script:startedIds
    }
  }

  It "writes a manifest only after all three independently represented vehicles pass" {
    $start = { param($spec) return [pscustomobject]@{ Id = $spec.system_id + 100 } }
    $capture = {
      param($owned, $spec)
      $owned.process_path = "approved-test-path"
      $owned.process_started_at = "2026-01-01T00:00:00Z"
      return $owned
    }
    $listener = { param($owned, $spec) }
    $record = { param($owned, $spec) return [pscustomobject]@{ drone_id = $spec.drone_id } }
    $write = { param($records) $script:manifestCount = $records.Count }
    $cleanup = { param($owned) $script:cleanedIds += $owned.pid }

    $records = Invoke-SitlFleetStartup -VehicleSpecs $script:specs -StartProcess $start `
      -CaptureProcess $capture -WaitForListener $listener `
      -CreateVehicleRecord $record -WriteManifest $write -CleanupProcess $cleanup

    $records.Count | Should Be 3
    $script:manifestCount | Should Be 3
    $script:cleanedIds.Count | Should Be 0
  }

  It "reports partial-start cleanup failures instead of hiding them" {
    $start = { param($spec) return [pscustomobject]@{ Id = $spec.system_id + 100 } }
    $capture = {
      param($owned, $spec)
      $owned.process_path = "approved-test-path"
      $owned.process_started_at = "2026-01-01T00:00:00Z"
      return $owned
    }
    $listener = { param($owned, $spec) if ($spec.drone_id -eq "D2") { throw "listener failure" } }
    $record = { param($owned, $spec) return [pscustomobject]@{ drone_id = $spec.drone_id } }
    $write = { param($records) }
    $cleanup = {
      param($owned)
      if ($owned.pid -eq 101) { throw "process did not exit" }
    }

    {
      Invoke-SitlFleetStartup -VehicleSpecs $script:specs -StartProcess $start `
        -CaptureProcess $capture -WaitForListener $listener `
        -CreateVehicleRecord $record -WriteManifest $write -CleanupProcess $cleanup
    } | Should Throw "cleanup incomplete"
  }
}

Describe "Stop-SitlProcessAndConfirm offline lifecycle" {
  It "throws if a stop request times out without process exit" {
    $script:stopCalled = $false
    $script:waitCalled = $false
    $process = [pscustomobject]@{ Id = 1234 }
    {
      Stop-SitlProcessAndConfirm -ProcessObject $process `
        -StopProcess { param($p) $script:stopCalled = $true } `
        -WaitForExit { param($p) $script:waitCalled = $true } `
        -HasExited { param($p) return $false }
    } | Should Throw
    $script:stopCalled | Should Be $true
    $script:waitCalled | Should Be $true
  }

  It "reports success only after the process handle reports exit" {
    $script:exited = $false
    $process = [pscustomobject]@{ Id = 1234 }
    {
      Stop-SitlProcessAndConfirm -ProcessObject $process `
        -StopProcess { param($p) } `
        -WaitForExit { param($p) $script:exited = $true } `
        -HasExited { param($p) return $script:exited }
    } | Should Not Throw
  }
}
