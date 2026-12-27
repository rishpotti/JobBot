<#
.SYNOPSIS
  Removes the "JobBot Agent" scheduled task (see install_agent.ps1). A running agent keeps running until it is
  stopped or you sign out.
.PARAMETER DryRun
  Print what would be removed; change nothing.
#>
[CmdletBinding()]
param([switch]$DryRun)

$ErrorActionPreference = 'Stop'
$TaskName = 'JobBot Agent'
$task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if (-not $task) {
    Write-Host "Scheduled task '$TaskName' is not registered; nothing to do."
    return
}
if ($DryRun) {
    Write-Host "[dry-run] would remove scheduled task '$TaskName'."
    return
}
Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
Write-Host "Removed scheduled task '$TaskName'."
