# SPDX-License-Identifier: MIT
# discover_apps.ps1 -- enumerate installed Windows apps and emit JSON on stdout
#
# Consumed by nap_vm.guest.discovery (run in the guest through nap-vmd's
# exec verb). Only what the Windows Start Menu shows is emitted, deduped by
# lowercase executable path or UWP AUMID:
#
#   2. Start Menu .lnk recursion (ProgramData + every user profile)
#   3. UWP / MSIX packages whose AUMID is in Get-StartApps
#   3b. Start-menu AppIDs that are plain exe paths ({KnownFolderGUID}\file.exe)
#   5. Essentials (File Explorer / Calculator / Settings) -- always emitted
#
# Output schema per entry (JSON array on stdout):
#
#   { "name": str, "path": str, "args": str,
#     "source": "win32" | "uwp", "wm_class_hint": str,
#     "launch_uri": str, "icon_b64": str,
#     "start_menu_folder": str }   # relative Start Menu subfolder, "" for top-level
#
# `launch_uri`: for source "uwp" the bare AUMID `PackageFamilyName!AppId`
# (no `shell:AppsFolder\` prefix); empty for "win32". A trailing
# `{"_truncated": true}` element signals that the guest clipped its output.
# The last element is `{"_schemes": [{"scheme", "command", "exe"}]}`: every
# HKCR URL protocol whose open command's executable exists (filtered host-side).

$ErrorActionPreference = 'Continue'

$MAX_APPS       = 500
$MAX_ICON_BYTES = 1MB
$MAX_NAME_LEN   = 255
$MAX_PATH_LEN   = 1024
$ICON_SIZE      = 32

# --- Helpers ---------------------------------------------------------------

function ConvertTo-IconBase64 {
    param([string]$SourcePath, [int]$Size = $ICON_SIZE)
    if (-not $SourcePath) { return '' }
    if (-not (Test-Path -LiteralPath $SourcePath -PathType Leaf)) { return '' }
    $icon = $null; $bmp = $null; $resized = $null; $g = $null; $ms = $null
    try {
        Add-Type -AssemblyName System.Drawing -ErrorAction Stop
        $icon = [System.Drawing.Icon]::ExtractAssociatedIcon($SourcePath)
        if (-not $icon) { return '' }
        $bmp = $icon.ToBitmap()
        $resized = New-Object System.Drawing.Bitmap($Size, $Size)
        $g = [System.Drawing.Graphics]::FromImage($resized)
        $g.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
        $g.DrawImage($bmp, 0, 0, $Size, $Size)
        $ms = New-Object System.IO.MemoryStream
        $resized.Save($ms, [System.Drawing.Imaging.ImageFormat]::Png)
        $bytes = $ms.ToArray()
        if ($bytes.Length -gt $MAX_ICON_BYTES) { return '' }
        return [Convert]::ToBase64String($bytes)
    } catch {
        return ''
    } finally {
        if ($ms)      { $ms.Dispose() }
        if ($g)       { $g.Dispose() }
        if ($resized) { $resized.Dispose() }
        if ($bmp)     { $bmp.Dispose() }
        if ($icon)    { $icon.Dispose() }
    }
}

function Get-WmClassHint {
    param([string]$ExePath)
    if (-not $ExePath) { return '' }
    try {
        $stem = [System.IO.Path]::GetFileNameWithoutExtension($ExePath)
        if (-not $stem) { return '' }
        $safe = ($stem.ToLower() -replace '[^a-z0-9_-]', '')
        if ($safe.Length -gt 64) { $safe = $safe.Substring(0, 64) }
        return $safe
    } catch { return '' }
}

function Get-DisplayName {
    param([string]$ExePath, [string]$Fallback = '')
    try {
        $item = Get-Item -LiteralPath $ExePath -ErrorAction Stop
        $vi = $item.VersionInfo
        if ($vi -and $vi.FileDescription -and $vi.FileDescription.Trim()) {
            return $vi.FileDescription.Trim()
        }
    } catch { }
    if ($Fallback) { return $Fallback }
    try { return [System.IO.Path]::GetFileNameWithoutExtension($ExePath) } catch { return '' }
}

