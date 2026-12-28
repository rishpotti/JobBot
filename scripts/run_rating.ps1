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
.PARAMETER MinFreshRows
  Fresh runs only: skip the run (no claude, no cost) when the pre-check finds fewer than this many new rows to rate
  (default 3) and no hot rated row is waiting for a resume. Daily runs ignore it.
.PARAMETER Model
  Orchestrator model for the /rate-jobs session (default: haiku; pass sonnet to go back). Scorer and tailor
  subagents keep their own models.
.PARAMETER CandidateDir
  Folder with the candidate files; exported as JOBBOT_CANDIDATE_DIR (default: <repo>\candidate).
.PARAMETER ClaudePath
  Full path to claude.exe (the installer passes it; otherwise resolved from PATH).
#>
param(
    [switch]$Dry,
    [switch]$Fresh,
    [int]$MaxChunks = 0,
    [int]$MinFreshRows = 3,
    [string]$Model = '',
    [string]$CandidateDir = "",
    [string]$ClaudePath = ""
)

# ---- Tools pre-approved for the unattended run (keep in sync with the allowed-tools in .claude/skills) ----
$AllowedTools = @(
    'Read(/work/**)',
    'Glob(/work/**)',
    'Grep(/work/**)',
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
# UTF-8 end to end: Sheet text (company names, titles) otherwise crashes python's cp1252 stdout and garbles the log.
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$OutputEncoding = [Text.Encoding]::UTF8
$env:JOBBOT_SCHEDULED = '1'   # the skill's log-run is skipped (--unless-scheduled): this script logs the run with cost/turns
. (Join-Path $PSScriptRoot 'runlock.ps1')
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
# Orchestrator model (the skill inherits it; scorers stay haiku, tailors sonnet). Fresh runs on haiku since 2026-12-19,
# daily runs since 2026-12-25 (trial; -Model sonnet reverts).
if (-not $Model) { $Model = 'haiku' }
if ($MaxChunks -le 0) { $MaxChunks = $(if ($Dry -or $Fresh) { 1 } else { 10 }) }
$finalStatus = 'ok'
$finalExit = 0

# ---- One rating run at a time: daily and fresh runs share work/ files ----
$LockFile = Join-Path $Repo 'work\rating.lock'
New-Item -ItemType Directory -Force -Path (Join-Path $Repo 'work') | Out-Null
# Atomic acquire; a lock whose PID is gone or whose process start time differs (killed run, reused PID) is stale.
if (-not (Enter-JobBotLock $LockFile)) {
    Write-Log "skipped: another rating or contacts run is active (work\rating.lock)"
    exit 0
}
# With the Jobs backend in Postgres the run also holds the database lease `jobs-writer`, so GitHub Actions maintenance
# (.github/workflows/maintenance.yml) and this run never write Jobs together. Sheet backend: the lease is a no-op.
$LeaseHolder = "laptop:$($env:COMPUTERNAME):$PID"
# A busy lease (Actions maintenance, a few minutes) is waited out: poll every 60 s for up to 30 minutes, then skip.
# A database outage never blocks the run (lease-take then exits 0).
$leaseWaitedMin = 0
& python -m scripts.runlock lease-take --holder $LeaseHolder 2>&1 | ForEach-Object { Write-Log "lease: $_" }
while ($LASTEXITCODE -eq 11 -and $leaseWaitedMin -lt 30) {
    if ($leaseWaitedMin -eq 0) { Write-Log "waiting: Actions maintenance holds the jobs-writer lease; polling every 60 s for up to 30 minutes" }
    Start-Sleep -Seconds 60
    $leaseWaitedMin++
    & python -m scripts.runlock lease-take --holder $LeaseHolder 2>&1 | ForEach-Object { Write-Log "lease: $_" }
}
if ($LASTEXITCODE -eq 11) {
    Write-Log "skipped: the jobs-writer lease was still held by Actions maintenance after 30 minutes of waiting"
    Exit-JobBotLock $LockFile
    exit 0
}
if ($leaseWaitedMin -gt 0) { Write-Log "lease acquired after waiting $leaseWaitedMin minutes" }
$ProbeFile = Join-Path $Repo 'work\export_probe.jsonl'
$BacklogProbe = Join-Path $Repo 'work\backlog_probe.jsonl'
$MinChunkRows = 10
$lastBacklogSig = $null

try {
# ---- Posting-text backfill (live runs only, never while paused; a failure only logs a warning) ----
if (-not $Dry) {
    & python -m scripts.pause check 2>&1 | ForEach-Object { Write-Log "pause: $_" }
    $paused = ($LASTEXITCODE -eq 10)
    $maintenanceRecent = $false
    if (-not $paused) {
        # Actions maintenance (backfill + links) succeeded within 6 hours: skip ours (reprioritize/archive still run below)
        & python -m scripts.maintenance recent --hours 6 2>&1 | ForEach-Object { Write-Log "maintenance: $_" }
        $maintenanceRecent = ($LASTEXITCODE -eq 0)
    }
    if (-not $paused) {
      if (-not $maintenanceRecent) {
        $backfillMax = $(if ($Fresh) { 25 } else { 150 })
        $backfillMinutes = $(if ($Fresh) { 5 } else { 15 })   # wall-clock budget; it flushes and stops cleanly
        try {
            & python -m scripts.backfill_text --max $backfillMax --max-minutes $backfillMinutes 2>&1 | ForEach-Object { Write-Log "backfill: $_" }
            if ($LASTEXITCODE -ne 0) { Write-Log "WARNING: backfill_text failed with exit $LASTEXITCODE" }
        } catch {
            Write-Log "WARNING: backfill_text failed: $($_.Exception.Message)"
        }
        $linksMax = $(if ($Fresh) { 20 } else { 100 })
        $linksMinutes = $(if ($Fresh) { 3 } else { 10 })   # Indeed/aggregator rows -> the company's own link
        try {
            & python -m scripts.backfill_text --resolve-links --max $linksMax --max-minutes $linksMinutes 2>&1 | ForEach-Object { Write-Log "links: $_" }
            if ($LASTEXITCODE -ne 0) { Write-Log "WARNING: backfill_text --resolve-links failed with exit $LASTEXITCODE" }
        } catch {
            Write-Log "WARNING: backfill_text --resolve-links failed: $($_.Exception.Message)"
        }
      }
        try {
            & python -m scripts.notify ack-poll 2>&1 | ForEach-Object { Write-Log "accounts: $_" }
            if ($LASTEXITCODE -ne 0) { Write-Log "WARNING: notify ack-poll failed with exit $LASTEXITCODE" }
        } catch {
            Write-Log "WARNING: notify ack-poll failed: $($_.Exception.Message)"
        }
    }
}
for ($chunk = 1; $chunk -le $MaxChunks; $chunk++) {
# Renew the 150-minute lease (same holder; longer than one chunk, P3C-R2-02). Busy = it expired and Actions took it: stop rather than write alongside it.
& python -m scripts.runlock lease-take --holder $LeaseHolder 2>&1 | ForEach-Object { Write-Log "lease: $_" }
if ($LASTEXITCODE -eq 11) { Write-Log "stopping before chunk ${chunk}: lost the jobs-writer lease"; break }
& python -m scripts.pause check 2>&1 | ForEach-Object { Write-Log "pause: $_" }
if ($LASTEXITCODE -eq 10) { Write-Log "stopping before chunk ${chunk}: paused (python -m scripts.pause off to resume)"; break }
# Cheap pre-check (no Claude): how many rows would this chunk export? Skips empty fresh runs and tiny tail chunks.
$probeArgs = @('-m', 'scripts.sheet', 'export-new', '--max', '60', '--out', $ProbeFile, '--dry-run')
if ($Fresh) { $probeArgs += @('--fresh-hours', '24') }
$probe = (& python @probeArgs 2>&1 | ForEach-Object { "$_" }) -join "`n"
$probeN = -1
if ($LASTEXITCODE -eq 0 -and $probe -match 'exported (\d+) rows') { $probeN = [int]$Matches[1] }
if ($probeN -lt 0) {
    Write-Log ("WARNING: pre-check failed (exit $LASTEXITCODE): " + $probe.Substring(0, [Math]::Min(300, $probe.Length)))
}
# Rated rows that never got a resume (daily: all of them; fresh: hot ones only) also count as work for the chunk.
$backlogArgs = @('-m', 'scripts.sheet', 'export-tailor-backlog', '--max', '50', '--out', $BacklogProbe, '--dry-run')
if ($Fresh) { $backlogArgs += '--hot-only' }
$backlogOut = (& python @backlogArgs 2>&1 | ForEach-Object { "$_" }) -join "`n"
$backlogN = 0
$backlogSig = ''
if ($LASTEXITCODE -eq 0 -and $backlogOut -match 'backlog (\d+) rows') {
    $backlogN = [int]$Matches[1]
    if ($backlogN -gt 0) {
        $backlogSig = ((Get-Content $BacklogProbe -Encoding UTF8 | ForEach-Object { ($_ | ConvertFrom-Json).job_key }) -join ',')
    }
} elseif ($LASTEXITCODE -ne 0) {
    Write-Log ("WARNING: backlog pre-check failed (exit $LASTEXITCODE): " + $backlogOut.Substring(0, [Math]::Min(300, $backlogOut.Length)))
}
Write-Log "pre-check: $probeN rows to rate, $backlogN rated rows waiting for a resume"
if ($probeN -eq 0 -and $backlogN -le 0) { Write-Log "stopping before chunk ${chunk}: nothing to rate"; break }
# Fresh runs are small and mostly fixed cost: with too few new rows and no hot row waiting for a resume, wait for the next one.
if ($Fresh -and $probeN -ge 0 -and $probeN -lt $MinFreshRows -and $backlogN -le 0) {
    Write-Log "stopping before chunk ${chunk}: only $probeN new rows (fewer than $MinFreshRows) and no hot row waiting for a resume"
    break
}
# A chunk that leaves the same backlog behind made no progress (e.g. its rows cannot be tailored): do not loop on it.
$tinyNew = ($probeN -le 0 -or ($probeN -gt 0 -and $probeN -lt $MinChunkRows))
if ($chunk -gt 1 -and $tinyNew) {
    if ($backlogN -le 0) {
        Write-Log "stopping before chunk ${chunk}: only $probeN rows left (rest wait for the daily cap, per-company limit or posting text)"
        break
    }
    if ($backlogSig -eq $lastBacklogSig) {
        Write-Log "stopping before chunk ${chunk}: the previous chunk made no progress on the $backlogN backlog rows"
        break
    }
}
$lastBacklogSig = $backlogSig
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
        $out = & $ClaudePath -p $prompt --model $Model --permission-mode default --max-turns 200 `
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
        # a dedicated marker line; the words "nothing to rate" anywhere in the message no longer count
        $nothingLeft = "$($result.result)" -match '(?m)^\s*RUN_STATUS: nothing_to_rate\s*$'
        $runOk = ("$($result.result)" -match 'RUN_STATUS: ok\s*$') -or ("$($result.result)" -match 'RUN_STATUS: nothing_to_rate\s*$')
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

# Copy answers typed in the Questions tab into the answer bank, and put rows whose questions are now all answered
# back to ready.
if (-not $Dry -and -not $Fresh) {
    & python -m scripts.sheet bank-sync 2>&1 | ForEach-Object { Write-Log "bank-sync: $_" }
    if ($LASTEXITCODE -ne 0) { Write-Log "WARNING: bank-sync failed with exit $LASTEXITCODE" }
}
# Recompute priority for rows still in play: its recency part decays daily, so yesterday's value goes stale.
if (-not $Dry -and -not $Fresh) {
    & python -m scripts.sheet reprioritize 2>&1 | ForEach-Object { Write-Log "reprioritize: $_" }
    if ($LASTEXITCODE -ne 0) { Write-Log "WARNING: reprioritize failed with exit $LASTEXITCODE" }
}
# Move old skip/expired (3 days) and applied (30 days) rows to the Archive tab: keeps Jobs small for every reader.
if (-not $Dry -and -not $Fresh) {
    & python -m scripts.sheet archive 2>&1 | ForEach-Object { Write-Log "archive: $_" }
    if ($LASTEXITCODE -ne 0) { Write-Log "WARNING: archive failed with exit $LASTEXITCODE" }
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

# ---- Workday account pushes (live runs only, never while paused; a failure only logs a warning) ----
if (-not $Dry) {
    & python -m scripts.pause check 2>&1 | ForEach-Object { Write-Log "pause: $_" }
    if ($LASTEXITCODE -ne 10) {
        try {
            & python -m scripts.notify accounts 2>&1 | ForEach-Object { Write-Log "accounts: $_" }
            if ($LASTEXITCODE -ne 0) { Write-Log "WARNING: notify accounts failed with exit $LASTEXITCODE" }
        } catch {
            Write-Log "WARNING: notify accounts failed: $($_.Exception.Message)"
        }
        # Hot pushes also run here (no Claude): a run that stopped before its first chunk still sends hot rows that
        # are waiting (the skill's own step 11 covers the rows a chunk just rated; a row is pushed once).
        try {
            & python -m scripts.notify hot 2>&1 | ForEach-Object { Write-Log "hot: $_" }
            if ($LASTEXITCODE -ne 0) { Write-Log "WARNING: notify hot failed with exit $LASTEXITCODE" }
        } catch {
            Write-Log "WARNING: notify hot failed: $($_.Exception.Message)"
        }
    }
}

} finally {
    & python -m scripts.runlock lease-release --holder $LeaseHolder 2>&1 | ForEach-Object { Write-Log "lease: $_" }
    Exit-JobBotLock $LockFile
}

Write-Log "done: status=$finalStatus"
exit $finalExit
