# kestrel paper loop as a Windows service through NSSM: paper and sandbox endpoints only (docs/runbook.md).
# Install: powershell -NoProfile -ExecutionPolicy Bypass -File deploy\windows\install-nssm.ps1 -ProjectDir C:\kestrel
# Remove:  powershell -NoProfile -ExecutionPolicy Bypass -File deploy\windows\install-nssm.ps1 -Remove
#
# Run from an elevated PowerShell, with nssm.exe on PATH (https://nssm.cc) or passed as -Nssm.
# ProjectDir is the checkout: .venv from `uv sync --frozen --all-extras`, .env with the paper keys,
# `kestrel init` run once, and a full validation verdict for the config in reports\ (`kestrel run`
# refuses without one). The service restarts 10 s after any exit (systemd's Restart=always), and
# runs as LocalSystem unless -Credential names the account to run as (that account then needs
# read access to the venv's Python and write access to ProjectDir). Service output goes to
# logs\service-*.log; kestrel's own logs to logs\kestrel-YYYY-MM-DD.jsonl (30 days kept).
# Plan 04b. CI's deploy job parses this file and runs PSScriptAnalyzer on it.

#Requires -Version 5.1
#Requires -RunAsAdministrator

[CmdletBinding()]
param(
    # The kestrel checkout (holds .venv, .env, configs\, state\, logs\).
    [string]$ProjectDir = (Get-Location).Path,
    # Run config, relative to ProjectDir.
    [string]$Config = 'configs\paper_crypto.yaml',
    [string]$ServiceName = 'kestrel',
    # Path to nssm.exe when it is not on PATH.
    [string]$Nssm = 'nssm.exe',
    # Account to run the service as; LocalSystem when omitted.
    [System.Management.Automation.PSCredential]$Credential,
    # Stop and remove the service instead of installing it.
    [switch]$Remove
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Invoke-Nssm {
    <#
    .SYNOPSIS
    Runs nssm.exe with the given arguments; throws on a non-zero exit unless AllowFailure is set.
    #>
    param(
        [Parameter(Mandatory)][string]$Path,
        [Parameter(Mandatory)][string[]]$Arguments,
        [switch]$AllowFailure
    )
    # A native command's stderr must not become a terminating error under 'Stop'.
    $ErrorActionPreference = 'Continue'
    & $Path @Arguments
    if ($LASTEXITCODE -ne 0 -and -not $AllowFailure) {
        throw "nssm $($Arguments[0]) $($Arguments[1]) failed with exit code $LASTEXITCODE"
    }
}

$installed = [bool](Get-Service -Name $ServiceName -ErrorAction SilentlyContinue)

if ($Remove) {
    if (-not $installed) {
        Write-Output "service $ServiceName is not installed"
        exit 0
    }
    # The loop exits cleanly on the Ctrl+C that nssm sends first.
    Invoke-Nssm -Path $Nssm -Arguments @('stop', $ServiceName) -AllowFailure
    Invoke-Nssm -Path $Nssm -Arguments @('remove', $ServiceName, 'confirm')
    Write-Output "removed service $ServiceName"
    exit 0
}

if ($installed) {
    throw "service $ServiceName exists; run with -Remove first"
}
$project = (Resolve-Path -LiteralPath $ProjectDir).Path
$exe = Join-Path -Path $project -ChildPath '.venv\Scripts\kestrel.exe'
$needed = @($exe, (Join-Path -Path $project -ChildPath $Config), (Join-Path -Path $project -ChildPath '.env'))
foreach ($file in $needed) {
    if (-not (Test-Path -LiteralPath $file)) {
        throw "missing $file (see the header of this script)"
    }
}
$logs = Join-Path -Path $project -ChildPath 'logs'
New-Item -ItemType Directory -Force -Path $logs | Out-Null

$settings = @(
    @('install', $ServiceName, $exe, 'run', '--config', $Config),
    @('set', $ServiceName, 'AppDirectory', $project),
    @('set', $ServiceName, 'DisplayName', 'kestrel paper loop'),
    @('set', $ServiceName, 'Description', 'kestrel paper-trading loop (paper and sandbox endpoints only)'),
    @('set', $ServiceName, 'Start', 'SERVICE_DELAYED_AUTO_START'),
    @('set', $ServiceName, 'AppEnvironmentExtra', 'PYTHONUNBUFFERED=1', 'PYTHONIOENCODING=utf-8', 'NO_COLOR=1'),
    # Restart 10 s after any exit; stop with Ctrl+C and wait up to 90 s for a clean exit.
    @('set', $ServiceName, 'AppExit', 'Default', 'Restart'),
    @('set', $ServiceName, 'AppRestartDelay', '10000'),
    @('set', $ServiceName, 'AppStopMethodConsole', '90000'),
    @('set', $ServiceName, 'AppStdout', (Join-Path -Path $logs -ChildPath 'service-stdout.log')),
    @('set', $ServiceName, 'AppStderr', (Join-Path -Path $logs -ChildPath 'service-stderr.log')),
    @('set', $ServiceName, 'AppRotateFiles', '1'),
    @('set', $ServiceName, 'AppRotateOnline', '1'),
    @('set', $ServiceName, 'AppRotateBytes', '10485760')
)
foreach ($arguments in $settings) {
    Invoke-Nssm -Path $Nssm -Arguments $arguments
}
if ($Credential) {
    $secret = $Credential.GetNetworkCredential().Password
    Invoke-Nssm -Path $Nssm -Arguments @('set', $ServiceName, 'ObjectName', $Credential.UserName, $secret)
}
Invoke-Nssm -Path $Nssm -Arguments @('start', $ServiceName)
Write-Output "installed and started service $ServiceName for $project ($Config)"
