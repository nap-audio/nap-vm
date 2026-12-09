# Integration test on real hardware

CI and the container runs cannot boot Windows. This is the procedure for the
first real run, by a person or an agent, on an x86_64 Omarchy machine with
Bitwig. Record the result in `TESTING.md` (date, commit, machine, real output,
pass/fail per step). Do not copy expected output into it: only what the
machine printed.

Time: about two hours, most of it the Windows install. Needs a Windows ISO
and a licence you own, about 150 GB free disk and 16 GB RAM or more.

## 0. Preconditions

| # | Do | Expected |
|---|----|----------|
| 0.1 | `uname -m; ls -l /dev/kvm` | `x86_64`; `/dev/kvm` readable and writable by you |
| 0.2 | `hyprctl version` and `omarchy-shell shell listPlugins` | both answer |
| 0.3 | Note the commit: `git -C nap-vm log -1 --oneline` | goes into TESTING.md |
| 0.4 | Save a listing of your home's config dirs: `find ~/.config ~/.local -maxdepth 3 > /tmp/before.txt` | for step 9 |

## 1. Install the command

| # | Do | Expected |
|---|----|----------|
| 1.1 | `./install.sh --dry-run` | `would create ...` lines, nothing written (`ls ~/.local/bin/nap-vm` fails) |
| 1.2 | `./install.sh` | `Installed nap-vm to ~/.local/bin/nap-vm` |
| 1.3 | `./install.sh` again | `nothing changed` |
| 1.4 | `~/.local/bin/nap-vm doctor` | every `install`/`setup` line `ok`, or a package command to run; exit 0 once fixed |

## 2. Install Windows

| # | Do | Expected |
|---|----|----------|
| 2.1 | `nap-vm install --iso <ISO> --dry-run` | plan with your ISO path and a full QEMU command line; no `~/.local/share/nap-vm/vm` afterwards |
| 2.2 | `nap-vm install --iso <ISO>` | asks for the edition if the ISO has several, asks about auto-install (answer **yes** for step 6), prints "Windows is installing" |
| 2.3 | `nap-vm vm console`, connect a VNC viewer as printed | Windows Setup runs without questions (a product-key screen is acceptable on retail ISOs: note it) |
| 2.4 | while it installs: `nap-vm setup` | refuses: "Windows is still installing"; exit 1; nothing changed |
| 2.5 | wait; `nap-vm vm status` | finally `off` (the first logon ran and the VM shut itself down); note the time it took |
| 2.6 | `cat <VM dir>/nap-vm-state.json` | `"phase": "installing"` with an `install_pid` |

## 3. Integrate

