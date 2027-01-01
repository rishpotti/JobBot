<#
.SYNOPSIS
  Start an /apply-batch session in Claude Code with Chrome, in one of two permission modes.

.DESCRIPTION
  Both modes pre-approve the apply tools (no permission prompts) and run with --permission-mode default, so the
  auto-mode classifier is not involved. The submit gate is your `go` in the chat (typed here or from the Remote Control
  app): after the applier reports awaiting_go, scripts/applier_guard.py blocks every click and keypress until the
  supervisor records your go with `apply_tools approve`.

  Supervised (default): every job waits for your go, including ATSs listed in targets.yaml auto_submit_ats.

  -Unattended: ATSs that are in auto_submit_ats AND have passed the scorecard submit without a go; everything else
  still waits for your go. Other guards: applier rules, the guard hook (URL allow-list, LinkedIn and mail blocked,
  action cap) and the presubmit checks. The web app starts one only when you ask, through the laptop agent.

  -Scheduled: the morning task (scripts/morning_apply.ps1, "JobBot Morning Apply"). Unattended, and every ATS with a
  proven live success (`apply_tools proven-ats`, Workday included) submits without a go. Nobody is at the console: a
  startup error exits non-zero instead of waiting for Enter.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\apply_session.ps1 -N 3
  powershell -ExecutionPolicy Bypass -File scripts\apply_session.ps1 -N 5 -Ats ashby -Unattended
  powershell -ExecutionPolicy Bypass -File scripts\apply_session.ps1 -Job lever:5688c106-... -Dry
  powershell -ExecutionPolicy Bypass -File scripts\apply_session.ps1 -N 2 -Job "ashby:abc...,lever:def..."   (the web app: Apply to selected)
  powershell -ExecutionPolicy Bypass -File scripts\apply_session.ps1 -Phone -CommandId 42 -N 3   (the laptop agent, from the web app)

.PARAMETER Phone
  Started by the laptop agent for a command queued in the web app (needs -CommandId); always supervised, never
  -Unattended. Approvals stay in the chat: the session is named "JobBot apply #<CommandId>" in the Claude app (Remote
  Control), where the user answers the Submit go, the permission prompt and any question from the phone.
#>
param(
    [ValidateRange(1, 25)][int]$N = 1,
    [string]$Ats = "",
    [string]$Job = "",
    [switch]$Dry,
    [switch]$Unattended,
    [switch]$Phone,
    [switch]$Scheduled,
    [ValidateRange(0, 2147483647)][long]$CommandId = 0,
    [string]$ClaudePath = "",
    [switch]$KeepOpen    # do not close the window when the batch is over
)

$ErrorActionPreference = 'Stop'
# The window has no -NoExit (it closes when the session ends), so show a startup error before closing.
# With -Phone nobody is at the console: never wait for Enter, and exit non-zero so the agent records "failed".
trap { Write-Host $_ -ForegroundColor Red; if (-not ($Phone -or $Scheduled)) { Read-Host 'Press Enter to close' }; exit 1 }
$Repo = Split-Path -Parent $PSScriptRoot
Set-Location $Repo
$env:PYTHONUTF8 = '1'
# Sessions can run in parallel: each gets its own work/apply/current-<id>.json and claim-<id>.json (guard_helpers.session_file),
# so one session's prepare never repoints another session's guard. The hook and every tool call inherit this.
$env:JOBBOT_APPLY_SESSION = 's{0}-{1}' -f (Get-Date -Format 'yyyyMMddHHmmss'), $PID

# prepare compiles resumes with tectonic, which the user guide installs in ~/.jobbot/bin (same as run_rating.ps1)
$tectonicDir = Join-Path $HOME '.jobbot\bin'
if (Test-Path $tectonicDir) { $env:PATH = "$tectonicDir;$env:PATH" }

