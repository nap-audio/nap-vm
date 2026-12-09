# Restarts the nap-vm guest agent. Runs DETACHED from install-agent.ps1 so an
# exec that triggered the install (which is the agent's own child) can return
# before its agent process is stopped.
param([string]$src = 'C:\OEM\nap-vm-agent.exe')
$ErrorActionPreference = 'Continue'
$dst = 'C:\OEM\nap-vm-agent.exe'
Start-Transcript -Path C:\OEM\agent-restart.log -Append -Force | Out-Null

# Let the caller (possibly the running agent's own exec) return first.
Start-Sleep -Seconds 2

Stop-ScheduledTask -TaskName 'NapVmAgent' -ErrorAction SilentlyContinue
Stop-Process -Name 'nap-vm-agent' -Force -ErrorAction SilentlyContinue
for ($i = 0; $i -lt 20; $i++) {  # wait for the exe lock to clear
    if (-not (Get-Process -Name 'nap-vm-agent' -ErrorAction SilentlyContinue)) { break }
    Start-Sleep -Milliseconds 500
}

# Copy only when a real new payload is given; a bare restart keeps the installed exe.
if ($src -ne $dst -and (Test-Path -LiteralPath $src)) {
    Copy-Item -LiteralPath $src -Destination $dst -Force
    if ($src -like '*.new') { Remove-Item -LiteralPath $src -Force -ErrorAction SilentlyContinue }
}

# Delete-then-add keeps the rule idempotent. Only QEMU's user-mode gateway (10.0.2.2), where
# the host's forwarded connections come from, may reach the agent; the agent checks it too.
netsh advfirewall firewall delete rule name="nap-vm-agent" | Out-Null
netsh advfirewall firewall add rule name="nap-vm-agent" dir=in action=allow protocol=tcp localport=8766 remoteip=10.0.2.2 profile=any | Out-Null
if ($LASTEXITCODE -ne 0) { Stop-Transcript | Out-Null; throw "the agent's firewall rule failed: netsh exit $LASTEXITCODE" }

$me = "$env:USERDOMAIN\$env:USERNAME"
$act = New-ScheduledTaskAction -Execute $dst
$trg = New-ScheduledTaskTrigger -AtLogOn -User $me
$prin = New-ScheduledTaskPrincipal -UserId $me -LogonType Interactive -RunLevel Highest
$set = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero)
Register-ScheduledTask -TaskName 'NapVmAgent' -Action $act -Trigger $trg -Principal $prin -Settings $set -Force | Out-Null
Start-ScheduledTask -TaskName 'NapVmAgent'
Write-Output 'NapVmAgent installed and started'
Stop-Transcript | Out-Null
