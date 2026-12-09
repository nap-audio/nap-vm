# virtiofs shares (nap_vm.vm.qemu.shares): one WinFsp.Launcher instance per mount tag,
# mounted as a global drive, at boot by the NapVmShares task. The viofs driver comes
# from the virtio-win drivers (first logon step 'drivers'). Idempotent; runs elevated:
# from first logon with -Src (the media: winfsp.msi, drivers\viofs\virtiofs.exe) and
# from `nap-vm vm start` without it, to apply the configured letters.
param(
    [string]$Shares = 'downloads=N,library=M',
    [string]$Src = ''
)
$ErrorActionPreference = 'Stop'
$bin = "${env:ProgramFiles(x86)}\WinFsp\bin"
$exe = 'C:\OEM\virtiofs\virtiofs.exe'
if ($Src) {
    if (-not (Test-Path "$bin\launchctl-x64.exe")) {
        $p = Start-Process msiexec.exe -Wait -PassThru -ArgumentList '/i', "`"$Src\winfsp.msi`"", '/qn', '/norestart'
        if ($p.ExitCode -notin 0, 3010) { throw "WinFsp install failed: msiexec $($p.ExitCode)" }
    }
    New-Item -ItemType Directory -Force (Split-Path $exe) | Out-Null
    Copy-Item -Force "$Src\drivers\viofs\virtiofs.exe" $exe
}
if (-not (Test-Path "$bin\launchctl-x64.exe")) { throw 'WinFsp is not installed (first logon step virtiofs)' }
if (-not (Test-Path $exe)) { throw "$exe is missing (first logon step virtiofs)" }

# The single-tag VirtioFsSvc (virtio-win guest tools) would grab the first device.
if (Get-Service VirtioFsSvc -ErrorAction SilentlyContinue) {
    Stop-Service VirtioFsSvc -Force
    Set-Service VirtioFsSvc -StartupType Manual
}
# What fsreg.bat writes, without cmd quoting of %1: the launcher substitutes tag and
# mount point. -F NTFS: elevated CreateProcess refuses files on other file system names.
$key = 'HKLM:\SOFTWARE\WOW6432Node\WinFsp\Services\virtiofs'
if (-not (Test-Path $key)) { New-Item -Force -Path $key | Out-Null }
New-ItemProperty -Force -Path $key -Name Executable -Value $exe -PropertyType String | Out-Null
New-ItemProperty -Force -Path $key -Name CommandLine -Value '-t %1 -m %2 -F NTFS' -PropertyType String | Out-Null
New-ItemProperty -Force -Path $key -Name JobControl -Value 1 -PropertyType DWord | Out-Null
# Only SYSTEM and Administrators may start/stop instances.
New-ItemProperty -Force -Path $key -Name Security -Value 'D:P(A;;RPWPLC;;;SY)(A;;RPWPLC;;;BA)' -PropertyType String | Out-Null

$mount = @'
param([string]$Shares)
# Instance viofs<letter> serves tag on <letter>:; instances not in $Shares are stopped.
$lc = "${env:ProgramFiles(x86)}\WinFsp\bin\launchctl-x64.exe"
$want = @{}
foreach ($pair in $Shares -split ',') { $tag, $letter = $pair -split '='; $want["viofs$letter"] = @($tag, $letter) }
foreach ($line in & $lc list) {
    $class, $name = -split $line
    if ($class -eq 'virtiofs' -and -not $want.ContainsKey($name)) { & $lc stop virtiofs $name | Out-Null }
}
foreach ($name in $want.Keys) {
    $tag, $letter = $want[$name]
    # At boot the launcher or the device may not be ready yet: retry.
    for ($i = 0; $i -lt 30 -and -not (Test-Path "${letter}:\"); $i++) {
        & $lc start virtiofs $name $tag "\\.\${letter}:" | Out-Null
        Start-Sleep -Seconds 1
    }
    if (Test-Path "${letter}:\") { "${letter}: = $tag" } else { "FAILED: ${letter}: = $tag not mounted" }
}
'@
Set-Content -Path C:\OEM\virtiofs-mount.ps1 -Value $mount -Force
$action = New-ScheduledTaskAction -Execute powershell.exe -Argument `
    "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File C:\OEM\virtiofs-mount.ps1 -Shares $Shares"
Register-ScheduledTask -Force -TaskName NapVmShares -Action $action -Trigger (New-ScheduledTaskTrigger -AtStartup) `
    -User SYSTEM -RunLevel Highest -Settings (New-ScheduledTaskSettingsSet -ExecutionTimeLimit 0) | Out-Null
& C:\OEM\virtiofs-mount.ps1 -Shares $Shares
