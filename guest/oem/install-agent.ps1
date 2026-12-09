# Installs (or reinstalls) the Rust guest agent.
# Restart-safe: stop/copy/register/start happen in a detached helper
# (agent-restart.ps1) so an exec that invoked this returns first — otherwise the
# agent would kill its own exec mid-copy.
param([string]$src = 'C:\OEM\nap-vm-agent.exe')
$helper = 'C:\OEM\agent-restart.ps1'
$from = Join-Path $PSScriptRoot 'agent-restart.ps1'
if ($from -ine $helper) { Copy-Item -Force $from $helper }  # self-copy errors when already installed
Start-Process powershell -ArgumentList '-NoProfile', '-ExecutionPolicy', 'Bypass', `
    '-WindowStyle', 'Hidden', '-File', $helper, '-src', "`"$src`""
Write-Output "NapVmAgent restart queued (detached): $helper"