function Get-AppDescription {
    # Pull a one-line description from the executable's version metadata.
    # Win32 binaries rarely fill Comments; ProductName + CompanyName are the
    # only fields we can rely on. The output lands in the Linux .desktop
    # Comment= key (a tooltip), so identical-to-the-name strings are still
    # useful -- better to surface "Microsoft Edge" than the project-wide
    # "Windows application via nap-vm" generic stamp.
    #
    # Order:
    #   1. Comments -- most authored field; trust it when set.
    #   2. ProductName when distinct from FileDescription (gives e.g.
    #      "Microsoft Windows Operating System" for inbox tools where the
    #      FileDescription is just "Notepad").
    #   3. CompanyName when present -- "by Microsoft Corporation" is a
    #      meaningful tooltip even when ProductName duplicates the name.
    #   4. Bare ProductName as a last resort (still better than nothing).
    param([string]$ExePath)
    try {
        $item = Get-Item -LiteralPath $ExePath -ErrorAction Stop
        $vi = $item.VersionInfo
        if (-not $vi) { return '' }
        $comments = if ($vi.Comments) { $vi.Comments.Trim() } else { '' }
        if ($comments) { return $comments }
        $product = if ($vi.ProductName) { $vi.ProductName.Trim() } else { '' }
        $fileDesc = if ($vi.FileDescription) { $vi.FileDescription.Trim() } else { '' }
        $company = if ($vi.CompanyName) { $vi.CompanyName.Trim() } else { '' }
        if ($product -and $product -ne $fileDesc) { return $product }
        if ($company) { return "by $company" }
        if ($product) { return $product }
    } catch { }
    return ''
}

function Resolve-AdvertisedShortcut {
    # Office 2016 (and other MSI) apps install *advertised* Start Menu shortcuts:
    # the .lnk stores a Windows Installer "Darwin descriptor", not a direct exe
    # path. WScript.Shell's .TargetPath resolves such a shortcut to the product's
    # generic icon stub under C:\Windows\Installer\{ProductCode}\ (e.g.
    # xlicons.exe), whose FileDescription is a shared "Microsoft Office 2016
    # component" -- so Word/Excel/PowerPoint all resolve to look-alike stubs that
    # dedup into one dead entry (#680). MsiGetShortcutTarget + MsiGetComponentPath
    # resolve the advertisement to the REAL installed executable. Returns the
    # resolved .exe path, or '' when the shortcut isn't an advertised/installed
    # MSI target (caller then keeps the plain .TargetPath). Best-effort: any
    # failure (no msi.dll interop, not advertised, component absent) returns ''.
    param([string]$LnkPath)
    if (-not $script:MsiInteropTried) {
        $script:MsiInteropTried = $true
        try {
            Add-Type -Namespace nap-vm -Name Msi -ErrorAction Stop -MemberDefinition @'
[System.Runtime.InteropServices.DllImport("msi.dll", CharSet=System.Runtime.InteropServices.CharSet.Unicode)]
public static extern uint MsiGetShortcutTarget(string szShortcutTarget, System.Text.StringBuilder szProductCode, System.Text.StringBuilder szFeatureId, System.Text.StringBuilder szComponentCode);
[System.Runtime.InteropServices.DllImport("msi.dll", CharSet=System.Runtime.InteropServices.CharSet.Unicode)]
public static extern int MsiGetComponentPath(string szProduct, string szComponent, System.Text.StringBuilder lpPathBuf, ref uint pcchBuf);
'@
            $script:MsiInteropReady = $true
        } catch {
            $script:MsiInteropReady = $false
        }
    }
    if (-not $script:MsiInteropReady) { return '' }
    try {
        # Product + Component are GUID strings (38 chars); Feature can be longer.
        $prod = New-Object System.Text.StringBuilder 40
        $feat = New-Object System.Text.StringBuilder 260
        $comp = New-Object System.Text.StringBuilder 40
        $rc = [nap-vm.Msi]::MsiGetShortcutTarget($LnkPath, $prod, $feat, $comp)
        # ERROR_SUCCESS = 0; a normal (non-advertised) shortcut returns non-zero.
        if ($rc -ne 0) { return '' }
        $buf = New-Object System.Text.StringBuilder 1024
        [uint32]$len = 1024
        $state = [nap-vm.Msi]::MsiGetComponentPath($prod.ToString(), $comp.ToString(), $buf, [ref]$len)
        # INSTALLSTATE_LOCAL = 3, INSTALLSTATE_SOURCE = 4 -> a usable install.
        if ($state -eq 3 -or $state -eq 4) {
            $p = $buf.ToString()
            if ($p -and $p -match '\.exe$' -and (Test-Path -LiteralPath $p -PathType Leaf)) {
                return $p
            }
        }
    } catch { }
    return ''
}

