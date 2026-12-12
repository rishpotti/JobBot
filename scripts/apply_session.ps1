<#
.SYNOPSIS
  Start an /apply-batch session in Claude Code with Chrome, in one of two permission modes.

.DESCRIPTION
  Supervised (default): the form-filling tools (navigate, read, find, form_input, file upload, tabs) are pre-approved,
  but every `computer` click asks you in this terminal (or in the Remote Control app). The final Submit is such a
  click, so nothing is sent without you pressing Allow, on top of your `go` in the chat.

  -Unattended: clicks are pre-approved too, so the applier can press Submit after your `go` in the chat (or by itself
  for ATSs listed in targets.yaml auto_submit_ats). Use it when you will answer from your phone via Remote Control.
  The remaining guards are the applier rules, the guard hook (scripts/applier_guard.py: URL allow-list, LinkedIn and
  mail blocked, action cap) and the presubmit checks. Only start it yourself; it is never started by a scheduled task
  or by the dashboard.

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
$Allowed = $Supervisor + $Fill
if ($Unattended) { $Allowed += 'mcp__claude-in-chrome__computer' }

$prompt = "/apply-batch $N"
if ($Ats) { $prompt += " --ats $Ats" }
if ($Job) { $prompt += " --job $Job" }
if ($Dry) { $prompt += " dry" }

if ($Unattended) {
    Write-Host "UNATTENDED apply session: clicks (including Submit after your 'go') are pre-approved." -ForegroundColor Yellow
    Write-Host "Guards left: applier rules, guard hook (URL allow-list, action cap), presubmit checks." -ForegroundColor Yellow
} else {
    Write-Host "Supervised apply session: every click, including Submit, asks you first." -ForegroundColor Cyan
}
Write-Host "Starting: claude --chrome `"$prompt`""

$log = Join-Path $Repo 'logs\dashboard_actions.jsonl'
New-Item -ItemType Directory -Force -Path (Split-Path $log) | Out-Null
$entry = @{ ts = (Get-Date).ToUniversalTime().ToString('s') + 'Z'; action = 'apply_session'; n = $N; ats = $Ats
            job = $Job; dry = [bool]$Dry; unattended = [bool]$Unattended } | ConvertTo-Json -Compress
[IO.File]::AppendAllText($log, $entry + "`n", (New-Object Text.UTF8Encoding($false)))  # no BOM: readers parse JSON lines

# The prompt goes first: --allowedTools takes a list and would swallow a prompt placed after it.
& $ClaudePath $prompt --chrome --permission-mode default --allowedTools ($Allowed -join ',')