if ($Phone -and $CommandId -lt 1) { throw "-Phone needs -CommandId" }
if ($Phone -and ($Unattended -or $Scheduled)) { throw "-Phone is always supervised; do not combine it with -Unattended or -Scheduled" }
if ($Scheduled) { $Unattended = $true; $env:JOBBOT_APPLY_AUTO = 'proven' }   # prepare: proven ATSs submit alone
else { Remove-Item Env:JOBBOT_APPLY_AUTO -ErrorAction SilentlyContinue }
if ($Ats -and $Ats -notmatch '^[a-z0-9_,]+$') { throw "bad -Ats: $Ats (lowercase ATS names separated by commas)" }

if (-not $ClaudePath) { $ClaudePath = (Get-Command claude -ErrorAction Stop).Source }

# Supervisor (apply-batch skill) tools; keep in sync with .claude/skills/apply-batch allowed-tools.
$Supervisor = @(
    'Read', 'Agent', 'SendMessage', 'Skill',
    'Bash(python -m scripts.sheet *)', 'Bash(python -m scripts.apply_tools *)', 'Bash(python -m scripts.notify ack-poll*)',
    'PowerShell(python -m scripts.sheet *)', 'PowerShell(python -m scripts.apply_tools *)',
    'PowerShell(python -m scripts.notify ack-poll*)',
    'Bash(python -m scripts.learn_tools add-answer*)', 'PowerShell(python -m scripts.learn_tools add-answer*)',
    'mcp__claude_ai_Gmail__search_threads', 'mcp__claude_ai_Gmail__get_thread', 'mcp__claude_ai_Gmail__get_message',
    # retailor skill (an outdated resume is re-tailored before applying); keep in sync with .claude/skills/retailor
    'Edit(/work/judgments.json)', 'Edit(/work/plans/**)', 'Edit(/work/covers/**)', 'Edit(/work/apply/*/derived.json)',
    'Bash(python -m scripts.runlock status*)', 'Bash(python -m scripts.rating_tools *)',
    'Bash(python -m scripts.render_resume *)', 'Bash(python -m scripts.coverage keywords *)',
    'PowerShell(python -m scripts.runlock status*)', 'PowerShell(python -m scripts.rating_tools *)',
    'PowerShell(python -m scripts.render_resume *)', 'PowerShell(python -m scripts.coverage keywords *)'
)
# Applier tools that fill but never submit (keep in sync with .claude/agents/applier.md tools). The allow list is
# session-wide, so the supervisor may also write result.json/page.txt unprompted; the submit gate still needs your go.
$Fill = @(
    'Edit(/work/apply/*/result.json)', 'Edit(/work/apply/*/page.txt)',
    'mcp__claude-in-chrome__tabs_context_mcp', 'mcp__claude-in-chrome__tabs_create_mcp',
    'mcp__claude-in-chrome__tabs_close_mcp', 'mcp__claude-in-chrome__navigate', 'mcp__claude-in-chrome__read_page',
    'mcp__claude-in-chrome__find', 'mcp__claude-in-chrome__form_input', 'mcp__claude-in-chrome__file_upload',
    'mcp__claude-in-chrome__get_page_text'
)
# Clicks are pre-approved in both modes (no permission prompts). The submit gate is your `go` in the chat, enforced
# by applier_guard.py: after the applier reports awaiting_go, every click or keypress is blocked until the supervisor
# records your go with `apply_tools approve`.
$Allowed = $Supervisor + $Fill + @('mcp__claude-in-chrome__computer')
# Approvals are always in the chat (typed here or from the Claude app over Remote Control), also with -Phone.
if ($Unattended) {
    Remove-Item Env:JOBBOT_APPLY_SUPERVISED -ErrorAction SilentlyContinue
} else {
    $env:JOBBOT_APPLY_SUPERVISED = '1'   # prepare turns auto_submit off: every job waits for your go
}

