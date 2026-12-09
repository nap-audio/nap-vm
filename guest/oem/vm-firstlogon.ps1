# First logon of the unattended nap-vm VM install (see nap_vm.vm.install).
# Runs elevated from the NAP_VM media ISO: $PSScriptRoot = <drive>:\nap-vm.
# Idempotent: every step is a registry write, a bcdedit/powercfg set or a forced copy.
$ErrorActionPreference = 'Continue'
Start-Transcript -Path C:\nap-vm-firstlogon.log -Force | Out-Null

function Set-Reg($Path, $Name, $Value, $Type = 'DWord') {
    # Never New-Item -Force an existing key: that deletes it with all subkeys.
    if (-not (Test-Path -LiteralPath $Path)) { New-Item -Force -Path $Path | Out-Null }
    New-ItemProperty -Force -Path $Path -Name $Name -Value $Value -PropertyType $Type | Out-Null
}
$script:failed = @()
function Fail($Msg) { Write-Output "STEP FAILED: $Msg"; $script:failed += $Msg }
function Step($Name, [scriptblock]$Body) {
    try { & $Body } catch { Fail "$Name : $_" }
}
# ErrorActionPreference=Continue hides native failures: check the exit code explicitly.
function Chk($What, $Ok = @(0)) { if ($LASTEXITCODE -notin $Ok) { Fail "$What exit $LASTEXITCODE" } }
function Pnp($Inf) { pnputil /add-driver $Inf /subdirs /install | Out-Null; Chk "pnputil $Inf" 0, 3010 }
function Bcd { bcdedit @args | Out-Null; Chk "bcdedit $args" }
function Pcfg { powercfg @args; Chk "powercfg $args" }
function Get-File($Url, $Out) {
    # NetKVM may not have a lease yet right after the driver install: retry.
    for ($i = 1; $i -le 3; $i++) {
        try { Invoke-WebRequest -Uri $Url -OutFile $Out -UseBasicParsing; return } catch {
            if ($i -eq 3) { throw }
            Start-Sleep -Seconds (5 * $i)
        }
    }
}

Remove-Item -Force C:\OEM\firstlogon.failed, C:\OEM\firstlogon.done -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Force C:\OEM | Out-Null
# C:\OEM holds the agent and its token: only SYSTEM and Administrators may read or change it
# (the agent runs elevated). Checked: a failure here stops the token copy.
icacls C:\OEM /inheritance:r /grant:r '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' | Out-Null
if ($LASTEXITCODE -ne 0) { Fail "oem-acl : icacls exit $LASTEXITCODE"; throw 'C:\OEM could not be protected; token not copied' }
Copy-Item -Force "$PSScriptRoot\agent_token.txt" C:\OEM\agent_token.txt
Copy-Item -Force "$PSScriptRoot\install-agent.ps1" C:\OEM\install-agent.ps1
Copy-Item -Force "$PSScriptRoot\agent-restart.ps1" C:\OEM\agent-restart.ps1

Step 'driver-signers' {
    # The virtio-win drivers are Microsoft-signed (WHQL). The pinned prewhql ivshmem driver is
    # signed by Red Hat, Inc. through a public code-signing CA, so Windows trusts it but asks
    # before installing it. Only that one signer (pinned thumbprint), only when its signature on
    # the ivshmem catalog is valid, goes into TrustedPublisher. Nothing goes into Root.
    $pinned = '66ED6843B0F6DC9B636C6814E53A26983EF32B4E'
    $cat = Get-ChildItem "$PSScriptRoot\drivers\ivshmem" -Filter *.cat -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $cat) { Write-Output 'no ivshmem catalog on the media: no signer trusted'; return }
    $sig = Get-AuthenticodeSignature -LiteralPath $cat.FullName
    if ($sig.Status -ne 'Valid' -or $sig.SignerCertificate.Thumbprint -ne $pinned) {
        throw "ivshmem catalog: signature $($sig.Status), signer $($sig.SignerCertificate.Thumbprint); expected $pinned"
    }
    $cer = Join-Path $env:TEMP "nap-vm-$pinned.cer"
    Export-Certificate -Cert $sig.SignerCertificate -FilePath $cer -Force | Out-Null
    Import-Certificate -FilePath $cer -CertStoreLocation 'Cert:\LocalMachine\TrustedPublisher' | Out-Null
    Write-Output "trusted publisher: $($sig.SignerCertificate.Subject) ($pinned)"
}

