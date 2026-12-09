# nap-vm

[![CI](https://github.com/nap-audio/nap-vm/actions/workflows/ci.yml/badge.svg)](https://github.com/nap-audio/nap-vm/actions/workflows/ci.yml)
(CI: not run yet; the badge shows a result only once the repository is public.)

**Some Windows plugins won't run in Wine (those with hardware-bound or
iLok-style licensing), so nap-vm puts them in a Windows VM that looks and feels
like Omarchy and hands their sound to your Linux DAW through AudioGridder, so
you deal with Windows as little as possible.**

> **Status: not tested end-to-end yet.** The Python and Rust code is tested
> with fakes for QEMU, the window daemon, Hyprland, systemd and Windows; the
> PowerShell that checks and starts programs in Windows runs in the tests under
> PowerShell 7 on Linux; the README quickstart runs in Linux containers (see
> [Tested on](#tested-on)). No one has yet run the whole path (install
> Windows, play a plugin in Bitwig) with nap-vm on real hardware. The code was
> cut out of the setup its author uses every day on Omarchy with Bitwig. If you
> want the route with the most certainty today, hand
> [AGENT-BRIEFING.md](AGENT-BRIEFING.md) to your coding agent: it sets up
> yabridge first and the VM only if you need it.

## Who it's for

Omarchy users with Bitwig who have Windows plugins that yabridge cannot run.
New to all this? Take the VM route: it is the one with fewer surprises.

## You bring

- An x86_64 computer with hardware virtualization (KVM) and enough RAM and disk
  for a second operating system. nap-vm's defaults give Windows 4 CPU cores,
  8 GB RAM and a 128 GB (sparse) disk; change them in the config.
- **Your own Windows installation ISO and licence.** nap-vm ships no Windows,
  no licence and no product key, and works with whichever edition your ISO
  contains: it lists them and asks.
- Read and write access to `/dev/kvm`. nap-vm uses no libvirt, no libvirt
  group and no system service: it runs QEMU directly as you. On most
  distributions `/dev/kvm` belongs to the `kvm` group; nap-vm never changes
  groups, `nap-vm doctor` prints the command if you need it.

## What Windows can reach (trust model)

Read this before you install. The VM is meant for installers and plugins you
trust, on a computer you use alone.

- **Your files:** Windows sees one folder, `~/nap-vm/share`, which nap-vm
  creates for this, and may only read it (`[vm] downloads_readonly = true`).
  It does not see your Downloads folder unless you set `[vm] downloads_share
  = "~/Downloads"` yourself; `nap-vm doctor` then says so. Programs in
  Windows can read everything in the shared folder. virtiofsd runs as you
  without its namespace sandbox (that needs root or subordinate IDs), so
  Windows can also follow a symbolic link placed in the shared folder to
  wherever it points: keep links and private files out of it. The folder is
  not a sandbox.
- **What nap-vm starts in Windows:** everything you send or open is first
  copied on Linux into a new folder (no links, only regular files,
  Windows-safe names, size limits) with a list of SHA-256 sums. In Windows,
  one step copies it into a new folder `C:\ProgramData\nap-vm\runs\<id>`
  (only SYSTEM and Administrators may change it), checks every file through a
  handle that blocks writers, and starts the program while those handles are
  still open. A changed, missing or extra file stops it before anything runs.
  The program is started directly (the `.exe` itself, or `msiexec` for an
  `.msi`), never through a command interpreter, so a file name cannot add
  commands. Programs started this way **run elevated** (the agent runs with highest
  privileges, so installers need no UAC prompt): only run installers you
  trust. A hash check does not make a download safe, and it cannot protect
  against other elevated programs already running in Windows.
- **The link to Windows:** the window daemon and the agent in Windows prove to
  each other that they know a random secret (an HMAC challenge-response; the
  secret never crosses the connection). This is a mutual handshake with
  no confidentiality or message integrity after it: the connection is not
  encrypted. It runs over QEMU's user network, reachable on the host at
  `127.0.0.1` only, and the agent accepts connections only from QEMU's host
  address. Other users on the same computer can connect to `127.0.0.1` ports
  but cannot pass the handshake without the secret, which nap-vm keeps in your
  config directory and refuses to use unless only you can read it (0600).
- **What nap-vm changes in Windows:** Windows Update, Microsoft Defender and
  virtualization-based security stay at their defaults (`[guest]
  disable_vbs` and `[guest] defender_agent_exclusion` change them, off
  unless you set them before `nap-vm install`). The first logon does change
  other settings, for a quiet audio machine: automatic maintenance is off;
  the scheduled tasks for Application Experience, CEIP, Defrag, Disk
  Diagnostic, Maintenance, Power Efficiency Diagnostics, SystemRestore and
  Windows Error Reporting are disabled; the SysMain, Windows Search,
  DiagTrack, dmwappushservice and WerSvc services are disabled; telemetry,
  consumer features, lock screen, OneDrive and News are turned off by policy;
  the power plan never sleeps; audio threads get scheduling priority; Windows
  logs in automatically. `C:\OEM` (agent and secret) is readable only by
  SYSTEM and Administrators. The only certificate nap-vm trusts is the pinned
  signer of the IVSHMEM driver (Red Hat, Inc.), as a trusted publisher.
- **Downloads** (drivers, WinFsp, AudioGridder) are pinned by version and
  SHA-256, HTTPS on every redirect, size-limited.

## Quickstart

<!-- quickstart:start -->
```sh
git clone https://github.com/nap-audio/nap-vm.git && cd nap-vm
./install.sh --dry-run
./install.sh
"$HOME/.local/bin/nap-vm" install --iso /path/to/windows.iso
```
<!-- quickstart:end -->

Windows now installs by itself inside the VM (it restarts a few times; watch
it with `"$HOME/.local/bin/nap-vm" vm console` if you like). At the end of its
first logon it switches itself off. Then run (it tells you to wait if Windows
is still installing, and changes nothing until it has finished):

<!-- setup:start -->
```sh
"$HOME/.local/bin/nap-vm" setup
```
<!-- setup:end -->

What each step does:

- `./install.sh --dry-run` lists every file the installer would write. Then
  `./install.sh` copies nap-vm into `~/.local` (no sudo). It never replaces a
  file it did not write itself; if something is in the way it says so and
  changes nothing.
- `nap-vm install --iso` checks first that everything it needs is there
  (QEMU, OVMF, virtiofsd, 7-Zip, wimlib, xorriso, Rust with the Windows target)
  and tells you the exact package command if not (`nap-vm doctor` shows the
  same list; `nap-vm doctor --install-missing` installs the packages with sudo
  after saying why). It asks two questions (see "Downloads" below), builds the
  unattended-install media and starts the Windows installer. Add `--dry-run`
  to see the plan, including the full QEMU command line. If it is interrupted,
  `nap-vm install --iso … --retry` starts over; it deletes only the files that
  install had recorded as its own.
- `nap-vm setup` checks that the Windows install finished, builds and starts
  the window daemon, starts Windows, checks that its first logon succeeded,
  prepares the second disk `L:` and the shared folder, finds the Windows apps,
  puts them into the Omarchy menu, adds the Windows applet to the bar,
  starts the AudioGridder server installer in Windows (and installs the
  AudioGridder plugin for your DAW) and, if you said yes, the download watcher. It records
  how far it got (`<VM dir>/nap-vm-state.json`) and continues from there when
  run again. `--dry-run` works here too.

The commands are written with their full path because `~/.local/bin` is not
on every `PATH`. If it is on yours, plain `nap-vm` works.

## Using it

- **Windows apps** are in the Omarchy menu and open as normal Hyprland windows
  (`nap-vm open <app>`; `nap-vm apps list` shows the names). The VM starts on
  demand and pauses itself when no Windows window is open.
- **Installers:** `nap-vm send --run ~/Downloads/Setup.exe` copies it into
  Windows, checks it there and runs it there (see the trust model above).
  File managers get "Install in Windows" under Open With. nap-vm starts only
  `.exe` and `.msi` files (an `.msi` through `msiexec /i`); batch files,
  scripts (`.bat`, `.cmd`, `.ps1`, `.vbs`, `.js`) and app packages are refused
  before anything is copied. `nap-vm send` without `--run` still copies any
  file into Windows without starting it.
- **The bar applet** shows whether Windows is running, its memory and CPU,
  and the running Windows apps; it starts and stops the VM.
- **AudioGridder:** when the server's installer has finished in Windows, run
  `nap-vm apps refresh`, rescan plugins in your DAW, put the AudioGridder
  plugin on a track and add the server `127.0.0.1` in its settings
  (discovery does not reach into the VM). Then pick the Windows plugin inside
  AudioGridder.

What changes in your workflow: VM plugins live inside the AudioGridder rack,
so they don't load the moment you drop them on a track. Latency and CPU load
against yabridge have not been measured; nothing about them is claimed here.

### Downloads (opt-in)

`nap-vm install` asks whether it should offer `.exe`/`.msi` files for
installation. It is **off unless you say yes**. It watches the shared folder,
or a folder you name in `[auto_install] watch_dir` (for example
`"~/Downloads"`: your explicit choice; `nap-vm doctor` mentions it). For each
new installer nap-vm first makes its own copy (only real `.exe`/`.msi` files,
no links), then a notification asks "Install X in Windows?" with its size and
SHA-256. Only a click on *Install* runs exactly that copy, **inside the VM,
never on Linux**; a file changed after the question is not what runs. Change
it later in `~/.config/nap-vm/config` and run `nap-vm setup` again.

### Optional: CLAP rack for Bitwig

A CLAP rack for Bitwig that talks to the AudioGridder server (its own
project, not a fork of AudioGridder) will be offered as a prebuilt download
from nap-vm's releases, checked against a pinned SHA-256. It is not released
yet; until then the installer says "not available yet".

## Configuration

`~/.config/nap-vm/config` (TOML). Every key and its default is documented in
[data/config.example](data/config.example): VM directory, cores, RAM, disk
size, the Windows edition, an optional product-key file, the shared folder
(nap-vm's own, read-only to Windows by default), size limits for transfers,
two optional Windows security concessions (`[guest]`, off by default),
launcher entries and applet on/off, AudioGridder on/off, auto-install on/off
and its folder, the CLAP rack on/off.

## Updates

Windows Update stays on. Windows logs in automatically and is asked not to
restart while logged in, which it may still do for some updates. Every few
weeks, or when Windows says an update is waiting: close your Windows apps,
`nap-vm off`, then `nap-vm vm start`. To update nap-vm itself, fetch the new
version into your clone, then run `./install.sh` and `nap-vm setup`.

## Undo

<!-- undo:start -->
```sh
"$HOME/.local/bin/nap-vm" uninstall
```
<!-- undo:end -->

This stops the VM and removes what nap-vm recorded as its own and is still
exactly as it wrote it: the launcher entries, the menu block, the applet, the
units, the window daemon, the AudioGridder plugin files, nap-vm's downloads
and build directory, and finally the `nap-vm` command itself. Anything you
edited or put there yourself is listed and kept; the shared folder
`~/nap-vm/share` is removed only when it is empty. nap-vm's known state files
in `~/.local/state/nap-vm` (its log, its file list, the watcher's memory) are
deleted, and the folder goes only if nothing else is left in it. It asks
before deleting your config (`--remove-config`/`--keep-config` answer up
front); a config folder that is a link (into your dotfiles, say) is never
deleted through and stays. nap-vm makes no group or
system-service changes, so there is nothing of that kind to revert.

**Your Windows VM stays**: its disk holds your Windows installation and plugin
licences. To delete it too: `nap-vm uninstall --purge`. It deletes only the
files `nap-vm install` recorded as created by itself, lists every one with its
size, then you type `delete-windows` to confirm. A library disk counts only if
it is the very file nap-vm created; one outside the VM directory needs a
second confirmation (its file name). Each file is deleted only if it is still
the very file shown in the list (same device, inode, size and modification
time); a file replaced in the meantime is kept and reported. `--purge` refuses
while Windows runs. `install --retry` deletes only files whose identity still
matches what the interrupted install recorded. nap-vm counts a file as its own
only if it recorded it while creating it; anything else at the names it uses
(for example a `windows.tpm` you copied into the VM directory) is listed under
"not proven to be nap-vm's, delete by hand if you want" and left alone, and
`nap-vm install` and `--retry` refuse, before changing anything in the VM
directory, to start over such files. (On a first install, your answers to its
two questions and `--dir` are saved to `~/.config/nap-vm/config` before these
checks run.) Links and files with a second hard link are never deleted. The TPM folder (`<VM dir>/tpm`, with
`[vm] tpm = true`) is owned as a folder: install creates and records it, and
purge or `--retry` delete only swtpm's own state files in it, by exact name
(`tpm2-00.permall`, `tpm2-00.volatilestate`, `tpm2-00.savestate`, their
`TMP2-00.*` temporaries and `.lock`), each listed. A plain file you copy in
under one of swtpm's own names counts as swtpm's and can be deleted there;
keep backups under any other name. Anything else in there stays, and so does
the folder. If you turn the TPM on
after installing, nap-vm creates the folder at the next start without
recording it, so purge never deletes it. Every command takes `--dry-run`.

## Troubleshooting

Check in this order. A plugin that runs in the VM: is the VM up (bar applet
or `nap-vm vm status`)? Is the AudioGridder server running in Windows, and
does the AudioGridder plugin in your DAW point at `127.0.0.1`? Any other
Windows plugin: check yabridge first.

- `nap-vm doctor`: what is missing on this computer, in plain words.
- `~/.local/state/nap-vm/log`: every command nap-vm ran, in order.
- `<VM dir>/install.log`: QEMU's output during the Windows install.
- The install VM stays on and shows a Notepad window: the first logon failed
  (`C:\OEM\firstlogon.failed`, log in `C:\nap-vm-firstlogon.log`). Note what
  it says, `nap-vm off`, then `nap-vm install --iso … --retry`.
- Windows Setup stops and asks for a product key: answer in
  `nap-vm vm console`, or set `[vm] product_key_file` and install again.

## Known limitations

- **Omarchy only** for the look-and-feel parts (menu, applet, windows): they
  need Hyprland and the Omarchy shell. Without them, `nap-vm setup` says so
  and skips the launcher entries and the applet; `open` and `send` from a
  terminal remain (untested that way). On other distributions the install,
  dry-run and uninstall paths are tested in containers; the full path is not.
- **x86_64 only** (KVM, a Windows x64 guest). On any other CPU the commands
  that run the VM stop with a message before they change anything; `doctor`,
  `--dry-run` and `uninstall` work.
- **Bitwig** is the DAW this was built with. Other hosts that load VST plugins
  may work with AudioGridder's plugin; they are untested.
- The AudioGridder Linux plugin files come from AudioGridder's own 1.2.0 Linux
  release; whether your DAW loads them is up to that release.
- `send` needs the VM's second disk (`[vm] library_disk`, on by default).
  Every send makes a new folder under `L:\nap-vm-inbox`; delete old ones in
  Windows when you no longer need them (`C:\ProgramData\nap-vm\runs`, used by
  `open` and `send --run`, is cleaned after 7 days). One transfer holds at
  most 20000 files and paths of at most 200 characters.
- A first install downloads the virtio drivers, the virtual display driver,
  WinFsp and AudioGridder from their upstreams and builds two Rust programs.
- Booting Windows was never part of CI: there is no Windows ISO or licence
  there.
- Do not link or replace `nap-vm-state.json` (in the VM directory): install
  can replace a linked marker, and purge can stop if the marker is unreadable.
- Do not hard-link `owned.json` (in `~/.local/state/nap-vm`): uninstall can
  replace or remove the private manifest path while leaving other names for
  the old file intact.
- nap-vm's ownership checks identify a file by device and inode; if a file
  nap-vm created is deleted and the filesystem reuses its inode number for a
  new file at the same name before a purge, nap-vm cannot tell them apart.
  Another program running as you can race nap-vm inside its own private
  folders; that is outside what nap-vm defends against.

## Tested on

- Unit tests with fakes for QEMU/QMP, the window daemon, Hyprland tools,
  systemd and notifications; install/uninstall/idempotency/dry-run tests;
  the Windows check-and-start script run under PowerShell 7 on Linux (the
  Windows-only access-control step is skipped there); the README quickstart
  and undo above, run word for word in clean Arch, Fedora, Ubuntu and Debian
  containers (ARM64 so far; hosted x86_64 CI not run yet).
- Not tested: the whole path on real hardware, and the guest scripts on real
  Windows. The manual test procedure is [tests/INTEGRATION.md](tests/INTEGRATION.md).

## No script wanted?

[AGENT-BRIEFING.md](AGENT-BRIEFING.md) is a step-by-step briefing for a coding
agent (or a patient human): yabridge first, the VM only for plugins that need
it, with a check after every step.

## Credits and licence

MIT, Copyright (c) 2026 Not A Phase Audio. nap-vm was cut out of hyprwin <!-- brand-scan: allow (credits line) -->
(Copyright (c) 2026 Göktuğ Vatandaş, MIT), which began as a fork of
[WinPodX](https://github.com/kernalix7/winpodx) by Kim DaeHyun (MIT). Details,
and the upstream projects nap-vm downloads at install time (AudioGridder: MIT),
are in [NOTICE.md](NOTICE.md).
