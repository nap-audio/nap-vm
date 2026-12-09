# Verify-and-run inside Windows, in one step (nap_vm.desktop.send builds the call).
#
# Copies the staged folder $Src (on the read-only share) into the NEW folder $Runs\$Id,
# opens every copied file with a share mode that denies writers and deleters, hashes the
# open handles, and compares them with nap-vm-manifest.txt, whose own SHA-256 the host
# passed as -ManifestSha. Only then, with all handles still held, does it start the
# verified file -Run: a typed launch derived here from that file and -Kind, never from
# command text the host built. -Kind exe starts the .exe itself; -Kind msi starts
# msiexec.exe from the system folder with /i and the file as one quoted argument.
# -RunArgs (an array) are quoted here by the CommandLineToArgvW rules; no command
# interpreter (no shell, no script host) ever parses a file name. Handles stay open -HoldSeconds after the
# start, so the installer opens the bytes that were checked. Anything unexpected throws
# before a process exists. With -Protect, $Runs is limited to SYSTEM and Administrators
# (write) and Users (read): non-elevated programs in Windows cannot change it afterwards;
# elevated programs can, and are out of scope. Prints "ok <files>" and "pid <n>".
# -Starter replaces the process start (tests run this script under PowerShell 7).
param(
    [Parameter(Mandatory = $true)][string]$Src,
    [Parameter(Mandatory = $true)][string]$Runs,
    [Parameter(Mandatory = $true)][string]$Id,
    [Parameter(Mandatory = $true)][string]$ManifestSha,
    [string]$Run = '',
    [string]$Kind = '',
    [string[]]$RunArgs = @(),
    [int]$HoldSeconds = 20,
    [switch]$Protect,
    [scriptblock]$Starter = $null
)
$ErrorActionPreference = 'Stop'
if ($Id -notmatch '^[0-9a-f]{16}$') { throw "bad transfer id $Id" }
$sep = [IO.Path]::DirectorySeparatorChar
$dst = Join-Path $Runs $Id
if (Test-Path -LiteralPath $dst) { throw "$dst exists already; nap-vm never reuses a folder" }
New-Item -ItemType Directory -Force -Path $Runs | Out-Null
if ($Protect -and -not $IsLinux) {
    icacls $Runs /inheritance:r /grant:r '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' '*S-1-5-32-545:(OI)(CI)RX' | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "could not protect ${Runs}: icacls exit $LASTEXITCODE" }
}
New-Item -ItemType Directory -Path $dst | Out-Null
Get-ChildItem -LiteralPath $Src -Force | Copy-Item -Destination $dst -Recurse -Force

function ConvertTo-ArgText([string]$a) {
    # One argument for CreateProcess (CommandLineToArgvW rules). Anything beyond plain
    # characters is quoted, so no character is special to the program's own parser.
    if ($a -match '^[A-Za-z0-9_./:=+-]+$') { return $a }
    $out = New-Object Text.StringBuilder
    [void]$out.Append('"')
    $slashes = 0
    foreach ($c in $a.ToCharArray()) {
        if ($c -eq '\') { $slashes++; continue }
        if ($c -eq '"') { [void]$out.Append('\', 2 * $slashes + 1); $slashes = 0; [void]$out.Append('"'); continue }
        if ($slashes) { [void]$out.Append('\', $slashes); $slashes = 0 }
        [void]$out.Append($c)
    }
    [void]$out.Append('\', 2 * $slashes)
    [void]$out.Append('"')
    $out.ToString()
}

$sha = [Security.Cryptography.SHA256]::Create()
function Get-HandleHash($h) {
    $h.Position = 0
    (($sha.ComputeHash($h)) | ForEach-Object { $_.ToString('x2') }) -join ''
}
$held = New-Object System.Collections.Generic.List[System.IO.FileStream]
try {
    $mpath = Join-Path $dst 'nap-vm-manifest.txt'
    $mh = [IO.File]::Open($mpath, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::Read)
    $held.Add($mh)
    if ((Get-HandleHash $mh) -ne $ManifestSha.ToLower()) { throw 'the manifest does not match what the host staged' }
    $mh.Position = 0
    $reader = New-Object IO.StreamReader($mh, (New-Object Text.UTF8Encoding($false)), $false, 65536, $true)
    $expected = @{}
    while ($null -ne ($line = $reader.ReadLine())) {
        if (-not $line) { continue }
        $parts = $line.Split("`t", 2)
        $expected[$parts[1]] = $parts[0]
    }
    $reader.Dispose()
    $base = (Get-Item -LiteralPath $dst).FullName.TrimEnd($sep) + $sep
    $count = 0
    foreach ($f in Get-ChildItem -LiteralPath $dst -Recurse -File -Force) {
        if ($f.FullName -eq $mpath) { continue }
        $rel = $f.FullName.Substring($base.Length).Replace([string]$sep, '/')
        if (-not $expected.ContainsKey($rel)) { throw "$rel was not staged; nothing started" }
        $h = [IO.File]::Open($f.FullName, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::Read)
        $held.Add($h)
        if ((Get-HandleHash $h) -ne $expected[$rel]) { throw "$rel does not match what the host staged; nothing started" }
        $count++
    }
    if ($count -ne $expected.Count) { throw "Windows holds $count of $($expected.Count) staged files; nothing started" }
    "ok $count"
    if ($Run) {
        if (-not $expected.ContainsKey($Run)) { throw "$Run is not one of the staged files" }
        $target = Join-Path $dst $Run.Replace('/', [string]$sep)
        $ext = [IO.Path]::GetExtension($target).ToLowerInvariant()
        $quoted = @($RunArgs | ForEach-Object { ConvertTo-ArgText $_ })
        if ($Kind -eq 'exe' -and $ext -eq '.exe') {
            $file = $target
            $line = $quoted -join ' '
        } elseif ($Kind -eq 'msi' -and $ext -eq '.msi') {
            $file = [IO.Path]::Combine([Environment]::SystemDirectory, 'msiexec.exe')
            $line = (@('/i', (ConvertTo-ArgText $target)) + $quoted) -join ' '
        } else {
            throw "nap-vm only starts .exe and .msi files ($Run as '$Kind' refused); nothing started"
        }
        if ($Starter) {
            & $Starter $file $line
        } else {
            $psi = New-Object Diagnostics.ProcessStartInfo
            $psi.FileName = $file
            $psi.Arguments = $line
            $psi.UseShellExecute = $false
            $psi.WorkingDirectory = Split-Path $target
            $p = [Diagnostics.Process]::Start($psi)
            "pid $($p.Id)"
        }
        if ($HoldSeconds -gt 0) { Start-Sleep -Seconds $HoldSeconds }
    }
} finally {
    foreach ($h in $held) { $h.Dispose() }
}
