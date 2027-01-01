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
.PARAMETER ApplyAt
  Daily start time of "JobBot Morning Apply" (scripts/morning_apply.ps1: the top 2 ready jobs on proven ATSs,
  unattended), default 11:00 (local time). -NoMorningApply leaves that task out (and removes it if registered).
.PARAMETER Only
  Register (or with -Uninstall remove) only the tasks with these names, e.g. -Only 'JobBot Morning Apply'.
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
    [string]$ApplyAt = '11:00',
    [switch]$NoMorningApply,
    [string[]]$Only = @(),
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
       Description = 'JobBot: weekly review of applier efficiency and a ratings sample, proposals only (claude -p /weekly-audit)' },
    @{ Name = 'JobBot Morning Apply'; Script = 'morning_apply.ps1'; Time = $ApplyAt; Visible = $true
       Description = 'JobBot: apply to the top 2 ready jobs on proven ATSs, unattended (apply_session.ps1 -Scheduled)' }
)
if ($Only.Count) {
    $unknown = @($Only | Where-Object { $_ -notin $Tasks.Name })
    if ($unknown.Count) { throw "unknown task name(s): $($unknown -join ', ')" }
    $Tasks = @($Tasks | Where-Object { $_.Name -in $Only })
}
if ($NoMorningApply -and -not $Uninstall) {
    if (Get-ScheduledTask -TaskName 'JobBot Morning Apply' -ErrorAction SilentlyContinue) {
        if ($PSCmdlet.ShouldProcess('JobBot Morning Apply', 'Unregister-ScheduledTask')) {
            Unregister-ScheduledTask -TaskName 'JobBot Morning Apply' -Confirm:$false
            Write-Host "Removed scheduled task 'JobBot Morning Apply'."
        }
    }
    $Tasks = @($Tasks | Where-Object { $_.Name -ne 'JobBot Morning Apply' })
}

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
    $style = $(if ($t.Visible) { '' } else { '-WindowStyle Hidden ' })   # the apply session needs a real console
    $taskArgs = "-NoProfile $style-ExecutionPolicy Bypass -File `"$script`" -ClaudePath `"$claude`""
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
