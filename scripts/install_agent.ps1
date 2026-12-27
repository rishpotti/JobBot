<#
.SYNOPSIS
  Registers the "JobBot Agent" scheduled task: at logon of the current user it runs `python -m scripts.agent run`
  (hidden window, in the repo), so the web app can start tailoring, apply sessions and rating runs on this laptop.
  Restarts 3 times (1 minute apart) when it fails. Only one agent runs at a time (work\agent.lock).
.PARAMETER DryRun
  Print what would be registered; change nothing.
.PARAMETER PythonPath
  Full path to python.exe (default: the first python on PATH).
.NOTES
  Remove with scripts\uninstall_agent.ps1. Check with: python -m scripts.agent status
#>
[CmdletBinding()]
param(
    [switch]$DryRun,
    [string]$PythonPath = ''
)

$ErrorActionPreference = 'Stop'
$Repo = Split-Path -Parent $PSScriptRoot
$TaskName = 'JobBot Agent'
if (-not $PythonPath) { $PythonPath = (Get-Command python -ErrorAction SilentlyContinue).Source }
if (-not $PythonPath) { throw "python not found on PATH. Install Python 3.11 first, or pass -PythonPath." }
$user = "$env:USERDOMAIN\$env:USERNAME"
# like install_tasks.ps1: powershell with a hidden window, so no console stays open on the desktop
$taskArgs = "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -Command `"& '$PythonPath' -m scripts.agent run`""

if ($DryRun) {
    Write-Host "[dry-run] would register scheduled task '$TaskName':"
    Write-Host "  trigger : at logon of $user"
    Write-Host "  command : powershell.exe $taskArgs"
    Write-Host "  start in: $Repo"
    Write-Host "  window  : hidden (the agent opens each Claude session in its own console)"
    Write-Host "  restart : 3 times, 1 minute apart; no time limit; one instance at a time"
    return
}

$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $taskArgs -WorkingDirectory $Repo
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -MultipleInstances IgnoreNew -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -Hidden
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
    -Principal $principal -Description 'JobBot: runs the commands queued in the web app (python -m scripts.agent run)' `
    -Force | Out-Null
Write-Host "Registered '$TaskName': at logon of $user, hidden, restart 3 times on failure, start in $Repo."
Write-Host "Command: powershell.exe $taskArgs"
Write-Host "Start it now with: Start-ScheduledTask -TaskName '$TaskName'   (or sign out and in)"
Write-Host "Remove with: powershell -File scripts\uninstall_agent.ps1"
