<#
.SYNOPSIS
  Registers (or removes) the JobBot scheduled tasks: "JobBot Rating" (daily 06:30) and "JobBot Contacts" (daily 07:15) and "JobBot Fresh Rating" (every 2 hours, 08:00-22:00).
  Both wake the laptop, run only while Rish is logged on (claude uses his login), and start in the repo.
.PARAMETER Uninstall
  Removes both tasks instead.
.PARAMETER At
  Daily start time of the rating task, default 06:30 (local time).
.PARAMETER ContactsAt
  Daily start time of the contacts task, default 07:15 (local time).
.PARAMETER FreshAt
  Start of the fresh-rating window, default 08:00; it repeats every 2 hours for 14 hours (last run 22:00).
.PARAMETER AuditAt
  Sunday start time of the "JobBot Weekly Audit" task, default 10:00 (local time).
.PARAMETER CandidateDir
  Passed to run_rating.ps1, run_contacts.ps1 and run_audit.ps1 as -CandidateDir.
#>
[CmdletBinding(SupportsShouldProcess)]
param(
    [switch]$Uninstall,
    [string]$At = '06:30',
    [string]$ContactsAt = '07:15',
    [string]$FreshAt = '08:00',
    [string]$AuditAt = '10:00',
    [string]$CandidateDir = ''
)

$ErrorActionPreference = 'Stop'
$Repo = Split-Path -Parent $PSScriptRoot
$Tasks = @(
    @{ Name = 'JobBot Rating'; Script = 'run_rating.ps1'; Time = $At
       Description = 'JobBot: rate new jobs and tailor resumes (claude -p /rate-jobs)' },
    @{ Name = 'JobBot Contacts'; Script = 'run_contacts.ps1'; Time = $ContactsAt
       Description = 'JobBot: find alumni contacts and draft outreach (claude -p /find-contacts)' },
    @{ Name = 'JobBot Fresh Rating'; Script = 'run_rating.ps1'; Time = $FreshAt; ExtraArgs = '-Fresh'
       RepeatHours = 2; DurationHours = 14
       Description = 'JobBot: rate brand-new postings every 2 hours, 08:00-22:00 (claude -p "/rate-jobs fresh")' },
    @{ Name = 'JobBot Weekly Audit'; Script = 'run_audit.ps1'; Time = $AuditAt; Weekly = 'Sunday'
       Description = 'JobBot: weekly review of applier efficiency and a ratings sample, proposals only (claude -p /weekly-audit)' }
)

if ($Uninstall) {
    foreach ($t in $Tasks) {
        $TaskName = $t.Name
        if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
            if ($PSCmdlet.ShouldProcess($TaskName, 'Unregister-ScheduledTask')) {
                Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
                Write-Host "Removed scheduled task '$TaskName'."
            }
        } else {
            Write-Host "Scheduled task '$TaskName' is not registered; nothing to do."
        }
    }
    return
}

$claude = (Get-Command claude -ErrorAction SilentlyContinue).Source
if (-not $claude) { throw "claude CLI not found on PATH. Install Claude Code and sign in first." }
$user = "$env:USERDOMAIN\$env:USERNAME"

foreach ($t in $Tasks) {
    $TaskName = $t.Name
    $script = Join-Path $Repo ('scripts\' + $t.Script)
    $taskArgs = "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$script`" -ClaudePath `"$claude`""
    if ($t.ExtraArgs) { $taskArgs += " $($t.ExtraArgs)" }
    if ($CandidateDir) { $taskArgs += " -CandidateDir `"$CandidateDir`"" }

    $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $taskArgs -WorkingDirectory $Repo
    $trigger = if ($t.Weekly) { New-ScheduledTaskTrigger -Weekly -DaysOfWeek $t.Weekly -At $t.Time }
               else { New-ScheduledTaskTrigger -Daily -At $t.Time }
    if ($t.RepeatHours) {  # repeat every N hours for the day's window (the repetition comes from a Once trigger)
        $rep = New-ScheduledTaskTrigger -Once -At $t.Time -RepetitionInterval (New-TimeSpan -Hours $t.RepeatHours) `
            -RepetitionDuration (New-TimeSpan -Hours $t.DurationHours)
        $trigger.Repetition = $rep.Repetition
    }
    $settings = New-ScheduledTaskSettingsSet -WakeToRun -StartWhenAvailable -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours $(if ($t.RepeatHours) { 1 } else { 4 }))
    $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited

    if ($PSCmdlet.ShouldProcess($TaskName, "Register-ScheduledTask daily at $($t.Time)")) {
        Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
            -Principal $principal -Description $t.Description -Force | Out-Null
        Write-Host "Registered '$TaskName': $(if ($t.Weekly) { 'weekly on ' + $t.Weekly } else { 'daily' }) at $($t.Time), wake to run, run as soon as possible if missed,"
        Write-Host "interactive logon only ($user), start in $Repo."
        Write-Host "Command: powershell.exe $taskArgs"
    }
}
Write-Host "Remove with: powershell -File scripts\install_tasks.ps1 -Uninstall"
