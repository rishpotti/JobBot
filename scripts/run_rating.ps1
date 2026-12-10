<#
.SYNOPSIS
  Runs the unattended rating loop: `claude -p "/rate-jobs"`, then records the run in the Sheet's Runs tab.
.PARAMETER Dry
  Rehearsal: runs "/rate-jobs dry" (no Sheet writes except reads) and skips log-run's Sheet write.
.PARAMETER Fresh
  Runs "/rate-jobs fresh": only rows posted in the last 24h, tailors hot rows only, pushes hot rows to the phone.
  Logs to logs\rating-fresh-<day>.* so it never mixes with the daily run.
.PARAMETER MaxChunks
  Live daily runs repeat /rate-jobs (60 rows per chunk, best keyword/tier match first) until the skill reports
  "nothing to rate", a chunk fails (e.g. a usage limit), or MaxChunks is reached. Default 10 for the daily run,
  1 for -Dry (a dry chunk writes nothing, so repeating would re-rate the same rows) and for -Fresh.
  Live runs first fill missing posting text (`scripts.backfill_text`, --max 150 daily / 25 fresh; skipped while paused).
  Skipped entirely, or stopped between chunks, while paused: `python -m scripts.pause on [--hours N] [--now]`.
.PARAMETER CandidateDir
  Folder with the candidate files; exported as JOBBOT_CANDIDATE_DIR (default: <repo>\candidate).
.PARAMETER ClaudePath
  Full path to claude.exe (the installer passes it; otherwise resolved from PATH).
#>
param(
    [switch]$Dry,
    [switch]$Fresh,
    [int]$MaxChunks = 0,
    [string]$CandidateDir = "",
    [string]$ClaudePath = ""
)

# ---- Tools pre-approved for the unattended run (keep in sync with the allowed-tools in .claude/skills) ----
$AllowedTools = @(
    'Read',
    'Glob',
    'Grep',
    'Edit(/work/**)',
    'Edit(/resumes/**)',
    # On Windows Claude Code runs shell commands with its PowerShell tool, so each
    # command is pre-approved for both tools (the Dec 8 rehearsal was denied with Bash-only rules).
    'Bash(python -m scripts.sheet *)',
    'Bash(python -m scripts.rating_tools *)',
    'Bash(python -m scripts.coverage *)',
    'Bash(python -m scripts.render_resume *)',
    'Bash(python -m scripts.notify hot*)',
    'PowerShell(python -m scripts.sheet *)',
    'PowerShell(python -m scripts.rating_tools *)',
    'PowerShell(python -m scripts.coverage *)',
    'PowerShell(python -m scripts.render_resume *)',
    'PowerShell(python -m scripts.notify hot*)',
    'Agent',
    'Skill'
) -join ','
# -------------------------------------------------------------------------------------------------------

$ErrorActionPreference = 'Continue'
$Repo = Split-Path -Parent $PSScriptRoot
Set-Location $Repo
$day = Get-Date -Format 'yyyy-MM-dd'
New-Item -ItemType Directory -Force -Path (Join-Path $Repo 'logs') | Out-Null
$logName = if ($Fresh) { "rating-fresh-$day" } else { "rating-$day" }
$LogFile = Join-Path $Repo "logs\$logName.log"
$JsonFile = Join-Path $Repo "logs\$logName.json"
$ErrFile = Join-Path $Repo "logs\$logName.err.log"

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
$prompt = '/rate-jobs' + $(if ($Fresh) { ' fresh' } else { '' }) + $(if ($Dry) { ' dry' } else { '' })
if ($MaxChunks -le 0) { $MaxChunks = $(if ($Dry -or $Fresh) { 1 } else { 10 }) }
$finalStatus = 'ok'
$finalExit = 0

# ---- One rating run at a time: daily and fresh runs share work/ files ----
$LockFile = Join-Path $Repo 'work\rating.lock'
New-Item -ItemType Directory -Force -Path (Join-Path $Repo 'work') | Out-Null
if (Test-Path $LockFile) {
    $lockPid = 0
    [void][int]::TryParse(((Get-Content $LockFile -ErrorAction SilentlyContinue | Select-Object -First 1) -as [string]), [ref]$lockPid)
    $holder = if ($lockPid -gt 0) { Get-Process -Id $lockPid -ErrorAction SilentlyContinue } else { $null }
    if ($holder -and $holder.ProcessName -match 'powershell|pwsh') {
        Write-Log "skipped: another rating run is active (pid $lockPid)"
        exit 0
    }
    Write-Log "removing stale lock (pid $lockPid)"
}
Set-Content -Path $LockFile -Value $PID -Encoding ASCII
$ProbeFile = Join-Path $Repo 'work\export_probe.jsonl'
$MinChunkRows = 10

