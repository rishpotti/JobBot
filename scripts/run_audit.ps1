<#
.SYNOPSIS
  Runs the weekly audit unattended: `claude -p "/weekly-audit"` writes logs\audit-<date>.md (applier efficiency, a ratings sample, proposed changes) and sends one push. It only proposes changes; it never edits instructions or code.
.PARAMETER Dry
  Rehearsal: runs python -m scripts.audit_tools ratings-sample --dry-run and apply_tools efficiency --dry-run only, no claude call.
.PARAMETER CandidateDir
  Folder with the candidate files; exported as JOBBOT_CANDIDATE_DIR (default: <repo>\candidate).
.PARAMETER ClaudePath
  Full path to claude.exe (the installer passes it; otherwise resolved from PATH).
#>
param(
    [switch]$Dry,
    [string]$CandidateDir = "",
    [string]$ClaudePath = ""
)

# ---- Tools pre-approved for the unattended run (keep in sync with allowed-tools in .claude/skills/weekly-audit) ----
$AllowedTools = @(
    'Read(/work/**)',
    'Read(/.claude/agents/**)',
    'Edit(/logs/audit-*.md)',
    # On Windows Claude Code runs shell commands with its PowerShell tool, so each command is pre-approved for both tools.
    'Bash(python -m scripts.apply_tools efficiency*)',
    'Bash(python -m scripts.audit_tools *)',
    'Bash(python -m scripts.notify audit*)',
    'PowerShell(python -m scripts.apply_tools efficiency*)',
    'PowerShell(python -m scripts.audit_tools *)',
    'PowerShell(python -m scripts.notify audit*)'
) -join ','
# --------------------------------------------------------------------------------------------------------------------

$ErrorActionPreference = 'Continue'
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$OutputEncoding = [Text.Encoding]::UTF8
$env:JOBBOT_SCHEDULED = '1'
. (Join-Path $PSScriptRoot 'runlock.ps1')
$Repo = Split-Path -Parent $PSScriptRoot
Set-Location $Repo
$day = Get-Date -Format 'yyyy-MM-dd'
New-Item -ItemType Directory -Force -Path (Join-Path $Repo 'logs') | Out-Null
$LogFile = Join-Path $Repo "logs\audit-$day.log"
$JsonFile = Join-Path $Repo "logs\audit-$day.json"
$ErrFile = Join-Path $Repo "logs\audit-$day.err.log"

function Write-Log([string]$msg) {
    $line = "{0} {1}" -f (Get-Date -Format 's'), $msg
    Add-Content -Path $LogFile -Value $line -Encoding UTF8
    Write-Host $line
}

if ($CandidateDir) { $env:JOBBOT_CANDIDATE_DIR = $CandidateDir }
if (-not $ClaudePath) {
    $cmd = Get-Command claude -ErrorAction SilentlyContinue
    if ($cmd) { $ClaudePath = $cmd.Source }
}
& python -m scripts.pause check 2>&1 | ForEach-Object { Write-Log "pause: $_" }
if ($LASTEXITCODE -eq 10) { Write-Log "skipped: paused (python -m scripts.pause off to resume)"; exit 0 }

if ($Dry) {
    & python -m scripts.apply_tools efficiency --days 7 --dry-run 2>&1 | ForEach-Object { Write-Log "efficiency: $_" }
    & python -m scripts.audit_tools ratings-sample --n 12 --dry-run 2>&1 | ForEach-Object { Write-Log "ratings-sample: $_" }
    Write-Log "dry run: claude was not called"
    exit 0
}

# ---- Share the rating run's lock (work\rating.lock): wait for a running rating or contacts run, then hold it ----
$LockFile = Join-Path $Repo 'work\rating.lock'
$waitedMin = 0
$haveLock = Enter-JobBotLock $LockFile
while (-not $haveLock -and $waitedMin -lt 45) {
    if ($waitedMin -eq 0) { Write-Log "waiting for the running rating run to finish (up to 45 min)" }
    Start-Sleep -Seconds 60
    $waitedMin++
    $haveLock = Enter-JobBotLock $LockFile
}
if (-not $haveLock) {
    Write-Log "skipped: the rating run still holds work\rating.lock after 45 min"
    exit 0
}
$status = 'error'
$exit = 1
try {
    $started = Get-Date
    Write-Log "start: /weekly-audit"
    if (-not $ClaudePath -or -not (Test-Path $ClaudePath)) {
        Write-Log "ERROR: claude CLI not found"
    } else {
        $out = @()
        try {
            $out = & $ClaudePath -p '/weekly-audit' --model opus --permission-mode default --max-turns 60 `
            --output-format json --allowedTools $AllowedTools 2> $ErrFile
            $exit = $LASTEXITCODE
        } catch {
            Write-Log "claude invocation failed: $($_.Exception.Message)"
            $exit = 1
        }
        if ($null -eq $exit) { $exit = 1 }
        if ((Test-Path $ErrFile) -and (Get-Item $ErrFile).Length -gt 0) { Write-Log "claude wrote to stderr; see $ErrFile" }
        $text = ($out | ForEach-Object { "$_" }) -join "`n"
        Set-Content -Path $JsonFile -Value $text -Encoding UTF8
        Write-Log "claude exited with $exit; result saved to $JsonFile"
        $isError = $false
        $runOk = $false
        try {
            $result = $text | ConvertFrom-Json
            $isError = [bool]$result.is_error
            $runOk = "$($result.result)" -match 'RUN_STATUS: ok\s*$'
            if (-not $runOk) { $isError = $true; Write-Log "skill did not finish with 'RUN_STATUS: ok'" }
            $denied = @($result.permission_denials).Count
            if ($denied -gt 0) {
                $isError = $true
                foreach ($d in $result.permission_denials) { Write-Log ("denied: " + $d.tool_name + " " + ("$($d.tool_input.command)" -replace '\s+', ' ')) }
            }
            if ($result.result) { Write-Log ("result: " + (("$($result.result)" -replace '\s+', ' ')).Substring(0, [Math]::Min(300, "$($result.result)".Length))) }
        } catch {
            $isError = $true
            Write-Log "could not parse claude JSON output: $($_.Exception.Message)"
        }
        if ($exit -eq 0 -and -not $isError -and $runOk) { $status = 'ok' }
    }
    $seconds = [int]((Get-Date) - $started).TotalSeconds
    Write-Log "done: status=$status seconds=$seconds"
} finally {
    Exit-JobBotLock $LockFile
}
if ($status -eq 'ok') { exit 0 } else { exit $(if ($exit) { $exit } else { 1 }) }
