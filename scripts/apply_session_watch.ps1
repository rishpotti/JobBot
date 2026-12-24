<#
.SYNOPSIS
  Hidden helper started by apply_session.ps1 and tailor_session.ps1: closes the session window once its work is over.

.DESCRIPTION
  The apply-batch skill's last step runs `apply_tools session-done`, which writes work\apply\session-<id>.done.
  This watcher waits for that file, gives the user -GraceSeconds to read the summary, then stops the claude process
  of that window (child of -ParentPid). apply_session.ps1 then removes the marker, ends, and the window closes.
  -MarkerDir tailor_sessions: the same for a /retailor window (`rating_tools session-done` writes
  work\tailor_sessions\session-<id>.done).
  It exits by itself when the window is closed first. Never touches any other process.
#>
param(
    [Parameter(Mandatory)][int]$ParentPid,
    [Parameter(Mandatory)][ValidatePattern('^[A-Za-z0-9_-]{1,40}$')][string]$Session,
    [ValidateRange(0, 3600)][int]$GraceSeconds = 30,
    [ValidateSet('apply', 'tailor_sessions')][string]$MarkerDir = 'apply'
)
$ErrorActionPreference = 'SilentlyContinue'
$Repo = Split-Path -Parent $PSScriptRoot
$marker = Join-Path $Repo "work\$MarkerDir\session-$Session.done"

while ($true) {
    Start-Sleep -Seconds 5
    if (-not (Get-Process -Id $ParentPid -ErrorAction SilentlyContinue)) { exit 0 }  # window already closed
    if (-not (Test-Path $marker)) { continue }
    $age = ((Get-Date) - (Get-Item $marker).LastWriteTime).TotalSeconds
    if ($age -lt $GraceSeconds) { continue }
    $kids = Get-CimInstance Win32_Process -Filter "ParentProcessId=$ParentPid" | Where-Object { $_.Name -like 'claude*' }
    foreach ($k in $kids) { & taskkill.exe /T /F /PID $k.ProcessId | Out-Null }
    exit 0
}