| # | Do | Expected |
|---|----|----------|
| 3.1 | `nap-vm setup --dry-run` | list of files and commands; nothing changes |
| 3.2 | `nap-vm setup` | `[n/n] ... ok` for preflight, start, wait-agent, first-logon, guest, discover, menu, applet; AudioGridder server installer window appears as a Hyprland window; `nap-vm-state.json` ends at `"phase": "ready"` |
| 3.2a | In Windows (console or `nap-vm open cmd`): `dir L:\` and `dir N:\` | both drives exist; creating a file on `N:` fails (read-only share) |
| 3.2b | In Windows: `Get-MpComputerStatus` (PowerShell) | `RealTimeProtectionEnabled : True`; `Get-MpPreference` lists no exclusions (default `[guest]`) |
| 3.2c | In Windows: `Get-ChildItem Cert:\LocalMachine\TrustedPublisher` | only the Red Hat, Inc. certificate with thumbprint `66ED6843…2B4E` added; nothing new in `Root` |
| 3.2d | In Windows: `netsh advfirewall firewall show rule name=nap-vm-agent` | `RemoteIP: 10.0.2.2/32` |
| 3.2e | In Windows (elevated PowerShell): `icacls C:\OEM`, `icacls C:\ProgramData\nap-vm\runs` | `C:\OEM`: only SYSTEM and Administrators; `runs`: SYSTEM/Administrators full, Users read |
| 3.2f | On Linux: `ls -ld ~/nap-vm/share`; in Windows `dir N:\` | the folder exists (made by nap-vm); Windows sees it; your Downloads are not visible |
| 3.2g | Interrupt a second test install: `nap-vm install --iso <ISO> --dir /tmp/vm2`, Ctrl-C while it builds the media; then `nap-vm setup` with `[vm] dir = "/tmp/vm2"` | setup refuses: "interrupted … --retry", nothing else changed; `nap-vm install --iso <ISO> --dir /tmp/vm2 --retry` starts over |
| 3.2h | After `send --run` of an installer: in Windows, while it runs, try to overwrite the copy in `C:\ProgramData\nap-vm\runs\<id>` as the normal (non-elevated) user | access denied |
| 3.2i | Copy a small free installer to `~/nap-vm/share/R&D Setup (1).exe`; `nap-vm send --run` it | it starts as itself (Task Manager: the .exe from `C:\ProgramData\nap-vm\runs\<id>`, no `cmd.exe` parent); nothing else runs |
| 3.2j | `nap-vm send --run` a small free `.msi` | `msiexec.exe` starts with `/i "C:\ProgramData\nap-vm\runs\<id>\….msi"` (Process Explorer command line); the installer UI appears |
| 3.2k | `echo @echo hi > /tmp/x.bat; nap-vm send --run /tmp/x.bat` | refused with "only starts .exe and .msi", nothing copied to Windows |
| 3.2l | Second test VM: `nap-vm install --iso <ISO> --dir /tmp/vm3`, Ctrl-C; `mv /tmp/vm3/data.img /tmp/keep.img; cp /tmp/keep.img /tmp/vm3/data.img`; `nap-vm install --iso <ISO> --dir /tmp/vm3 --retry` | retry stops and lists `data.img` as not provably nap-vm's; the copy is untouched |
| 3.2m | Test VM with `[vm] tpm = true`: after the install, `ls -la <VM dir>/tpm`; then `nap-vm uninstall --purge --dry-run` | `tpm/` holds swtpm's state (`tpm2-00.permall`); the purge list shows `tpm` with its size |
| 3.2n | Put a file `windows.tpm` (any content) into the VM directory; `nap-vm uninstall --purge`, type `delete-windows` | `windows.tpm` is listed under "not proven to be nap-vm's" and still there afterwards |
| 3.2o | Copy any file to `<VM dir>/tpm/manual-backup.bin`; `nap-vm uninstall --purge`, type `delete-windows` | the list names each swtpm file in `tpm/` it deletes; `manual-backup.bin` is under "not proven to be nap-vm's" and stays, with the `tpm` folder |
| 3.3 | Omarchy menu (Super+Space) | Windows apps listed (e.g. Notepad) |
| 3.4 | `nap-vm open notepad` | Notepad opens as a normal Hyprland window; tiling, focus and copy/paste work |
| 3.5 | Bar | Windows icon; panel shows VM running, memory, CPU |
| 3.6 | `nap-vm setup` again | nothing `created`; no shell restart |

## 4. A plugin through AudioGridder

| # | Do | Expected |
|---|----|----------|
| 4.1 | After the server install finished: `nap-vm apps refresh` | `audiogridderserver: keep_awake=true` |
| 4.2 | Install one free Windows plugin in the VM: `nap-vm send --run ~/Downloads/<installer>.exe` | the installer opens as a window; plugin installs |
| 4.3 | Start the AudioGridder server (`nap-vm open audiogridderserver`), let it scan | server lists the plugin |
| 4.4 | Bitwig: rescan, add AudioGridder (from `~/.vst/nap-vm-audiogridder`) to a track, server `127.0.0.1`, pick the plugin | **the plugin is audible**; note any dropouts |

## 5. Pause and resume

| # | Do | Expected |
|---|----|----------|
| 5.1 | Close all Windows windows, wait 1 minute | `nap-vm vm status`: `paused` (unless the AudioGridder server is running) |
| 5.2 | `nap-vm open notepad` | VM resumes, Notepad opens |

## 6. Auto-install of a download

| # | Do | Expected |
|---|----|----------|
| 6.0 | Set `[auto_install] watch_dir = "~/Downloads"`, `nap-vm setup`, `nap-vm doctor` | doctor prints "note: the download watcher watches …/Downloads" |
| 6.1 | Download a small free `.exe` installer with the browser into ~/Downloads | a notification "Install X in Windows?" with Install / Not now |
| 6.2 | Click *Install* | it runs **in the VM** (window appears) from `L:\nap-vm-inbox\<id>\`; nothing runs on Linux (`ps` shows no Wine/installer process on the host); the notification showed size and SHA-256 |
| 6.2a | Download another installer; while the question is open, overwrite the file in Downloads with a different `.exe`; click *Install* | the **first** file is what runs (its SHA-256 as shown) |
| 6.3 | Download a second one, click *Not now* | nothing runs; no second question for that file |

## 7. Stop

| # | Do | Expected |
|---|----|----------|
| 7.1 | Leave an unsaved Notepad document open, `nap-vm off` | refuses, exit 3, names Notepad |
| 7.2 | Close it, `nap-vm off` | "Windows is off." |

## 8. Ownership

| # | Do | Expected |
|---|----|----------|
| 8.1 | Add a line to `~/.local/share/applications/nap-vm-notepad.desktop` | — |
| 8.2 | `nap-vm menu sync` | that file `skipped: changed since nap-vm wrote it` |

## 9. Uninstall

| # | Do | Expected |
|---|----|----------|
| 9.1 | `nap-vm uninstall --dry-run` | list of what would go; VM kept |
| 9.2 | `nap-vm uninstall` (answer **no** to the config question) | units stopped; entries, applet, daemon, plugin files gone; the edited entry from 8.1 listed as left; `~/.local/bin/nap-vm` gone; "kept your Windows VM" |
| 9.3 | `find ~/.config ~/.local -maxdepth 3 > /tmp/after.txt; diff /tmp/before.txt /tmp/after.txt` | only `~/.config/nap-vm`, the VM directory and the edited entry differ |
| 9.4 | Omarchy menu and bar | no Windows entries, no Windows icon (after `omarchy-restart-shell` if needed) |
| 9.5 | Reinstall (`./install.sh`), then `nap-vm uninstall --purge`, type `delete-windows` | VM directory gone |

## What counts as a pass

Steps 1–4, 6, 9 pass with real output. Note every deviation, even small
ones. Until such a run exists, the README keeps its "not tested end-to-end"
status line.