Step 'drivers' {
    # viostor/vioscsi/NetKVM/Balloon/viofs/ivshmem; the ivshmem signer is trusted above.
    Pnp "$PSScriptRoot\drivers\*.inf"
}

Step 'vdd' {
    # Signed MttVDD virtual display (MIT): the agent makes it primary at the host
    # mode, so it must be installed before the agent starts (step 'verify').
    powershell -NoProfile -ExecutionPolicy Bypass -File "$PSScriptRoot\vdd-install.ps1" `
        -Source "$PSScriptRoot\vdd"
    Chk 'vdd-install'
}

$P = 'HKLM:\SOFTWARE\Policies\Microsoft'

Step 'vbs' {
    # Virtualization-based security stays as Windows set it. Only with [guest] disable_vbs = true
    # (a performance concession you choose) is it turned off.
    if (Test-Path "$PSScriptRoot\disable-vbs.flag") {
        $dg = 'HKLM:\SYSTEM\CurrentControlSet\Control\DeviceGuard'
        Set-Reg $dg EnableVirtualizationBasedSecurity 0
        Set-Reg "$dg\Scenarios\HypervisorEnforcedCodeIntegrity" Enabled 0
        Write-Output 'VBS/HVCI turned off ([guest] disable_vbs = true)'
    } else { Write-Output 'VBS/HVCI: Windows defaults kept' }
}

Step 'policies' {
    Set-Reg "$P\Windows\DataCollection" AllowTelemetry 0
    Set-Reg "$P\Windows\DataCollection" DoNotShowFeedbackNotifications 1
    Set-Reg "$P\Windows\CloudContent" DisableWindowsConsumerFeatures 1
    Set-Reg "$P\Windows\CloudContent" DisableCloudOptimizedContent 1
    Set-Reg "$P\Windows\DeliveryOptimization" DODownloadMode 99
    Set-Reg "$P\Windows\Personalization" NoLockScreen 1
    Set-Reg "$P\Windows\Windows Error Reporting" Disabled 1
    Set-Reg "$P\Windows\OneDrive" DisableFileSyncNGSC 1
    Set-Reg "$P\Dsh" AllowNewsAndInterests 0
    # Windows Update keeps its defaults. This asks it not to restart while the (auto-logged-on)
    # user is signed in; Windows may still restart for some updates. See README "Updates".
    Set-Reg "$P\Windows\WindowsUpdate\AU" NoAutoRebootWithLoggedOnUsers 1
    # Edge: no startup boost / background mode, weekly update check.
    Set-Reg "$P\Edge" StartupBoostEnabled 0
    Set-Reg "$P\Edge" BackgroundModeEnabled 0
    Set-Reg "$P\EdgeUpdate" AutoUpdateCheckPeriodMinutes 10080
}

Step 'url-handler' {
    # Links clicked in Windows apps open in the host browser through the agent
    # (`--open-url` sends http(s)/mailto to the host; Edge opens the rest and every link
    # while the host is not linked). UCPD lets only the Settings UI change the http/https
    # default, so this registers nap-vm as a browser and the user picks it there once
    # (Settings > Default apps > nap-vm). Overriding MSEdgeHTM instead made 24H2 treat the
    # association as tampered and drop it.
    $cls = 'HKLM:\SOFTWARE\Classes\NapVmURL'
    Set-Reg $cls '(default)' 'nap-vm URL' String
    Set-Reg $cls 'URL Protocol' '' String
    Set-Reg "$cls\shell\open\command" '(default)' '"C:\OEM\nap-vm-agent.exe" --open-url "%1"' String
    $cap = 'HKLM:\SOFTWARE\nap-vm\Capabilities'
    Set-Reg $cap ApplicationName 'nap-vm' String
    Set-Reg $cap ApplicationDescription 'Opens links in the Linux browser' String
    foreach ($s in 'http', 'https', 'mailto') { Set-Reg "$cap\URLAssociations" $s NapVmURL String }
    Set-Reg 'HKLM:\SOFTWARE\RegisteredApplications' nap-vm 'SOFTWARE\nap-vm\Capabilities' String
    # Edge never asks to become the default again.
    Set-Reg "$P\Edge" DefaultBrowserSettingEnabled 0
}

Step 'maintenance' {
    Set-Reg 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Schedule\Maintenance' MaintenanceDisabled 1
    foreach ($s in 'SysMain', 'WSearch', 'DiagTrack', 'dmwappushservice', 'WerSvc') {
        Set-Service $s -StartupType Disabled -ErrorAction SilentlyContinue
        Stop-Service $s -Force -ErrorAction SilentlyContinue
    }
    foreach ($t in '\Microsoft\Windows\Application Experience\',
        '\Microsoft\Windows\Customer Experience Improvement Program\',
        '\Microsoft\Windows\Defrag\', '\Microsoft\Windows\DiskDiagnostic\',
        '\Microsoft\Windows\Maintenance\',
        '\Microsoft\Windows\Power Efficiency Diagnostics\', '\Microsoft\Windows\SystemRestore\',
        '\Microsoft\Windows\Windows Error Reporting\') {
        Get-ScheduledTask -TaskPath $t -ErrorAction SilentlyContinue |
            ForEach-Object { try { Disable-ScheduledTask -InputObject $_ | Out-Null } catch {} }
    }
}

Step 'audio-priority' {
    # MMCSS: audio threads (plugin hosts, the AudioGridder server) get scheduling priority.
    $mm = 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Multimedia\SystemProfile'
    Set-Reg $mm SystemResponsiveness 10
    foreach ($task in 'Audio','Pro Audio') {
        $p = "$mm\Tasks\$task"
        if (-not (Test-Path -LiteralPath $p)) { New-Item -Force -Path $p | Out-Null }
        Set-Reg $p Priority 1
        Set-Reg $p 'Scheduling Category' 'High' String
    }
}

Step 'defender' {
    # Microsoft Defender keeps all its defaults. Only with [guest] defender_agent_exclusion = true
    # (if Defender quarantines the agent) are C:\OEM and the agent process excluded.
    if (Test-Path "$PSScriptRoot\defender-agent-exclusion.flag") {
        Add-MpPreference -ExclusionPath 'C:\OEM' -ExclusionProcess 'nap-vm-agent.exe'
        Write-Output 'Defender: C:\OEM and nap-vm-agent.exe excluded ([guest] defender_agent_exclusion = true)'
    }
    Get-MpComputerStatus | Select-Object IsTamperProtected, RealTimeProtectionEnabled | Format-List
}

Step 'power' {
    # High performance, no CPU throttling, no PCIe ASPM / USB selective suspend: the host owns power.
    Pcfg /setactive 8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c
    Pcfg /setacvalueindex SCHEME_CURRENT SUB_PROCESSOR PROCTHROTTLEMIN 100
    Pcfg /setacvalueindex SCHEME_CURRENT 2a737441-1930-4402-8d77-b2bebba308a3 48e6b7a6-50f5-4782-a5d4-53bb8f07e226 0
    Pcfg /setacvalueindex SCHEME_CURRENT 501a4d13-42af-4429-9fd1-a8218c268e20 ee12f906-d277-404b-b6da-e5fa1a576df5 0
    Set-Reg 'HKLM:\SYSTEM\CurrentControlSet\Control\Power\PowerThrottling' PowerThrottlingOff 1
    Pcfg /h off
    Set-Reg 'HKLM:\SYSTEM\CurrentControlSet\Control\Session Manager\Power' HiberbootEnabled 0
    foreach ($o in 'standby-timeout-ac', 'monitor-timeout-ac', 'disk-timeout-ac', 'hibernate-timeout-ac') {
        Pcfg /change $o 0
    }
    Pcfg /setacvalueindex SCHEME_CURRENT SUB_NONE CONSOLELOCK 0
    Pcfg /setactive SCHEME_CURRENT
    Set-Reg 'HKCU:\Control Panel\Desktop' ScreenSaveActive '0' String
    Set-Reg 'HKCU:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System' DisableLockWorkstation 1
    Set-Reg 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System' DisableCAD 1
}

Step 'bcd' {
    Bcd /timeout 0
    Bcd /set '{bootmgr}' displaybootmenu no
    Bcd /set '{default}' bootstatuspolicy IgnoreAllFailures
    Bcd /set '{default}' recoveryenabled No
    Bcd /set '{globalsettings}' bootuxdisabled on
    Bcd /set '{globalsettings}' advancedoptions false
    Bcd /set '{globalsettings}' optionsedit false
    Bcd /set '{bootmgr}' noerrordisplay on
}

Step 'custom-logon' {
    # Hides the logon UI where the edition has Embedded Logon (Enterprise/IoT/Education);
    # other editions skip it. Feature install takes effect after the next reboot.
    if (Get-WindowsOptionalFeature -Online -FeatureName Client-EmbeddedLogon -ErrorAction SilentlyContinue) {
        Enable-WindowsOptionalFeature -Online -FeatureName Client-DeviceLockdown, Client-EmbeddedLogon -NoRestart | Out-Null
    } else { Write-Output 'Embedded Logon not in this edition: skipped' }
    $k = 'HKLM:\SOFTWARE\Microsoft\Windows Embedded\EmbeddedLogon'
    Set-Reg $k BrandingNeutral 33
    Set-Reg $k HideAutoLogonUI 1
    Set-Reg $k HideFirstLogonAnimation 1
    Set-Reg 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Authentication\LogonUI' AnimationDisabled 1
    # Fallback when the feature is missing: never wait for apps on shutdown.
    Set-Reg 'HKCU:\Control Panel\Desktop' AutoEndTasks '1' String
    Set-Reg 'HKCU:\Control Panel\Desktop' WaitToKillAppTimeout '5000' String
    Set-Reg 'HKLM:\SYSTEM\CurrentControlSet\Control' WaitToKillServiceTimeout '5000' String
}

Step 'visual-effects' {
    # Font smoothing stays on (text quality in captures).
    Set-Reg 'HKCU:\SOFTWARE\Microsoft\Windows\CurrentVersion\Themes\Personalize' EnableTransparency 0
    Set-Reg 'HKCU:\Control Panel\Desktop\WindowMetrics' MinAnimate '0' String
    Set-Reg 'HKCU:\SOFTWARE\Microsoft\Windows\CurrentVersion\Explorer\Advanced' TaskbarAnimations 0
    if (-not ('S' -as [type])) {
        Add-Type 'using System.Runtime.InteropServices;public class S{[DllImport("user32.dll")]public static extern bool SystemParametersInfo(int a,int b,int c,int d);}'
    }
    [S]::SystemParametersInfo(0x1043, 0, 0, 3) | Out-Null
}

Step 'account' {
    Set-LocalUser -Name nap-vm -PasswordNeverExpires $true
}

Step 'desktop-icons' {
    Set-Reg 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\Advanced' HideIcons 1
}

Step 'virtiofs' {
    # WinFsp + virtiofs.exe; mounts the share (N: Downloads) now and at every
    # boot. `nap-vm vm start` re-applies the configured letters. Needs step 'drivers' (viofs).
    & "$PSScriptRoot\virtiofs-setup.ps1" -Src $PSScriptRoot
}

Step 'taskbar-autohide' {
    # explorer rewrites StuckRects3 on exit and has not created it yet at first logon,
    # so patch it at the next logon: stop explorer, set byte 8 = 3, start explorer.
    $script = @'
Start-Transcript -Path C:\OEM\taskbar-autohide.log -Append | Out-Null
$sr = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\StuckRects3'
$run = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\RunOnce'
$cmd = 'powershell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File C:\OEM\taskbar-autohide.ps1'
if (-not (Test-Path -LiteralPath $sr)) {
    # explorer has not written its settings yet: try again at the next logon.
    Write-Output 'StuckRects3 missing; re-registering RunOnce'
    New-ItemProperty -Force -Path $run -Name nap-vm-taskbar -Value $cmd -PropertyType String | Out-Null
    Stop-Transcript | Out-Null
    exit 0
}
Stop-Process -Name explorer -Force -ErrorAction SilentlyContinue
Start-Sleep -Seconds 1
$v = (Get-ItemProperty $sr).Settings
$v[8] = 3
Set-ItemProperty $sr Settings $v
Start-Process explorer.exe
Stop-Transcript | Out-Null
'@
    Set-Content -Path C:\OEM\taskbar-autohide.ps1 -Value $script -Force
    Set-Reg 'HKCU:\Software\Microsoft\Windows\CurrentVersion\RunOnce' nap-vm-taskbar `
        'powershell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File C:\OEM\taskbar-autohide.ps1' String
}

