<#
.SYNOPSIS
    Register a daily Windows Scheduled Task to run memory-merge.py in shadow mode (03:30).
.DESCRIPTION
    Default mode is DRY-RUN: prints the exact Scheduled Task definition without registering it.
    Pass -Apply to actually register the task under the current interactive user account.
#>
[CmdletBinding()]
param(
    [string]$TaskName = 'AgentMemory-Shadow-Merge',
    [string]$Time = '03:30',
    [string]$PythonExe = 'python',
    [string]$ScriptPath = '',
    [string]$VaultRoot = '',
    [string]$PolicyPath = '',
    [string]$CommandExecutable = '',
    [string]$CommandArguments = '',
    [string]$WorkDir = '',
    [switch]$Apply
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$UserId = "${env:USERDOMAIN}\${env:USERNAME}"
$RepoRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)

if ([string]::IsNullOrWhiteSpace($CommandExecutable)) {
    if ([string]::IsNullOrWhiteSpace($ScriptPath)) {
        $ScriptPath = Join-Path $RepoRoot 'scripts\memory-merge.py'
    }
    if ([string]::IsNullOrWhiteSpace($VaultRoot)) {
        throw 'Specify -VaultRoot <path> (or provide -CommandExecutable and -CommandArguments).'
    }
    if ([string]::IsNullOrWhiteSpace($PolicyPath)) {
        $PolicyPath = Join-Path $RepoRoot 'scripts\merge-policy.example.json'
    }
    $CommandExecutable = $PythonExe
    $CommandArguments = "`"$ScriptPath`" --root `"$VaultRoot`" --policy `"$PolicyPath`" --mode shadow"
}

if ([string]::IsNullOrWhiteSpace($WorkDir)) {
    $WorkDir = if (-not [string]::IsNullOrWhiteSpace($VaultRoot)) { $VaultRoot } else { $RepoRoot }
}

Write-Host "=== local-agent-memory Shadow Merge Task [$(if ($Apply) { 'APPLY' } else { 'DRY-RUN (pass -Apply to register)' })] ==="
Write-Host "TaskName  : $TaskName"
Write-Host "User      : $UserId (Interactive, Limited)"
Write-Host "Schedule  : Daily at $Time"
Write-Host "Execute   : $CommandExecutable"
Write-Host "Arguments : $CommandArguments"
Write-Host "WorkDir   : $WorkDir"

if (-not $Apply) {
    Write-Host '[DRY-RUN] No scheduled task was registered.'
    exit 0
}

$action = New-ScheduledTaskAction -Execute $CommandExecutable -Argument $CommandArguments -WorkingDirectory $WorkDir
$trigger = New-ScheduledTaskTrigger -Daily -At $Time
$principal = New-ScheduledTaskPrincipal -UserId $UserId -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $action `
    -Trigger $trigger `
    -Principal $principal `
    -Settings $settings `
    -Description 'local-agent-memory daily shadow-mode pending auto-merge evaluator (read-only on domains/)' `
    -Force | Out-Null

$info = Get-ScheduledTask -TaskName $TaskName | Select-Object TaskName, State
Write-Host "Task Registered: $($info.TaskName) | State=$($info.State)"
