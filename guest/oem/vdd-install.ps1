# SPDX-License-Identifier: MIT
# Installs the signed MttVDD virtual display driver (MIT, VirtualDrivers/Virtual-Display-Driver)
# and creates its root-enumerated device. Run from the media CD, elevated:
#
#   powershell -NoProfile -ExecutionPolicy Bypass -File <cd>\vdd-install.ps1 -Source <cd>\vdd
#
# The guest renders on the virtual display at the host monitor's pixel size (a 3200x2000 panel on
# a 3200x2000 desktop = 1 guest pixel per physical host pixel); nap-vmd sets the mode and DPI on
# link up. Without the driver the guest keeps its small virtio desktop and the host has to shrink
# every window into it.
param(
    # Directory holding MttVDD.inf, MttVDD.dll and the catalog.
    [Parameter(Mandatory = $true)][string]$Source,
    # Where the driver and its settings live in the guest (the driver reads vdd_settings.xml here).
    [string]$DriverDir = 'C:\VirtualDisplayDriver'
)
$ErrorActionPreference = 'Stop'

# Resolutions and refresh rates the driver offers. The host mode needs a 3200x2000 entry; both
# refresh rates stay so a guest that cannot do 120 Hz still gets 60.
$settings = @'
<?xml version='1.0' encoding='utf-8'?>
<vdd_settings>
    <monitors>
        <count>1</count>
    </monitors>
    <gpu>
        <friendlyname>default</friendlyname>
    </gpu>
    <global>
        <g_refresh_rate>60</g_refresh_rate>
        <g_refresh_rate>120</g_refresh_rate>
    </global>
    <resolutions>
        <resolution>
            <width>3200</width>
            <height>2000</height>
            <refresh_rate>120</refresh_rate>
        </resolution>
        <resolution>
            <width>1280</width>
            <height>800</height>
            <refresh_rate>60</refresh_rate>
        </resolution>
    </resolutions>
    <options>
        <CustomEdid>false</CustomEdid>
        <PreventSpoof>false</PreventSpoof>
        <EdidCeaOverride>false</EdidCeaOverride>
        <HardwareCursor>true</HardwareCursor>
        <SDR10bit>false</SDR10bit>
        <HDRPlus>false</HDRPlus>
        <logging>false</logging>
        <debuglogging>false</debuglogging>
    </options>
</vdd_settings>
'@

New-Item -ItemType Directory -Force -Path $DriverDir | Out-Null
foreach ($f in 'MttVDD.inf', 'MttVDD.dll', 'mttvdd.cat') {
    Copy-Item -Force (Join-Path $Source $f) $DriverDir
}
# Windows matches the catalog by name, but a case-sensitive copy is cheap insurance.
if (Test-Path (Join-Path $DriverDir 'mttvdd.cat')) {
    Move-Item -Force (Join-Path $DriverDir 'mttvdd.cat') (Join-Path $DriverDir 'MttVDD.cat')
}
[IO.File]::WriteAllText((Join-Path $DriverDir 'vdd_settings.xml'), $settings)

# Stage the driver package; a root-enumerated device does not appear by itself.
pnputil /add-driver (Join-Path $DriverDir 'MttVDD.inf') /install | Out-Null
if ($LASTEXITCODE -notin 0, 3010) { throw "pnputil MttVDD.inf exit $LASTEXITCODE" }