$prompt = "/apply-batch $N"
if ($Ats) { $prompt += " --ats $Ats" }
if ($Job) {
    $keys = @($Job -split ',' | ForEach-Object { $_.Trim() } | Where-Object { $_ })
    foreach ($k in $keys) { if ($k -notmatch '^[A-Za-z0-9][A-Za-z0-9:._\-/%?=~+]{0,299}$') { throw "bad job key: $k" } }
    $N = [Math]::Max($N, $keys.Count)
    $prompt = "/apply-batch $N --job " + ($keys -join ',')
    if ($Ats) { $prompt += " --ats $Ats" }
}
if ($Dry) { $prompt += " dry" }

if ($Unattended) {
    Write-Host "UNATTENDED apply session: $(if ($Scheduled) { 'proven ATSs' } else { 'graduated auto-submit ATSs' }) submit without your go." -ForegroundColor Yellow
    Write-Host "Guards left: applier rules, guard hook (URL allow-list, action cap), presubmit checks." -ForegroundColor Yellow
} else {
    $where = $(if ($Phone) { "your go in the Claude app (command $CommandId)" } else { "your go in the chat" })
    Write-Host "Supervised apply session: every submit waits for $where." -ForegroundColor Cyan
}
Write-Host "Starting: claude --chrome `"$prompt`""

$log = Join-Path $Repo 'logs\dashboard_actions.jsonl'
New-Item -ItemType Directory -Force -Path (Split-Path $log) | Out-Null
$entry = @{ ts = (Get-Date).ToUniversalTime().ToString('s') + 'Z'; action = 'apply_session'; n = $N; ats = $Ats
            job = $Job; dry = [bool]$Dry; unattended = [bool]$Unattended; scheduled = [bool]$Scheduled; phone = [bool]$Phone
            command_id = $CommandId } | ConvertTo-Json -Compress
[IO.File]::AppendAllText($log, $entry + "`n", (New-Object Text.UTF8Encoding($false)))  # no BOM: readers parse JSON lines

# The prompt goes first: --allowedTools takes a list and would swallow a prompt placed after it.
# Remote Control is on from the start, so the session shows up in the Claude app on your phone (answer `go` there).
$rcName = $(if ($Phone) { "JobBot apply #$CommandId" } elseif ($Scheduled) { "JobBot morning apply " + (Get-Date -Format 'MMM d') }
            else { "JobBot apply " + (Get-Date -Format 'MMM d HH:mm') })
# The supervisor model is pinned: otherwise it follows whatever default model was last picked with /model.
# When the batch is over (the skill runs `apply_tools session-done`), a hidden watcher stops claude about 30 seconds
# later and this window closes. -KeepOpen, or /exit yourself, to keep control of it.
if (-not $KeepOpen) {
    Start-Process powershell -WindowStyle Hidden -ArgumentList @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File',
        ('"{0}"' -f (Join-Path $PSScriptRoot 'apply_session_watch.ps1')), '-ParentPid', $PID, '-Session',
        $env:JOBBOT_APPLY_SESSION) | Out-Null
}
& $ClaudePath $prompt --model sonnet --chrome --remote-control $rcName --permission-mode default --allowedTools ($Allowed -join ',')
$code = $LASTEXITCODE
$done = Join-Path $Repo "work\apply\session-$($env:JOBBOT_APPLY_SESSION).done"
$doneMarker = Test-Path $done
if ($doneMarker) { Remove-Item $done -Force }   # closed by the watcher after the batch: nothing to show
elseif ($code -and -not ($Phone -or $Scheduled)) { Write-Host "claude exited with code $code." -ForegroundColor Yellow; Read-Host 'Press Enter to close' }
if ($Scheduled) { if ($doneMarker) { exit 0 }; exit [int]$code }
# -Phone: the agent reads this exit code (done / failed). A session closed by the watcher after its done marker is a success.
if ($Phone) {
    if ($doneMarker) { exit 0 }
    if ($code) { Write-Host "claude exited with code $code." -ForegroundColor Yellow; exit [int]$code }
    exit 0
}
