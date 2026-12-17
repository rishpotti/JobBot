<#
.SYNOPSIS
  Registers (or removes) the JobBot scheduled tasks: "JobBot Rating" (daily 06:30) and "JobBot Contacts" (daily 07:15) and "JobBot Fresh Rating" (3 runs a day: 09:00, 13:00, 18:00).
  Both wake the laptop, run only while the user is logged on (claude uses that login), and start in the repo.
.PARAMETER Uninstall
  Removes both tasks instead.
.PARAMETER At
  Daily start time of the rating task, default 06:30 (local time).
.PARAMETER ContactsAt
  Daily start time of the contacts task, default 07:15 (local time).
.PARAMETER FreshAt
  Times of the fresh-rating runs, default 09:00, 13:00 and 18:00 (local time). Each run skips itself when fewer than
  3 new rows are waiting and no hot row needs a resume (run_rating.ps1 -MinFreshRows).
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
    [string[]]$FreshAt = @('09:00', '13:00', '18:00'),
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
    @{ Name = 'JobBot Fresh Rating'; Script = 'run_rating.ps1'; Times = $FreshAt; ExtraArgs = '-Fresh'
       Description = 'JobBot: rate brand-new postings 3 times a day (claude -p "/rate-jobs fresh")' },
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
    $trigger = if ($t.Times) { @($t.Times | ForEach-Object { New-ScheduledTaskTrigger -Daily -At $_ }) }
               elseif ($t.Weekly) { New-ScheduledTaskTrigger -Weekly -DaysOfWeek $t.Weekly -At $t.Time }
               else { New-ScheduledTaskTrigger -Daily -At $t.Time }
    $settings = New-ScheduledTaskSettingsSet -WakeToRun -StartWhenAvailable -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours $(if ($t.Times) { 1 } else { 4 }))
    $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited

    if ($PSCmdlet.ShouldProcess($TaskName, "Register-ScheduledTask daily at $(if ($t.Times) { $t.Times -join ', ' } else { $t.Time })")) {
        Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
            -Principal $principal -Description $t.Description -Force | Out-Null
        Write-Host "Registered '$TaskName': $(if ($t.Weekly) { 'weekly on ' + $t.Weekly } else { 'daily' }) at $(if ($t.Times) { $t.Times -join ', ' } else { $t.Time }), wake to run, run as soon as possible if missed,"
        Write-Host "interactive logon only ($user), start in $Repo."
        Write-Host "Command: powershell.exe $taskArgs"
    }
}
Write-Host "Remove with: powershell -File scripts\install_tasks.ps1 -Uninstall"