try {
# ---- Posting-text backfill (live runs only, never while paused; a failure only logs a warning) ----
if (-not $Dry) {
    & python -m scripts.pause check 2>&1 | ForEach-Object { Write-Log "pause: $_" }
    if ($LASTEXITCODE -ne 10) {
        $backfillMax = $(if ($Fresh) { 25 } else { 150 })
        try {
            & python -m scripts.backfill_text --max $backfillMax 2>&1 | ForEach-Object { Write-Log "backfill: $_" }
            if ($LASTEXITCODE -ne 0) { Write-Log "WARNING: backfill_text failed with exit $LASTEXITCODE" }
        } catch {
            Write-Log "WARNING: backfill_text failed: $($_.Exception.Message)"
        }
    }
}
for ($chunk = 1; $chunk -le $MaxChunks; $chunk++) {
& python -m scripts.pause check 2>&1 | ForEach-Object { Write-Log "pause: $_" }
if ($LASTEXITCODE -eq 10) { Write-Log "stopping before chunk ${chunk}: paused (python -m scripts.pause off to resume)"; break }
# Cheap pre-check (no Claude): how many rows would this chunk export? Skips empty fresh runs and tiny tail chunks.
$probeArgs = @('-m', 'scripts.sheet', 'export-new', '--max', '60', '--out', $ProbeFile, '--dry-run')
if ($Fresh) { $probeArgs += @('--fresh-hours', '24') }
$probe = (& python @probeArgs 2>&1 | ForEach-Object { "$_" }) -join "`n"
$probeN = -1
if ($LASTEXITCODE -eq 0 -and $probe -match 'exported (\d+) rows') { $probeN = [int]$Matches[1] }
Write-Log "pre-check: $probeN rows to rate"
if ($probeN -eq 0) { Write-Log "stopping before chunk ${chunk}: nothing to rate"; break }
if ($probeN -gt 0 -and $probeN -lt $MinChunkRows -and $chunk -gt 1) {
    Write-Log "stopping before chunk ${chunk}: only $probeN rows left (rest wait for the daily cap, per-company limit or posting text)"
    break
}
$started = Get-Date
$nothingLeft = $false
Write-Log "start: $prompt chunk $chunk/$MaxChunks (candidate dir: $(if ($env:JOBBOT_CANDIDATE_DIR) { $env:JOBBOT_CANDIDATE_DIR } else { 'default' }))"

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
        $out = & $ClaudePath -p $prompt --model sonnet --permission-mode default --max-turns 200 `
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
        $nothingLeft = "$($result.result)" -match 'nothing to rate'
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
$logArgs = @('-m', 'scripts.sheet', 'log-run', '--mode', $(if ($Fresh) { 'rating-fresh' } else { 'rating' }), '--status', $status,
             '--note', $note, '--duration', "$seconds")
if ($Dry) { $logArgs += '--dry-run' }
& python @logArgs 2>&1 | ForEach-Object { Write-Log "log-run: $_" }
if ($LASTEXITCODE -ne 0) { Write-Log "WARNING: log-run failed with exit $LASTEXITCODE" }
& python -m scripts.dashboard 2>&1 | ForEach-Object { Write-Log "dashboard: $_" }
if ($LASTEXITCODE -ne 0) { Write-Log "WARNING: dashboard failed with exit $LASTEXITCODE" }

Write-Log "chunk $chunk done: status=$status $note"
if ($status -ne 'ok') {
    $finalStatus = $status
    $finalExit = $(if ($exit) { $exit } else { 1 })
    Write-Log "stopping: chunk $chunk did not finish ok (usage limit or error); rated rows so far are kept"
    break
}
if ($nothingLeft) { Write-Log "stopping: nothing left to rate"; break }
}

} finally {
    Remove-Item -Path $LockFile -ErrorAction SilentlyContinue
}

Write-Log "done: status=$finalStatus"
exit $finalExit
