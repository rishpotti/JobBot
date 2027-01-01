<#
.SYNOPSIS
  The scheduled morning apply ("JobBot Morning Apply", daily 11:00): the top N ready jobs on proven ATSs, unattended.

.DESCRIPTION
  1. Skips while the pause switch is on (`python -m scripts.pause on`).
  2. Asks `apply_tools proven-ats` for the ATSs with at least one live application that went through and no critical
     error (Workday included). None proven: nothing runs.
  3. Starts `apply_session.ps1 -Scheduled -N <N> -Ats <proven>`: an /apply-batch session in its own window with Remote
     Control ("JobBot morning apply <date>" in the Claude app). It claims the best ready rows on those ATSs only, and
     each submits without a go. An uncovered question, a login wall or failed presubmit checks still end that job as
     needs_human, not a guess.
  Log: logs/morning_apply.log.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\morning_apply.ps1 -DryRun    # show what would run
#>
param(
    [ValidateRange(1, 5)][int]$N = 2,
    [string]$ClaudePath = "",
    [string]$CandidateDir = "",
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'
$Repo = Split-Path -Parent $PSScriptRoot
Set-Location $Repo
$env:PYTHONUTF8 = '1'
if ($CandidateDir) { $env:JOBBOT_CANDIDATE_DIR = $CandidateDir }
$log = Join-Path $Repo 'logs\morning_apply.log'
New-Item -ItemType Directory -Force -Path (Split-Path $log) | Out-Null
function Write-Log([string]$msg) {
    $line = "{0} {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $msg
    Write-Host $line
    Add-Content -Path $log -Value $line -Encoding UTF8
}

& python -m scripts.pause check *> $null
if ($LASTEXITCODE -eq 10) { Write-Log "paused: no morning apply"; exit 0 }

$proven = (& python -m scripts.apply_tools proven-ats | Out-String).Trim()
if ($LASTEXITCODE -ne 0) { Write-Log "proven-ats failed (exit $LASTEXITCODE)"; exit 1 }
if (-not $proven) { Write-Log "no proven ATS yet: no morning apply"; exit 0 }
if ($proven -notmatch '^[a-z0-9_,]+$') { Write-Log "unexpected proven-ats output; stopping"; exit 1 }

if ($DryRun) { Write-Log "dry run: would start an unattended session for the top $N ready jobs on $proven"; exit 0 }

Write-Log "starting: top $N ready jobs on $proven (unattended)"
$session = Join-Path $PSScriptRoot 'apply_session.ps1'
$argList = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', ('"{0}"' -f $session), '-Scheduled', '-N', $N,
             '-Ats', $proven)
if ($ClaudePath) { $argList += @('-ClaudePath', ('"{0}"' -f $ClaudePath)) }
# its own visible window, like a session you start: Remote Control and the Chrome extension need the desktop session
$p = Start-Process powershell -ArgumentList $argList -PassThru -Wait
Write-Log "session ended (exit $($p.ExitCode))"
exit $p.ExitCode