function Read-IconBytesFromFile {
    param([string]$Path)
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return '' }
    try {
        $bytes = [System.IO.File]::ReadAllBytes($Path)
        if ($bytes.Length -eq 0) { return '' }
        if ($bytes.Length -gt $MAX_ICON_BYTES) { return '' }
        return [Convert]::ToBase64String($bytes)
    } catch { return '' }
}

function Get-ExeHash {
    # SHA256 of an app's executable, used host-side to detect when an app was
    # updated (icon may have changed) vs unchanged (skip re-extraction). Returns
    # '' for non-file paths (UWP InstallLocation dirs), missing or locked files.
    param([string]$Path)
    if (-not $Path) { return '' }
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return '' }
    try {
        return (Get-FileHash -LiteralPath $Path -Algorithm SHA256 -ErrorAction Stop).Hash.ToLower()
    } catch { return '' }
}

# --- Readiness gate (first-boot race avoidance) ----------------------------
# At Sysprep first-boot the user session has just started: AppX deployment
# is still finishing, Start Menu indexer hasn't propagated all .lnk files
# yet, AppXSvc may still be queueing work. discovery firing in this 30-60 s
# window returns partial / empty results -- kernalix7 reported the menu
# populating one install, missing UWP entries the next, despite identical
# config. Both symptoms collapse to "we ran too early".
#
# Gate: wait until BOTH conditions hold or until the bounded budget
# expires (we proceed regardless after timeout -- a partial discovery is
# better than none, and the host's retry-on-empty layer covers the
# all-empty case).
#
#   1. AppXSvc service is Running. If it's StartPending / Stopped the
#      AppX broker can't service Get-AppxPackage queries reliably.
#   2. Start Menu has at least one .lnk under ProgramData. The default
#      Windows Start Menu ships dozens of these; their absence means
#      first-boot Start Menu population is still in flight.
#
# Quiescence: poll every 1 s; require 3 consecutive samples where
# AppXSvc is Running + .lnk count is non-zero before declaring ready.
# This catches the case where AppXSvc flips Running briefly during
# StartPending -> Running -> restart cycles. Five minutes after boot that
# race is over and the gate is skipped, so a refresh after an install starts
# at once. (TickCount is ms since boot; negative once it wraps after 24.9
# days, which is long past boot too.)

$readyBudgetSec = 60
$pollIntervalSec = 1
$uptimeMs = [Environment]::TickCount
$stableSamplesNeeded = if ($uptimeMs -lt 0 -or $uptimeMs -gt 300000) { 0 } else { 3 }
$readyDeadline = (Get-Date).AddSeconds($readyBudgetSec)
$stableSamples = 0
$systemStartMenu = "$env:ProgramData\Microsoft\Windows\Start Menu\Programs"

if ($stableSamplesNeeded) {
    [Console]::Error.WriteLine("[discover] waiting for first-boot stability (max ${readyBudgetSec}s)...")
}
while ($stableSamples -lt $stableSamplesNeeded -and (Get-Date) -lt $readyDeadline) {
    $appxRunning = $false
    try {
        $svc = Get-Service -Name AppXSvc -ErrorAction Stop
        $appxRunning = ($svc.Status -eq 'Running')
    } catch {
        $appxRunning = $false
    }
    $lnkCount = 0
    try {
        $lnkCount = (Get-ChildItem -LiteralPath $systemStartMenu -Recurse -Filter '*.lnk' -ErrorAction SilentlyContinue |
            Measure-Object).Count
    } catch {
        $lnkCount = 0
    }
    if ($appxRunning -and $lnkCount -gt 0) {
        $stableSamples++
        if ($stableSamples -ge $stableSamplesNeeded) {
            [Console]::Error.WriteLine("[discover] stable (AppXSvc=Running, .lnk=$lnkCount, samples=$stableSamples) -- proceeding")
            break
        }
    } else {
        $stableSamples = 0
    }
    Start-Sleep -Seconds $pollIntervalSec
}
if ($stableSamples -lt $stableSamplesNeeded) {
    [Console]::Error.WriteLine("[discover] stability budget exceeded (${readyBudgetSec}s); proceeding with potentially partial state")
}

