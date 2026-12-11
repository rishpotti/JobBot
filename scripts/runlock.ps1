<#
.SYNOPSIS
  The one-run-at-a-time lock (work\rating.lock) shared by run_rating.ps1 and run_contacts.ps1 (dot-source this file).
  scripts\runlock.py reads the same file (dashboard apply button, `python -m scripts.runlock status`).
.DESCRIPTION
  The lock file holds "PID|StartFileTimeUtc": the holder's process id and its start time. A lock is honored only
  while a process with that PID exists AND started at that time, so a task killed by the Task Scheduler
  ExecutionTimeLimit (which never reaches its `finally`) or a reused PID leaves a stale lock that is replaced.
  The lock is created atomically with CreateNew, so two runs starting together cannot both win.
#>

$script:LockToleranceTicks = 20000000   # 2 s in FILETIME ticks

function Test-JobBotLockLive([string]$Path) {
    if (-not (Test-Path $Path)) { return $false }
    $raw = ((Get-Content $Path -ErrorAction SilentlyContinue | Select-Object -First 1) -as [string])
    if (-not $raw -or -not $raw.Trim()) {
        # a holder that has created the file but not yet written its PID: live for a few seconds
        $age = (Get-Date) - (Get-Item $Path -ErrorAction SilentlyContinue).LastWriteTime
        return ($age.TotalSeconds -lt 10)
    }
    $parts = $raw.Trim().Split('|')
    $lockPid = 0
    if (-not [int]::TryParse($parts[0], [ref]$lockPid) -or $lockPid -le 0) { return $false }
    $proc = Get-Process -Id $lockPid -ErrorAction SilentlyContinue
    if (-not $proc) { return $false }
    if ($parts.Count -lt 2) { return ($proc.ProcessName -match 'powershell|pwsh') }   # an old lock without a start time
    $recorded = 0L
    if (-not [long]::TryParse($parts[1], [ref]$recorded)) { return $false }
    try { $actual = $proc.StartTime.ToFileTimeUtc() } catch { return $false }
    return ([Math]::Abs($actual - $recorded) -le $script:LockToleranceTicks)
}

function Enter-JobBotLock([string]$Path) {
    <# True when this process now holds the lock; False when another live run holds it. #>
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $Path) | Out-Null
    $me = Get-Process -Id $PID
    $payload = [Text.Encoding]::ASCII.GetBytes("$PID|$($me.StartTime.ToFileTimeUtc())")
    for ($attempt = 1; $attempt -le 2; $attempt++) {
        try {
            $fs = [IO.File]::Open($Path, 'CreateNew', 'Write', 'None')
            try { $fs.Write($payload, 0, $payload.Length) } finally { $fs.Dispose() }
            return $true
        } catch [IO.IOException] {
            if (Test-JobBotLockLive $Path) { return $false }
            Remove-Item -Path $Path -ErrorAction SilentlyContinue   # stale: its owner is gone
        }
    }
    return $false
}

function Exit-JobBotLock([string]$Path) {
    <# Removes the lock only when it is ours (a stale-lock replacement by another run must not be deleted). #>
    $raw = ((Get-Content $Path -ErrorAction SilentlyContinue | Select-Object -First 1) -as [string])
    if ($raw -and $raw.StartsWith("$PID|")) { Remove-Item -Path $Path -ErrorAction SilentlyContinue }
}
