<#
.SYNOPSIS
  Runs the sync once, the way the scheduled task does. Safe to run by hand.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\run_sync.ps1 -DryRun     # try it: writes nothing to Azure DevOps
  powershell -ExecutionPolicy Bypass -File scripts\run_sync.ps1             # a real (live) run of every enabled client
  powershell -ExecutionPolicy Bypass -File scripts\run_sync.ps1 -Client HMM-USA

  Exit codes: 0 success, 2 some items failed, 1 configuration or token problem, 10 Python not found.
#>
param(
    [string]$Client = "",                                  # empty means every enabled client
    [string]$EnvFile = (Join-Path $env:USERPROFILE ".adosync.env"),   # where the tokens live (the real profile folder, not $HOME)
    [switch]$DryRun,                                       # a dry run: reads only, opens no lock
    [int]$KeepLogDays = 30
)

# Native programs write progress to stderr, so do not turn those lines into errors.
$ErrorActionPreference = "Continue"

$Root = Split-Path -Parent $PSScriptRoot                   # the project folder (the one that holds src and config)
Set-Location $Root
$Python = Join-Path $Root ".venv\Scripts\python.exe"
$LogDir = Join-Path $Root "logs"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$Log = Join-Path $LogDir ("scheduled-" + (Get-Date -Format "yyyy-MM-dd") + ".log")

function Write-Log([string]$Message) {
    ("{0}  {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $Message) | Add-Content -Path $Log -Encoding UTF8
}

# Only one run at a time. A second start while one is active does nothing.
$created = $false
$mutex = New-Object System.Threading.Mutex($true, "Global\adosync-sync", [ref]$created)
if (-not $created) {
    Write-Log "Another run is still active. This start was skipped."
    $mutex.Dispose()
    exit 0
}

try {
    if (-not (Test-Path $Python))  { Write-Log "ERROR: Python not found at $Python"; exit 10 }
    # The token file is optional. Without it the sync reads the PAT_* variables from the user's environment.
    $envArgs = @()
    if (Test-Path -LiteralPath $EnvFile) {
        $envArgs = @("--env-file", $EnvFile)
    } else {
        Write-Log "Note: no token file at $EnvFile (running as $env:USERDOMAIN\$env:USERNAME). Using the user's environment variables."
    }

    $env:PYTHONPATH = Join-Path $Root "src"
    $mode = "live"
    if ($DryRun) { $mode = "dry_run" } else { $env:ADOSYNC_ALLOW_LIVE = "yes" }   # opens the live lock for this process only

    $cliArgs = @("-m", "adosync") + $envArgs + @("run", "--mode", $mode)
    if ($Client) { $cliArgs += @("--client", $Client) }

    Write-Log ("Starting ({0}): {1}" -f $mode, ($cliArgs -join " "))
    $output = & $Python @cliArgs 2>&1
    $code = $LASTEXITCODE
    $output | ForEach-Object { Add-Content -Path $Log -Value ("    " + $_) -Encoding UTF8 }
    Write-Log "Finished with exit code $code"

    Get-ChildItem $LogDir -Filter "scheduled-*.log" |
        Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-$KeepLogDays) } |
        Remove-Item -Force -ErrorAction SilentlyContinue

    exit $code
}
finally {
    $mutex.ReleaseMutex()
    $mutex.Dispose()
}