# --- Accumulator -----------------------------------------------------------

$results = New-Object System.Collections.Generic.List[object]
$seen    = @{}

function Add-Result {
    param([hashtable]$Entry)
    if (-not $Entry) { return }
    if ($results.Count -ge $MAX_APPS) { return }
    $name = [string]$Entry.name
    $path = [string]$Entry.path
    if (-not $name -or -not $path) { return }
    if ($name.Length -gt $MAX_NAME_LEN) { return }
    if ($path.Length -gt $MAX_PATH_LEN) { return }
    $key = if ($Entry.launch_uri) { ([string]$Entry.launch_uri).ToLower() }
           else { $path.ToLower() }
    if ($seen.ContainsKey($key)) { return }
    $seen[$key] = $true
    $results.Add([ordered]@{
        name              = $name
        description       = [string]$Entry.description
        path              = $path
        args              = [string]$Entry.args
        source            = [string]$Entry.source
        wm_class_hint     = [string]$Entry.wm_class_hint
        launch_uri        = [string]$Entry.launch_uri
        icon_b64          = [string]$Entry.icon_b64
        # #581 Goal 2: Start Menu subfolder (relative), '' for non-.lnk sources.
        start_menu_folder = [string]$Entry.start_menu_folder
        exe_hash      = Get-ExeHash $path
    }) | Out-Null
}

# --- Source 2: Start Menu .lnk files ---------------------------------------

$startDirs = @()
if ($env:ProgramData) {
    $startDirs += (Join-Path $env:ProgramData 'Microsoft\Windows\Start Menu\Programs')
}
try {
    $userProfiles = Get-ChildItem -Path 'C:\Users' -Directory -ErrorAction SilentlyContinue
    foreach ($u in $userProfiles) {
        if ($u.Name -in @('Default', 'Default User', 'Public', 'All Users')) { continue }
        $p = Join-Path $u.FullName 'AppData\Roaming\Microsoft\Windows\Start Menu\Programs'
        if (Test-Path -LiteralPath $p) { $startDirs += $p }
    }
} catch { }

$wsh = $null
try { $wsh = New-Object -ComObject WScript.Shell } catch { }

