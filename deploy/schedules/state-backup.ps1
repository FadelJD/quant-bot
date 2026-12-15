# kestrel state backup, daily, as a Windows scheduled task (example; plan 04b). Paper and sandbox only.
# Install: powershell -NoProfile -ExecutionPolicy Bypass -File deploy\schedules\state-backup.ps1 -ProjectDir C:\kestrel
# Remove:  Unregister-ScheduledTask -TaskName kestrel-state-backup -Confirm:$false
#
# Retention: kestrel prunes its own logs (logs\kestrel-YYYY-MM-DD.jsonl, the newest 30 days are
# kept by the log handler), so logs need no schedule. The state database is backed up with
# `kestrel state export` (a consistent single-file SQLite copy, safe while the loop runs) to
# state\backups\kestrel-YYYY-MM-DD.db, and backups older than -KeepDays days are deleted. Copy
# state\backups\ off the machine if you want the backups to survive a disk failure.
# Without -Run this script registers the task (for the current user, run whether logged on or
# not, no password stored; from an elevated PowerShell); the task calls it again with -Run.
# Plan 04b. CI's deploy job parses this file and runs PSScriptAnalyzer on it.

#Requires -Version 5.1

[CmdletBinding()]
param(
    # The kestrel checkout (holds .venv and state\).
    [string]$ProjectDir = (Get-Location).Path,
    [string]$TaskName = 'kestrel-state-backup',
    # Local time of day for the daily backup.
    [string]$At = '00:17',
    # Backups older than this many days are deleted.
    [int]$KeepDays = 30,
    # Take the backup now (what the scheduled task runs) instead of registering the task.
    [switch]$Run
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$project = (Resolve-Path -LiteralPath $ProjectDir).Path
$exe = Join-Path -Path $project -ChildPath '.venv\Scripts\kestrel.exe'
if (-not (Test-Path -LiteralPath $exe)) {
    throw "missing $exe (run uv sync in $project first)"
}

if ($Run) {
    $backups = Join-Path -Path $project -ChildPath 'state\backups'
    New-Item -ItemType Directory -Force -Path $backups | Out-Null
    $day = (Get-Date).ToUniversalTime().ToString('yyyy-MM-dd')
    $target = Join-Path -Path $backups -ChildPath "kestrel-$day.db"
    Push-Location -LiteralPath $project
    try {
        & $exe -q state export $target --overwrite
        if ($LASTEXITCODE -ne 0) {
            throw "kestrel state export failed with exit code $LASTEXITCODE"
        }
    }
    finally {
        Pop-Location
    }
    $cutoff = (Get-Date).AddDays(-$KeepDays)
    Get-ChildItem -LiteralPath $backups -Filter 'kestrel-*.db' |
        Where-Object { $_.LastWriteTime -lt $cutoff } |
        Remove-Item -Force
    Write-Output "backed up the state database to $target"
    exit 0
}

$script = $PSCommandPath
$argument = "-NoProfile -NonInteractive -ExecutionPolicy Bypass -File `"$script`" -ProjectDir `"$project`" -KeepDays $KeepDays -Run"
$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $argument -WorkingDirectory $project
$trigger = New-ScheduledTaskTrigger -Daily -At $At
$options = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 30)
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType S4U -RunLevel Limited
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $options -Principal $principal -Description 'kestrel state backup (kestrel state export), daily' -Force | Out-Null
Write-Output "registered scheduled task $TaskName (daily at $At, keeps $KeepDays days of backups)"
