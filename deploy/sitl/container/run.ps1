<#
.SYNOPSIS
  Build and use the ArduPilot SITL test container. SIMULATION ONLY.

.DESCRIPTION
    build             build the image (long; needs the internet)
    check             show what is in it and that it is closed off
    test <pytest...>  run the GCS's own tests inside it
  None of those starts the simulator. This one does. It needs the test stage
  that was approved, and keeps the logs in run\sitl\<time>:
    sitl -ApprovedStage G1 [-Fleet delivery] [-Scenario wind-5] <pytest...>

  The container has no network, no devices, no extra privileges and a read-only
  system. It sees only the folders listed below, read-only. The project's root,
  and with it .env, is never mounted.

.EXAMPLE
  .\deploy\sitl\container\run.ps1 build
  .\deploy\sitl\container\run.ps1 test tests/integration/test_f6_end_to_end.py
#>
param(
  [Parameter(Mandatory = $true, Position = 0)][ValidateSet("build", "check", "test", "sitl")][string]$Command,
  [ValidateSet("G1", "G2", "G3", "G4", "LQ")][string]$ApprovedStage,
  [ValidateSet("search", "delivery")][string]$Fleet = "delivery",
  [ValidateSet("", "wind-5", "wind-8", "pads-5", "pads-1.5")][string]$Scenario = "",
  [Parameter(ValueFromRemainingArguments = $true)][string[]]$Rest = @()
)
$ErrorActionPreference = "Stop"
$image = "rescueswarm-sitl:copter-4.6.3"
$repo = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot "..\..\.."))
if ($Command -eq "build") {
  docker build --progress plain --tag $image $PSScriptRoot
  exit $LASTEXITCODE
}
$options = @("run", "--rm", "--network", "none", "--read-only", "--cap-drop", "ALL",
  "--security-opt", "no-new-privileges", "--pids-limit", "512", "--memory", "6g", "--cpus", "6",
  "--tmpfs", "/tmp:size=512m", "--tmpfs", "/work:size=2g,uid=1000,gid=1000,mode=0700")
foreach ($item in @("app", "alembic", "alembic.ini", "companion", "config", "deploy", "docs",
    "pyproject.toml", "scripts", "tests", "frontend/src", "frontend/tests")) {
  $options += @("--mount", "type=bind,source=$(Join-Path $repo $item),target=/repo/$item,readonly")
}
# Tests start stand-in programs from /exec; everywhere else programs cannot run.
$options += @("--tmpfs", "/exec:exec,size=256m,uid=1000,gid=1000,mode=0700")
if ($Command -ne "sitl") {
  docker @options $image $Command @Rest
  exit $LASTEXITCODE
}
if (-not $ApprovedStage) { throw "sitl needs -ApprovedStage: the stage the operator approved." }
$evidence = Join-Path $repo ("run\sitl\{0}-{1}" -f $ApprovedStage, (Get-Date -Format "yyyyMMddTHHmmssfff"))
New-Item -ItemType Directory -Path $evidence | Out-Null
$options += @("--env", "RESCUESWARM_SITL_SCENARIO=$Scenario")
@("commit: $(git -C $repo rev-parse HEAD)", "uncommitted files:") + @(git -C $repo status --short) |
  Out-File -Encoding utf8 (Join-Path $evidence "gcs-version.txt")
$options += @("--mount", "type=bind,source=$evidence,target=/evidence")
docker @options $image sitl $ApprovedStage $Fleet @Rest
$code = $LASTEXITCODE
Write-Host "Evidence: $evidence"
exit $code
