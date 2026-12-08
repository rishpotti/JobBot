<#
.SYNOPSIS
  Registers (or removes) the "JobBot Rating" scheduled task: daily, wakes the laptop, runs only while Rish is
  logged on (claude uses his login), starts in the repo.
.PARAMETER Uninstall
  Removes the task instead.
.PARAMETER At
  Daily start time, default 06:30 (local time).
.PARAMETER CandidateDir
  Passed to run_rating.ps1 as -CandidateDir.
#>
[CmdletBinding(SupportsShouldProcess)]
param(
    [switch]$Uninstall,
    [string]$At = '06:30',
    [string]$CandidateDir = ''
)

$ErrorActionPreference = 'Stop'
$TaskName = 'JobBot Rating'
$Repo = Split-Path -Parent $PSScriptRoot

if ($Uninstall) {
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        if ($PSCmdlet.ShouldProcess($TaskName, 'Unregister-ScheduledTask')) {
            Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
            Write-Host "Removed scheduled task '$TaskName'."
        }
    } else {
        Write-Host "Scheduled task '$TaskName' is not registered; nothing to do."
    }
    return
}

$claude = (Get-Command claude -ErrorAction SilentlyContinue).Source
if (-not $claude) { throw "claude CLI not found on PATH. Install Claude Code and sign in first." }
$script = Join-Path $Repo 'scripts\run_rating.ps1'
$taskArgs = "-NoProfile -ExecutionPolicy Bypass -File `"$script`" -ClaudePath `"$claude`""
if ($CandidateDir) { $taskArgs += " -CandidateDir `"$CandidateDir`"" }

$user = "$env:USERDOMAIN\$env:USERNAME"
$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $taskArgs -WorkingDirectory $Repo
$trigger = New-ScheduledTaskTrigger -Daily -At $At
$settings = New-ScheduledTaskSettingsSet -WakeToRun -StartWhenAvailable -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 4)
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited

if ($PSCmdlet.ShouldProcess($TaskName, "Register-ScheduledTask daily at $At")) {
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
        -Principal $principal -Description 'JobBot: rate new jobs and tailor resumes (claude -p /rate-jobs)' -Force | Out-Null
    Write-Host "Registered '$TaskName': daily at $At, wake to run, run as soon as possible if missed,"
    Write-Host "interactive logon only ($user), start in $Repo."
    Write-Host "Command: powershell.exe $taskArgs"
    Write-Host "Remove with: powershell -File scripts\install_tasks.ps1 -Uninstall"
}
