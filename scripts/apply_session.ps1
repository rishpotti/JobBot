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
  action cap) and the presubmit checks. Only you start it; scheduled tasks and the dashboard never do.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\apply_session.ps1 -N 3
  powershell -ExecutionPolicy Bypass -File scripts\apply_session.ps1 -N 5 -Ats ashby -Unattended
  powershell -ExecutionPolicy Bypass -File scripts\apply_session.ps1 -Job lever:5688c106-... -Dry
#>
param(
    [ValidateRange(1, 25)][int]$N = 1,
    [string]$Ats = "",
    [string]$Job = "",
    [switch]$Dry,
    [switch]$Unattended,
    [string]$ClaudePath = ""
)

$ErrorActionPreference = 'Stop'
$Repo = Split-Path -Parent $PSScriptRoot
Set-Location $Repo
$env:PYTHONUTF8 = '1'

if (-not $ClaudePath) { $ClaudePath = (Get-Command claude -ErrorAction Stop).Source }

# Supervisor (apply-batch skill) tools; keep in sync with .claude/skills/apply-batch allowed-tools.
$Supervisor = @(
    'Read', 'Agent', 'SendMessage', 'Skill',
    'Bash(python -m scripts.sheet *)', 'Bash(python -m scripts.apply_tools *)', 'Bash(python -m scripts.notify ack-poll*)',
    'PowerShell(python -m scripts.sheet *)', 'PowerShell(python -m scripts.apply_tools *)',
    'PowerShell(python -m scripts.notify ack-poll*)',
    'mcp__claude_ai_Gmail__search_threads', 'mcp__claude_ai_Gmail__get_thread', 'mcp__claude_ai_Gmail__get_message'
)
# Applier tools that fill but never submit (keep in sync with .claude/agents/applier.md tools).
$Fill = @(
    'Write(/work/apply/**)',
    'mcp__claude-in-chrome__tabs_context_mcp', 'mcp__claude-in-chrome__tabs_create_mcp',
    'mcp__claude-in-chrome__tabs_close_mcp', 'mcp__claude-in-chrome__navigate', 'mcp__claude-in-chrome__read_page',
    'mcp__claude-in-chrome__find', 'mcp__claude-in-chrome__form_input', 'mcp__claude-in-chrome__file_upload',
    'mcp__claude-in-chrome__get_page_text'
)
# Clicks are pre-approved in both modes (no permission prompts). The submit gate is your `go` in the chat, enforced
# by applier_guard.py: after the applier reports awaiting_go, every click or keypress is blocked until the supervisor
# records your go with `apply_tools approve`.
$Allowed = $Supervisor + $Fill + @('mcp__claude-in-chrome__computer')
if ($Unattended) {
    Remove-Item Env:JOBBOT_APPLY_SUPERVISED -ErrorAction SilentlyContinue
} else {
    $env:JOBBOT_APPLY_SUPERVISED = '1'   # prepare turns auto_submit off: every job waits for your go
}

$prompt = "/apply-batch $N"
if ($Ats) { $prompt += " --ats $Ats" }
if ($Job) { $prompt += " --job $Job" }
if ($Dry) { $prompt += " dry" }

if ($Unattended) {
    Write-Host "UNATTENDED apply session: graduated auto-submit ATSs submit without your go." -ForegroundColor Yellow
    Write-Host "Guards left: applier rules, guard hook (URL allow-list, action cap), presubmit checks." -ForegroundColor Yellow
} else {
    Write-Host "Supervised apply session: every submit waits for your go in the chat." -ForegroundColor Cyan
}
Write-Host "Starting: claude --chrome `"$prompt`""

$log = Join-Path $Repo 'logs\dashboard_actions.jsonl'
New-Item -ItemType Directory -Force -Path (Split-Path $log) | Out-Null
$entry = @{ ts = (Get-Date).ToUniversalTime().ToString('s') + 'Z'; action = 'apply_session'; n = $N; ats = $Ats
            job = $Job; dry = [bool]$Dry; unattended = [bool]$Unattended } | ConvertTo-Json -Compress
[IO.File]::AppendAllText($log, $entry + "`n", (New-Object Text.UTF8Encoding($false)))  # no BOM: readers parse JSON lines

# The prompt goes first: --allowedTools takes a list and would swallow a prompt placed after it.
# Remote Control is on from the start, so the session shows up in the Claude app on your phone (answer `go` there).
$rcName = "JobBot apply " + (Get-Date -Format 'MMM d HH:mm')
& $ClaudePath $prompt --chrome --remote-control $rcName --permission-mode default --allowedTools ($Allowed -join ',')