if (-not (Get-PnpDevice -InstanceId 'ROOT\MTTVDD\*' -ErrorAction SilentlyContinue)) {
    # What `devcon install MttVDD.inf Root\MttVDD` does, without shipping devcon: create the
    # device instance, mark it as root-enumerated and install the INF on it.
    Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class MttVddRoot {
  [StructLayout(LayoutKind.Sequential)]
  public struct SP_DEVINFO_DATA { public uint cbSize; public Guid ClassGuid; public uint DevInst; public IntPtr Reserved; }
  [DllImport("setupapi.dll", CharSet=CharSet.Unicode, SetLastError=true)]
  public static extern IntPtr SetupDiCreateDeviceInfoList(ref Guid ClassGuid, IntPtr hwndParent);
  [DllImport("setupapi.dll", CharSet=CharSet.Unicode, SetLastError=true)]
  public static extern bool SetupDiCreateDeviceInfo(IntPtr set, string name, ref Guid g, string desc, IntPtr hwnd, uint flags, ref SP_DEVINFO_DATA did);
  [DllImport("setupapi.dll", CharSet=CharSet.Unicode, SetLastError=true)]
  public static extern bool SetupDiSetDeviceRegistryProperty(IntPtr set, ref SP_DEVINFO_DATA did, uint prop, byte[] buf, uint len);
  [DllImport("setupapi.dll", SetLastError=true)]
  public static extern bool SetupDiCallClassInstaller(uint fn, IntPtr set, ref SP_DEVINFO_DATA did);
  [DllImport("setupapi.dll", SetLastError=true)]
  public static extern bool SetupDiDestroyDeviceInfoList(IntPtr set);
  [DllImport("newdev.dll", CharSet=CharSet.Unicode, SetLastError=true)]
  public static extern bool UpdateDriverForPlugAndPlayDevices(IntPtr hwndParent, string HardwareId, string FullInfPath, uint InstallFlags, out bool bRebootRequired);

  public static string Install(string hwid, string inf) {
    var guid = new Guid("4d36e968-e325-11ce-bfc1-08002be10318"); // Display
    IntPtr set = SetupDiCreateDeviceInfoList(ref guid, IntPtr.Zero);
    if (set == new IntPtr(-1)) return "CreateDeviceInfoList failed " + Marshal.GetLastWin32Error();
    var did = new SP_DEVINFO_DATA();
    did.cbSize = (uint)Marshal.SizeOf(typeof(SP_DEVINFO_DATA));
    // A root instance id needs all three parts; the hardware id stays `Root\MttVDD`.
    if (!SetupDiCreateDeviceInfo(set, hwid + "\\0000", ref guid, null, IntPtr.Zero, 0, ref did)) {
      int e = Marshal.GetLastWin32Error(); SetupDiDestroyDeviceInfoList(set);
      return "CreateDeviceInfo failed " + e;
    }
    byte[] id = System.Text.Encoding.Unicode.GetBytes(hwid + "\0\0");  // REG_MULTI_SZ: double NUL
    if (!SetupDiSetDeviceRegistryProperty(set, ref did, 1, id, (uint)id.Length)) {  // SPDRP_HARDWAREID
      int e = Marshal.GetLastWin32Error(); SetupDiDestroyDeviceInfoList(set);
      return "SetDeviceRegistryProperty failed " + e;
    }
    if (!SetupDiCallClassInstaller(25, set, ref did)) {  // DIF_REGISTERDEVICE
      int e = Marshal.GetLastWin32Error(); SetupDiDestroyDeviceInfoList(set);
      return "RegisterDevice failed " + e;
    }
    bool reboot;
    bool ok = UpdateDriverForPlugAndPlayDevices(IntPtr.Zero, hwid, inf, 1, out reboot);  // INSTALLFLAG_FORCE
    int err = Marshal.GetLastWin32Error();
    SetupDiDestroyDeviceInfoList(set);
    return "install ok=" + ok + " err=" + err + " reboot=" + reboot;
  }
}
'@
    $r = [MttVddRoot]::Install('Root\MttVDD', (Join-Path $DriverDir 'MttVDD.inf'))
    Write-Output $r
    if ($r -notlike 'install ok=True*') { throw "MttVDD install failed: $r" }
}

Start-Sleep -Seconds 3
Get-PnpDevice -Class Display |
    ForEach-Object { "$($_.Status) $($_.InstanceId) $($_.FriendlyName)" } |
    Out-String
