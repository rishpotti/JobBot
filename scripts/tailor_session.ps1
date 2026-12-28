<#
.SYNOPSIS
  Start a /retailor session in Claude Code for the given jobs (the dashboard's "Tailor selected" button runs this in a
  new terminal). Never-tailored rated rows end as `manual`: you apply by hand and apply sessions skip them.
  -Force (the dashboard's "Re-tailor selected"): re-tailor ready/manual rows even when their resume is current; each
  keeps its status.

.PARAMETER Phone
  Started by the laptop agent for a command queued in the web app (needs -CommandId). Questions stay in the chat:
  the session is named "JobBot tailor #<CommandId>" in the Claude app (Remote Control) for answering from the phone.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\tailor_session.ps1 -Job "ashby:abc...,lever:def..." [-Dry]
  powershell -ExecutionPolicy Bypass -File scripts\tailor_session.ps1 -Phone -CommandId 42 -Job "ashby:abc..." [-Force]
#>
param(
    [Parameter(Mandatory = $true)][string]$Job,
    [switch]$Dry,
    [switch]$Force,
    [switch]$Phone,
    [ValidateRange(0, 2147483647)][long]$CommandId = 0,
    [string]$ClaudePath = ""
)

$ErrorActionPreference = 'Stop'
# The window has no -NoExit, so show a startup error before it closes.
# With -Phone nobody is at the console: never wait for Enter, and exit non-zero so the agent records "failed".
trap { Write-Host $_ -ForegroundColor Red; if (-not $Phone) { Read-Host 'Press Enter to close' }; exit 1 }
$Repo = Split-Path -Parent $PSScriptRoot
Set-Location $Repo
$env:PYTHONUTF8 = '1'
$tectonicDir = Join-Path $HOME '.jobbot\bin'   # render_resume compiles with tectonic
if (Test-Path $tectonicDir) { $env:PATH = "$tectonicDir;$env:PATH" }
if (-not $ClaudePath) { $ClaudePath = (Get-Command claude -ErrorAction Stop).Source }

if ($Phone -and $CommandId -lt 1) { throw "-Phone needs -CommandId" }
$keys = @($Job -split ',' | ForEach-Object { $_.Trim() } | Where-Object { $_ })
if ($keys.Count -lt 1 -or $keys.Count -gt 25) { throw "give 1 to 25 job keys" }
foreach ($k in $keys) { if ($k -notmatch '^[A-Za-z0-9][A-Za-z0-9:._\-/%?=~+]{0,299}$') { throw "bad job key: $k" } }
$prompt = "/retailor " + ($keys -join ' ')
if ($Force) { $prompt += " force" }
if ($Dry) { $prompt += " dry" }

# Keep in sync with the allowed-tools of .claude/skills/retailor and tailor-resume (no settings files are edited).
$Allowed = @(
    'Read', 'Write(/work/**)', 'Edit(/work/**)', 'Agent', 'Skill',
    'Bash(python -m scripts.runlock status*)', 'Bash(python -m scripts.rating_tools *)',
    'Bash(python -m scripts.sheet export-tailor-backlog *)', 'Bash(python -m scripts.sheet import-ratings *)',
    'Bash(python -m scripts.render_resume *)', 'Bash(python -m scripts.coverage *)',
    'PowerShell(python -m scripts.runlock status*)', 'PowerShell(python -m scripts.rating_tools *)',
    'PowerShell(python -m scripts.sheet export-tailor-backlog *)', 'PowerShell(python -m scripts.sheet import-ratings *)',
    'PowerShell(python -m scripts.render_resume *)', 'PowerShell(python -m scripts.coverage *)'
)
# Questions are always in the chat (typed here or from the Claude app over Remote Control), also with -Phone.
Remove-Item Env:JOBBOT_APPROVAL_CHANNEL -ErrorAction SilentlyContinue
Remove-Item Env:JOBBOT_COMMAND_ID -ErrorAction SilentlyContinue
$Allowed = $Allowed -join ','

$ends = $(if ($Force) { 'each keeps its status' } else { 'each ends as manual (you apply by hand)' })
Write-Host "Tailor session for $($keys.Count) job(s): $ends. The window closes about 30 s after RETAILOR: ok." -ForegroundColor Cyan
Write-Host "Starting: claude `"$prompt`""
$log = Join-Path $Repo 'logs\dashboard_actions.jsonl'
New-Item -ItemType Directory -Force -Path (Split-Path $log) | Out-Null
$entry = @{ ts = (Get-Date).ToUniversalTime().ToString('s') + 'Z'; action = 'tailor_session'; n = $keys.Count
            dry = [bool]$Dry; force = [bool]$Force; phone = [bool]$Phone; command_id = $CommandId } | ConvertTo-Json -Compress
[IO.File]::AppendAllText($log, $entry + "`n", (New-Object Text.UTF8Encoding($false)))
# When /retailor ends ok it runs `rating_tools session-done`; a hidden watcher then stops claude about 30 seconds later
# and this window closes. After an error or a busy lock it stays open so you can read it.
$env:JOBBOT_TAILOR_SESSION = 't{0}-{1}' -f (Get-Date -Format 'yyyyMMddHHmmss'), $PID
Start-Process powershell -WindowStyle Hidden -ArgumentList @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File',
    ('"{0}"' -f (Join-Path $PSScriptRoot 'apply_session_watch.ps1')), '-ParentPid', $PID, '-Session',
    $env:JOBBOT_TAILOR_SESSION, '-MarkerDir', 'tailor_sessions') | Out-Null
# The prompt goes first: --allowedTools takes a list and would swallow a prompt placed after it.
# Remote Control is on from the start, so the session shows up in the Claude app on your phone.
$rcName = $(if ($Phone) { "JobBot tailor #$CommandId" } else { "JobBot tailor " + (Get-Date -Format 'MMM d HH:mm') })
& $ClaudePath $prompt --model sonnet --remote-control $rcName --permission-mode default --allowedTools $Allowed
$code = $LASTEXITCODE
$done = Join-Path $Repo "work\tailor_sessions\session-$($env:JOBBOT_TAILOR_SESSION).done"
$doneMarker = Test-Path $done
if ($doneMarker) { Remove-Item $done -Force }   # closed by the watcher after RETAILOR: ok: nothing to show
elseif ($code -and -not $Phone) { Write-Host "claude exited with code $code." -ForegroundColor Yellow; Read-Host 'Press Enter to close' }
# -Phone: the agent reads this exit code (done / failed). A session closed by the watcher after its done marker is a success.
if ($Phone) {
    if ($doneMarker) { exit 0 }
    if ($code) { Write-Host "claude exited with code $code." -ForegroundColor Yellow; exit [int]$code }
    exit 0
}