# Agent last: a failure above never blocks it. install-agent.ps1 returns at once
# and restarts the agent from a detached helper, so poll for it in the step below.
# Ordering matters: the ivshmem and vdd driver installs must precede the agent,
# because the agent only maps the heap and switches display once those devices exist.
& "$PSScriptRoot\install-agent.ps1" -Src "$PSScriptRoot\nap-vm-agent.exe"

Step 'verify' {
    $dev = $null
    for ($i = 0; $i -lt 15 -and -not $dev; $i++) {
        $dev = Get-PnpDevice -PresentOnly -ErrorAction SilentlyContinue |
            Where-Object { $_.InstanceId -match 'VEN_1AF4&DEV_1110' -and $_.Status -eq 'OK' }
        if (-not $dev) { Start-Sleep -Seconds 1 }
    }
    if ($dev) { Write-Output "IVSHMEM device OK: $($dev.InstanceId)" }
    else { Fail 'verify : IVSHMEM device not present' }
    $vdd = Get-PnpDevice -PresentOnly -Class Display -ErrorAction SilentlyContinue |
        Where-Object { $_.InstanceId -like 'ROOT\MTTVDD\*' -and $_.Status -eq 'OK' }
    if ($vdd) { Write-Output "VDD device OK: $($vdd.InstanceId)" }
    else { Fail 'verify : MttVDD device not present' }
    $proc = $null
    for ($i = 0; $i -lt 30 -and -not $proc; $i++) {
        $proc = Get-Process -Name 'nap-vm-agent' -ErrorAction SilentlyContinue
        if (-not $proc) { Start-Sleep -Seconds 1 }
    }
    if ($proc) { Write-Output 'nap-vm-agent running' }
    else { Fail 'verify : nap-vm-agent is not running' }
}
# The host waits for this: a marker it reads on the next boot (nap-vm setup) and a shutdown it
# sees as the install VM's QEMU exiting. firstlogon.done only when every step worked.
# On a failure Windows stays on and shows what failed (the host's `nap-vm setup` keeps
# saying "still installing" and points to the console); the user starts over with --retry.
if ($script:failed) {
    Set-Content -Path C:\OEM\firstlogon.failed -Value $script:failed
    Stop-Transcript | Out-Null
    Start-Process notepad.exe C:\OEM\firstlogon.failed
    exit 1
}
Set-Content -Path C:\OEM\firstlogon.done -Value (Get-Date -Format o)
Stop-Transcript | Out-Null
Stop-Computer -Force