foreach ($d in $startDirs) {
    if (-not $wsh) { break }
    try {
        # L3 hardening: bound recursion depth. Start Menu\Programs layouts
        # with symlink loops or pathologically deep nesting could otherwise
        # stall the guest until the host-side 120s timeout fires. PowerShell
        # 5.1+ honors -Depth on Get-ChildItem. The MAX_APPS post-filter
        # still caps absolute output size.
        Get-ChildItem -Path $d -Recurse -Depth 8 -Filter '*.lnk' -ErrorAction SilentlyContinue |
            ForEach-Object {
                try {
                    $lnk = $wsh.CreateShortcut($_.FullName)
                    $target = [string]$lnk.TargetPath
                    # Advertised (MSI/Darwin) shortcuts: .TargetPath resolves to a
                    # shared icon stub under C:\Windows\Installer\, collapsing all
                    # of Office into one dead entry (#680). Resolve the real
                    # installed exe via the Installer API. Only such stubs are
                    # asked: the interop's Add-Type compile costs ~0.4 s per run.
                    if ($target -like "$env:WINDIR\Installer\*") {
                        $advTarget = Resolve-AdvertisedShortcut $_.FullName
                        if ($advTarget) { $target = $advTarget }
                    }
                    if (-not $target) { return }
                    if ($target -notmatch '\.exe$') { return }
                    if (-not (Test-Path -LiteralPath $target -PathType Leaf)) { return }
                    $baseName = [System.IO.Path]::GetFileNameWithoutExtension($_.Name)
                    # .lnk shortcuts have a Description property (the Comment
                    # field in shortcut Properties); prefer it when set since
                    # it's user-curated, then fall back to exe metadata.
                    $lnkDesc = ''
                    try { $lnkDesc = [string]$lnk.Description } catch { $lnkDesc = '' }
                    if (-not $lnkDesc) { $lnkDesc = Get-AppDescription $target }
                    # #581 Goal 2: the Start Menu subfolder this .lnk lives in,
                    # relative to its Programs root ($d). e.g. a shortcut at
                    # ...\Programs\Microsoft Office\Tools\Foo.lnk -> "Microsoft
                    # Office\Tools"; a top-level shortcut -> "". The host mirrors
                    # this into a nested nap-vm submenu. Only the relative
                    # subpath is emitted -- never the absolute / user path.
                    $smFolder = ''
                    try {
                        $lnkDir = [System.IO.Path]::GetDirectoryName($_.FullName)
                        if ($lnkDir -and $lnkDir.Length -gt $d.Length -and
                            $lnkDir.ToLower().StartsWith($d.ToLower())) {
                            $smFolder = $lnkDir.Substring($d.Length).Trim('\').Trim('/')
                        }
                    } catch { $smFolder = '' }
                    Add-Result @{
                        name              = Get-DisplayName -ExePath $target -Fallback $baseName
                        description       = $lnkDesc
                        path              = $target
                        args              = [string]$lnk.Arguments
                        source            = 'win32'
                        wm_class_hint     = Get-WmClassHint $target
                        launch_uri        = ''
                        icon_b64          = ConvertTo-IconBase64 $target
                        start_menu_folder = $smFolder
                    }
                } catch { }
            }
    } catch { }
}

# --- Source 3: UWP / MSIX packages -----------------------------------------

try {
    $pkgs = Get-AppxPackage -AllUsers -ErrorAction SilentlyContinue
    # Canonical Start-menu names keyed by AUMID. Many UWP manifests give the
    # display name as an `ms-resource:` indirection that PowerShell can't resolve
    # non-interactively -- the package name then falls back to the dotted
    # PackageFamilyName (e.g. "Microsoft.Windows.Photos"), which the host junk
    # filter drops. Get-StartApps resolves the real label ("Photos"), so real
    # apps aren't lost and we don't depend on a hardcoded allowlist (#545).
    $startAppNames = @{}
    try {
        Get-StartApps -ErrorAction SilentlyContinue | ForEach-Object {
            if ($_.AppID) { $startAppNames[[string]$_.AppID] = [string]$_.Name }
        }
    } catch { }
    foreach ($pkg in $pkgs) {
        try {
            if ($pkg.IsFramework) { continue }
            if ($pkg.SignatureKind -eq 'System') { continue }
            if (-not $pkg.InstallLocation) { continue }
            $manifestPath = Join-Path $pkg.InstallLocation 'AppxManifest.xml'
            if (-not (Test-Path -LiteralPath $manifestPath)) { continue }
            [xml]$manifest = Get-Content -LiteralPath $manifestPath -ErrorAction SilentlyContinue
            if (-not $manifest) { continue }

            $apps = $null
            try { $apps = $manifest.Package.Applications.Application } catch { $apps = $null }
            if (-not $apps) { continue }
            if ($apps -isnot [System.Collections.IEnumerable]) { $apps = @($apps) }

            foreach ($appNode in $apps) {
                try {
                    $appId = [string]$appNode.Id
                    if (-not $appId) { continue }
                    # Emit the bare AUMID; the host (daemon.py) prepends
                    # `shell:AppsFolder\` itself.
                    $aumid = "$($pkg.PackageFamilyName)!$appId"

                    # #581: in the default Start-Menu-only mode, keep only UWP
                    # apps the Start Menu actually shows (AUMID in Get-StartApps).
                    # Drops background/headless packages. Fall back to emitting
                    # all when Get-StartApps came back empty (non-interactive
                    # session) so we never hide every UWP app.
                    if ($startAppNames.Count -gt 0 `
                        -and -not $startAppNames.ContainsKey($aumid)) {
                        continue
                    }

                    $ve = $null
                    foreach ($probe in 'VisualElements', 'uap:VisualElements') {
                        try {
                            $probed = $appNode.$probe
                            if ($probed) { $ve = $probed; break }
                        } catch { }
                    }

                    $displayName = [string]$pkg.Name
                    $description = ''
                    if ($ve) {
                        $dn = [string]$ve.DisplayName
                        if ($dn -and ($dn -notmatch '^ms-resource:')) {
                            $displayName = $dn
                        }
                        # Canonical Start-menu name wins (resolves ms-resource
                        # display names so e.g. Photos isn't dropped as dotted junk).
                        if ($startAppNames.ContainsKey($aumid)) {
                            $displayName = $startAppNames[$aumid]
                        }
                        # AppxManifest's <VisualElements Description="..."> is the
                        # Start-menu tooltip -- exactly what we want for the
                        # Linux .desktop Comment field. Skip ms-resource:
                        # indirections that PowerShell can't resolve in a
                        # non-interactive session.
                        $desc = [string]$ve.Description
                        if ($desc -and ($desc -notmatch '^ms-resource:')) {
                            $description = $desc.Trim()
                        }
                    }
                    # Fall back to the package-level <Properties><Description>.
                    if (-not $description) {
                        try {
                            $pkgDesc = [string]$manifest.Package.Properties.Description
                            if ($pkgDesc -and ($pkgDesc -notmatch '^ms-resource:')) {
                                $description = $pkgDesc.Trim()
                            }
                        } catch { }
                    }

                    $logoRel = ''
                    if ($ve) {
                        foreach ($attr in 'Square44x44Logo', 'Square30x30Logo', 'SmallLogo', 'Logo') {
                            try {
                                $val = [string]$ve.$attr
                                if ($val) { $logoRel = $val; break }
                            } catch { }
                        }
                    }

                    $iconB64 = ''
                    if ($logoRel) {
                        $logoPath = Join-Path $pkg.InstallLocation $logoRel
                        $iconB64 = Read-IconBytesFromFile $logoPath
                        if (-not $iconB64) {
                            $parent = [System.IO.Path]::GetDirectoryName($logoPath)
                            $stem = [System.IO.Path]::GetFileNameWithoutExtension($logoPath)
                            $ext = [System.IO.Path]::GetExtension($logoPath)
                            foreach ($scale in '100', '200', '400') {
                                $scaled = Join-Path $parent "$stem.scale-$scale$ext"
                                $iconB64 = Read-IconBytesFromFile $scaled
                                if ($iconB64) { break }
                            }
                        }
                    }

                    # path must be non-empty per core contract; use InstallLocation as placeholder.
                    Add-Result @{
                        name          = $displayName
                        description   = $description
                        path          = [string]$pkg.InstallLocation
                        args          = ''
                        source        = 'uwp'
                        wm_class_hint = ''
                        launch_uri    = $aumid
                        icon_b64      = $iconB64
                    }
                } catch { }
            }
        } catch { }
    }
} catch { }

# --- Source 3b: Start Menu AppIDs that point at a plain .exe ----------------
#
# Get-StartApps lists every Start Menu entry. Most carry a real UWP AUMID
# ("PackageFamilyName!AppId"), but classic Win32 apps are listed with an AppID
# that IS a path: "{KnownFolderGUID}\file.exe" (some editions' Calculator reports
# "{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\win32calc.exe") or, occasionally, an
# absolute path. Such an AppID must run the executable itself -- launching it
# as explorer.exe shell:AppsFolder\<AppID> opens no window at all. Emit them as
# win32 entries; the host collapses the ones a Start Menu .lnk already produced
# (same exe, different name) by normalized executable path, keeping the
# Start-menu name.


$windirRoot = if ($env:WINDIR) { $env:WINDIR } else { 'C:\Windows' }
$KnownFolderRoots = @{
    '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}' = (Join-Path $windirRoot 'System32')
    '{6D809377-6AF0-444B-8957-A3773F02200E}' = $env:ProgramFiles
    '{7C5A40EF-A0FB-4BFC-874A-C0F2E0B9FA8E}' = ${env:ProgramFiles(x86)}
    '{F38BF404-1D43-42F2-9305-67DE0B28FC23}' = $windirRoot
}

function Resolve-StartMenuAppIdExe {
    # Expand a Start-menu AppID to its executable, or '' when it is a real UWP
    # AUMID ("!"), not an .exe, or the file isn't there.
    param([string]$AppId)
    if (-not $AppId -or $AppId -match '!') { return '' }
    if ($AppId -notmatch '(?i)\.exe$') { return '' }
    $exe = ''
    if ($AppId -match '(?i)^(\{[0-9a-f-]{36}\})\\(.+)$') {
        $root = $null
        try { $root = $KnownFolderRoots[$Matches[1].ToUpperInvariant()] } catch { $root = $null }
        if (-not $root) { return '' }
        $exe = Join-Path $root $Matches[2]
    } elseif ($AppId -match '(?i)^[a-z]:\\') {
        $exe = $AppId
    } else {
        return ''
    }
    if (Test-Path -LiteralPath $exe -PathType Leaf) { return $exe }
    return ''
}

if ($startAppNames) {
foreach ($startApp in $startAppNames.GetEnumerator()) {
    try {
        $appId = [string]$startApp.Key
        $exe = Resolve-StartMenuAppIdExe $appId
        if (-not $exe) { continue }
        # Emitted with source 'uwp' + the AppID in launch_uri on purpose: the
        # host recognises an AppID that is really a plain exe path and rewrites
        # the entry into a win32 app it launches directly (resolve_start_menu_appid
        # in guest/discovery.py). It also flags the entry as the Start-menu name,
        # so dedupe keeps "Calculator" over a .lnk-derived "Windows Calculator".
        Add-Result @{
            name          = [string]$startApp.Value
            description   = Get-AppDescription $exe
            path          = $exe
            args          = ''
            source        = 'uwp'
            wm_class_hint = Get-WmClassHint $exe
            launch_uri    = $appId
            icon_b64      = ConvertTo-IconBase64 $exe
        }
    } catch { }
}
}  # end if ($startAppNames)

# --- Source 5: Essentials (always emit) ------------------------------------
#
# OS staples (File Explorer, Calculator, Settings) sometimes fall through
# the previous sources -- File Explorer has no Start Menu .lnk, and UWP apps
# whose DisplayName is an unresolved ms-resource: lookup get filtered as
# junk by the host because their fallback name is a dotted package id.
# Emit them explicitly here with proper icons + launch args so the host
# always shows them in the app menu without resorting to synthesized stubs.


# File Explorer -- must launch with a shell: argument so it opens a window instead
# of trying to take over as the user shell. ``shell:MyComputerFolder`` opens the
# "This PC" view.
try {
    $explorer = Join-Path $env:WINDIR 'explorer.exe'
    if (Test-Path -LiteralPath $explorer) {
        # Pull the real description from explorer.exe's VersionInfo via the
        # same Get-AppDescription helper Source 1-4 use -- no hardcoded
        # string. Stock Win11 returns "Microsoft(R) Windows(R) Operating
        # System" (ProductName, since it differs from FileDescription
        # "Windows Explorer").
        Add-Result @{
            name          = 'File Explorer'
            description   = Get-AppDescription $explorer
            path          = $explorer
            args          = 'shell:MyComputerFolder'
            source        = 'win32'
            wm_class_hint = 'explorer'
            launch_uri    = ''
            icon_b64      = ConvertTo-IconBase64 $explorer
        }
    }
} catch { }

# Resolve a UWP package by family-name prefix and emit the entry, pulling
# the icon from the same AppxManifest path the main UWP scan uses. Skips
# silently if the package isn't installed (some Windows SKUs ship without
# Calculator on the Server image, for example).
function Emit-EssentialUwp([string]$FamilyPrefix, [string]$DisplayName, [string]$AppId, [string]$WmClassHint, [string]$DefaultDescription = '') {
    try {
        $pkg = Get-AppxPackage -AllUsers -ErrorAction SilentlyContinue |
            Where-Object { $_.PackageFamilyName -like "$FamilyPrefix*" } |
            Select-Object -First 1
        if (-not $pkg) { return }
        if (-not $pkg.InstallLocation) { return }
        $manifestPath = Join-Path $pkg.InstallLocation 'AppxManifest.xml'
        if (-not (Test-Path -LiteralPath $manifestPath)) { return }
        [xml]$manifest = Get-Content -LiteralPath $manifestPath -ErrorAction SilentlyContinue
        if (-not $manifest) { return }

        $aumid = "$($pkg.PackageFamilyName)!$AppId"

        # Mine the same Square logo path the main UWP block uses so the
        # icon matches what users see in Start Menu.
        $logoRel = ''
        try {
            $apps = $manifest.Package.Applications.Application
            if ($apps -isnot [System.Collections.IEnumerable]) { $apps = @($apps) }
            foreach ($appNode in $apps) {
                if ([string]$appNode.Id -ne $AppId) { continue }
                $ve = $null
                foreach ($probe in 'VisualElements', 'uap:VisualElements') {
                    try {
                        $probed = $appNode.$probe
                        if ($probed) { $ve = $probed; break }
                    } catch { }
                }
                if ($ve) {
                    foreach ($attr in 'Square44x44Logo', 'Square30x30Logo', 'SmallLogo', 'Logo') {
                        try {
                            $val = [string]$ve.$attr
                            if ($val) { $logoRel = $val; break }
                        } catch { }
                    }
                }
                break
            }
        } catch { }

        $iconB64 = ''
        if ($logoRel) {
            $logoPath = Join-Path $pkg.InstallLocation $logoRel
            $iconB64 = Read-IconBytesFromFile $logoPath
            if (-not $iconB64) {
                $parent = [System.IO.Path]::GetDirectoryName($logoPath)
                $stem = [System.IO.Path]::GetFileNameWithoutExtension($logoPath)
                $ext = [System.IO.Path]::GetExtension($logoPath)
                foreach ($scale in '100', '200', '400') {
                    $scaled = Join-Path $parent "$stem.scale-$scale$ext"
                    $iconB64 = Read-IconBytesFromFile $scaled
                    if ($iconB64) { break }
                }
            }
        }

        # Mine the AppxManifest for a real description if available;
        # ms-resource: indirections fall back to a sensible default.
        $emitDesc = ''
        try {
            $apps = $manifest.Package.Applications.Application
            if ($apps -isnot [System.Collections.IEnumerable]) { $apps = @($apps) }
            foreach ($appNode in $apps) {
                if ([string]$appNode.Id -ne $AppId) { continue }
                $ve = $null
                foreach ($probe in 'VisualElements', 'uap:VisualElements') {
                    try { if ($appNode.$probe) { $ve = $appNode.$probe; break } } catch { }
                }
                if ($ve) {
                    $d = [string]$ve.Description
                    if ($d -and ($d -notmatch '^ms-resource:')) { $emitDesc = $d.Trim() }
                }
                break
            }
        } catch { }

        # Fall back to a curated one-liner when the manifest's Description
        # was an ms-resource: indirection (PowerShell can't resolve those
        # in a non-interactive session, so we'd otherwise stamp the
        # generic 'Windows application via nap-vm' for staples).
        if (-not $emitDesc -and $DefaultDescription) {
            $emitDesc = $DefaultDescription
        }

        Add-Result @{
            name          = $DisplayName
            description   = $emitDesc
            path          = [string]$pkg.InstallLocation
            args          = ''
            source        = 'uwp'
            wm_class_hint = $WmClassHint
            launch_uri    = $aumid
            icon_b64      = $iconB64
        }
    } catch { }
}

Emit-EssentialUwp 'Microsoft.WindowsCalculator_' 'Calculator' 'App' 'calculator' `
    'Calculator app from the Windows guest'
Emit-EssentialUwp 'windows.immersivecontrolpanel_' 'Settings' 'microsoft.windows.immersivecontrolpanel' 'settings' `
    'Open the Windows guest Settings panel'

# --- URL schemes (HKCR keys with "URL Protocol") ------------------------------

$schemes = New-Object System.Collections.Generic.List[object]
try {
    foreach ($k in Get-ChildItem Registry::HKEY_CLASSES_ROOT -ErrorAction SilentlyContinue) {
        if ($null -eq $k.GetValue('URL Protocol')) { continue }
        $cmd = (Get-ItemProperty -LiteralPath "Registry::HKEY_CLASSES_ROOT\$($k.PSChildName)\shell\open\command" -ErrorAction SilentlyContinue).'(default)'
        if (-not $cmd) { continue }
        $exe = if ($cmd -match '^\s*"([^"]+)"') { $Matches[1] } elseif ($cmd -match '^\s*(.+?\.exe)\b') { $Matches[1] } else { '' }
        $exe = [Environment]::ExpandEnvironmentVariables($exe)
        if ($exe -and (Test-Path -LiteralPath $exe -PathType Leaf)) {
            $schemes.Add([ordered]@{ scheme = $k.PSChildName; command = $cmd; exe = $exe }) | Out-Null
        }
    }
} catch { }

# --- Emit JSON -------------------------------------------------------------

$output = $results.ToArray()
if ($results.Count -ge $MAX_APPS) {
    $output = $output + [ordered]@{ _truncated = $true }
}
$output = $output + [ordered]@{ _schemes = $schemes.ToArray() }

# @(...) forces array encoding on PowerShell 5.1 even if the array has
# exactly one element (Compress otherwise emits a bare object).
ConvertTo-Json -InputObject @($output) -Depth 6 -Compress
