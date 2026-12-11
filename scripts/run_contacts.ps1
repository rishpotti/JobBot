<#
.SYNOPSIS
  Runs the unattended contact-finding and outreach-drafting loop: `claude -p "/find-contacts"`, then records the run in the Sheet's Runs tab.
.PARAMETER Dry
  Rehearsal: runs "/find-contacts dry" (no Sheet writes except reads) and skips log-run's Sheet write.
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

# ---- Tools pre-approved for the unattended run (keep in sync with the allowed-tools in .claude/skills) ----
$AllowedTools = @(
    'Read',
    'Glob',
    'Grep',
    'Edit(/work/**)',
    'WebSearch',
    'mcp__claude_ai_Gmail__create_draft',
    # On Windows Claude Code runs shell commands with its PowerShell tool, so each
    # command is pre-approved for both tools (the Dec 8 rehearsal was denied with Bash-only rules).
    'Bash(python -m scripts.sheet *)',
    'Bash(python -m scripts.outreach_tools *)',
    'Bash(python -m scripts.find_emails *)',
    'PowerShell(python -m scripts.sheet *)',
    'PowerShell(python -m scripts.outreach_tools *)',
    'PowerShell(python -m scripts.find_emails *)'
) -join ','
# -------------------------------------------------------------------------------------------------------

$ErrorActionPreference = 'Continue'
# UTF-8 end to end: Sheet text (names, companies) otherwise crashes python's cp1252 stdout and garbles the log.
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$OutputEncoding = [Text.Encoding]::UTF8
$env:JOBBOT_SCHEDULED = '1'   # the skill's log-run is skipped (--unless-scheduled): this script logs the run
. (Join-Path $PSScriptRoot 'runlock.ps1')
$Repo = Split-Path -Parent $PSScriptRoot
Set-Location $Repo
$day = Get-Date -Format 'yyyy-MM-dd'
New-Item -ItemType Directory -Force -Path (Join-Path $Repo 'logs') | Out-Null
$LogFile = Join-Path $Repo "logs\contacts-$day.log"
$JsonFile = Join-Path $Repo "logs\contacts-$day.json"
$ErrFile = Join-Path $Repo "logs\contacts-$day.err.log"

function Write-Log([string]$msg) {
    $line = "{0} {1}" -f (Get-Date -Format 's'), $msg
    Add-Content -Path $LogFile -Value $line -Encoding UTF8
    Write-Host $line
}

if ($CandidateDir) { $env:JOBBOT_CANDIDATE_DIR = $CandidateDir }
$tectonicDir = Join-Path $HOME '.jobbot\bin'
if (Test-Path $tectonicDir) { $env:PATH = "$tectonicDir;$env:PATH" }

if (-not $ClaudePath) {
    $cmd = Get-Command claude -ErrorAction SilentlyContinue
    if ($cmd) { $ClaudePath = $cmd.Source }
}
& python -m scripts.pause check 2>&1 | ForEach-Object { Write-Log "pause: $_" }
if ($LASTEXITCODE -eq 10) { Write-Log "skipped: paused (python -m scripts.pause off to resume)"; exit 0 }
$prompt = if ($Dry) { '/find-contacts dry' } else { '/find-contacts' }

# ---- Share the rating run's lock (work\rating.lock): wait for a running rating run, then hold it ourselves ----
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
try {
$started = Get-Date
Write-Log "start: $prompt (candidate dir: $(if ($env:JOBBOT_CANDIDATE_DIR) { $env:JOBBOT_CANDIDATE_DIR } else { 'default' }))"

$status = 'error'
$note = ''
$exit = 1
if (-not $ClaudePath -or -not (Test-Path $ClaudePath)) {
    $note = 'claude CLI not found'
    Write-Log "ERROR: $note"
} else {
    $out = @()
    $exit = 1
    try {
        $out = & $ClaudePath -p $prompt --model sonnet --permission-mode default --max-turns 150 `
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
    $cost = $null
    $turns = $null
    $isError = $false
    $denied = 0
    $runOk = $false
    try {
        $result = $text | ConvertFrom-Json
        $cost = $result.total_cost_usd
        $turns = $result.num_turns
        $isError = [bool]$result.is_error
        $runOk = "$($result.result)" -match 'RUN_STATUS: ok\s*$'
        if (-not $runOk) {
            $isError = $true
            Write-Log "skill did not finish with 'RUN_STATUS: ok'"
        }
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
    $note = "exit=$exit cost_usd=$cost turns=$turns denied=$denied"
}

$seconds = [int]((Get-Date) - $started).TotalSeconds
$logArgs = @('-m', 'scripts.sheet', 'log-run', '--mode', 'contacts', '--status', $status,
             '--note', $note, '--duration', "$seconds")
if ($Dry) { $logArgs += '--dry-run' }
& python @logArgs 2>&1 | ForEach-Object { Write-Log "log-run: $_" }
if ($LASTEXITCODE -ne 0) { Write-Log "WARNING: log-run failed with exit $LASTEXITCODE" }
& python -m scripts.dashboard 2>&1 | ForEach-Object { Write-Log "dashboard: $_" }
if ($LASTEXITCODE -ne 0) { Write-Log "WARNING: dashboard failed with exit $LASTEXITCODE" }

Write-Log "done: status=$status $note"
} finally {
    Exit-JobBotLock $LockFile
}
if ($status -eq 'ok') { exit 0 } else { exit $(if ($exit) { $exit } else { 1 }) }
