# Agent briefing: Windows audio plugins on Omarchy

Hand this file to a coding agent (Claude Code, Codex, ...) on the machine that
should run the plugins, or follow it yourself. It sets up the yabridge route
first, because it needs no Windows licence, and the Windows VM only for the
plugins that need it. Every step ends with a check; do not go on while a check
fails.

> This briefing has not been run end to end by an agent on a clean machine
> yet. Treat every check as real: if one fails, stop and report it instead of
> working around it.

## Rules for the agent

1. Work as the normal user. Use `sudo` only for package installs, and say why
   before each one. Never run `curl ... | sh`.
2. Before changing anything, print what you will change and wait for a yes.
3. Never download Windows, a licence, a product key or a plugin installer from
   anywhere except where the user tells you. Never run a Windows installer on
   the Linux host: installers run in Wine (route A) or in the VM (route B).
4. Keep a log of every command and its result in `~/plugin-setup-log.md`.
5. If the user's distribution is not Arch/Omarchy, say so: the package names
   below are for Arch; find the equivalents and show them before installing.

## Step 0: what does the user have?

Ask, and write down the answers:

- Which DAW? (This briefing is written for Bitwig; others: say "untested".)
- Which Windows plugins, and how are they licensed? Plugins with
  hardware-bound or iLok-style licensing that Wine can't run go to route B
  (the VM). Everything else: try route A first. This is a rule of thumb, not
  a tested compatibility list; when a plugin fails in route A, move it to B.
- Is the user new to this? Then suggest route B for everything; it has fewer
  surprises.

Check: `uname -m` prints `x86_64`. (Both routes need an x86_64 machine.)

## Route A: yabridge (plugins that run in Wine)

1. Read the yabridge README (<https://github.com/robbert-vdh/yabridge>) and note
   which Wine version it currently recommends. Show the user.
2. Install Wine in that version and yabridge plus `yabridgectl`. On Arch both
   yabridge packages are in the AUR; ask the user which AUR helper they use, or
   use yabridge's release archive as its README describes.
   Check: `wine --version` and `yabridgectl --version` both answer.
3. Ask the user for each plugin's Windows installer (a file they downloaded
   from the vendor). Run it with Wine: `wine /path/to/installer.exe`.
   Check: the plugin's `.vst3` (or `.dll`) exists below `~/.wine/drive_c`.
4. Tell yabridge where the plugins are and sync:

   ```sh
   yabridgectl add "$HOME/.wine/drive_c/Program Files/Common Files/VST3"
   yabridgectl sync
   yabridgectl status
   ```

   Check: `yabridgectl status` lists the plugin as synced, without errors.
5. In the DAW, rescan plugins and load one.
   Check: the plugin's window opens and it passes audio. Ask the user to confirm.
6. If a plugin fails to load and yabridge's log shows `stack overflow`
   (exception `c00000fd`), one known cause is that Wine starts the plugin
   from a folder it cannot give a drive letter. The nap-audio
   `wine-plugin-cwd-fix` repository addresses exactly that; use it only if
   that error appears, and follow its README (install, `--check`, menu entry).
7. Anything else that fails in Wine: that plugin goes to route B.

## Route B: the Windows VM (for plugins Wine can't run)

Needs: an x86_64 machine with KVM, Omarchy (Hyprland), the user's own Windows
ISO and licence, and room for a second operating system (default: 4 cores,
8 GB RAM, a 128 GB sparse disk).

Before step 1, show the user the trust model and get their OK:
[README.md#what-windows-can-reach-trust-model](README.md#what-windows-can-reach-trust-model)
(what Windows can read, that programs started through nap-vm run elevated,
which Windows settings the first logon changes).

1. Check KVM: `ls -l /dev/kvm` exists and the user can read and write it.
   If not: virtualization (VT-x/AMD-V) is off in the firmware, or the user
   needs the `kvm` group. Tell the user; do not change groups yourself.
   nap-vm needs no libvirt, no libvirt group and no system service (it runs
   QEMU as the user). On a non-x86_64 machine nap-vm refuses its VM
   commands; stop route B there and tell the user.
2. Install nap-vm, dry-run first:

   ```sh
   git clone https://github.com/nap-audio/nap-vm.git && cd nap-vm
   ./install.sh --dry-run
   ./install.sh
   "$HOME/.local/bin/nap-vm" doctor
   ```

   Check: `doctor` lists nothing as `missing`. If it does, show the user the
   printed package command; with a yes, run
   `"$HOME/.local/bin/nap-vm" doctor --install-missing` (sudo, says why).
   The Rust Windows target is added with `rustup target add x86_64-pc-windows-gnu`.
3. Ask the user for the path to their Windows ISO. Show the plan, then install:

   ```sh
   "$HOME/.local/bin/nap-vm" install --iso /path/to/windows.iso --dry-run
   "$HOME/.local/bin/nap-vm" install --iso /path/to/windows.iso
   ```

   It asks which edition (the one the user's licence covers) and whether
   downloaded installers should be offered for install in the VM (default no).
   Check: `"$HOME/.local/bin/nap-vm" vm status` says `running`. Wait until the
   VM has switched itself off (`off`); this takes a while and Windows restarts
   a few times. `nap-vm setup` refuses with "still installing" until then, so
   running it early is safe (it changes nothing then). If it stops at a
   product-key screen, the user types the key in `nap-vm vm console`. If the VM
   stays on with a Notepad window, the first logon failed: show the user that
   text, then `nap-vm off` and `"$HOME/.local/bin/nap-vm" install --iso
   /path/to/windows.iso --retry`. Use `--retry` also after any interrupted
   install; it deletes only the files that install had recorded.
4. Integrate it:

   ```sh
   "$HOME/.local/bin/nap-vm" setup
   ```

   Check: every step prints `ok`, including `first-logon` and `guest` (the
   `L:` disk and the shared folder); Windows apps appear in the Omarchy menu;
   the Windows icon is in the bar. If `first-logon` fails, show the user the
   message; do not continue.
5. Install the user's VM plugins: for each installer the user gives you,
   `"$HOME/.local/bin/nap-vm" send --run /path/to/Setup.exe`. The
   installer window opens as a normal window; the user clicks through it and
   does the vendor's authorization (for example iLok License Manager or the
   vendor's own app) inside Windows. Only send installers the user trusts:
   they run with administrator rights in Windows.
6. AudioGridder: `setup` started the server's installer in Windows and
   installed the plugin files for Linux. Run `"$HOME/.local/bin/nap-vm" apps refresh` once the server's
   install has finished. In the DAW: rescan, put AudioGridder on a track, add
   the server `127.0.0.1`, choose the Windows plugin inside it.
   Check: the user hears the plugin. Ask them to confirm.

## Troubleshooting order

A plugin that runs in the VM: check the VM first (bar applet, `nap-vm vm
status`), then the AudioGridder server in Windows, then the plugin's server
address in the DAW. Any other plugin: check yabridge first (`yabridgectl
status`, the yabridge log). `nap-vm doctor` and `~/.local/state/nap-vm/log`
show what nap-vm did.

## Undo

- Route A: `yabridgectl rm` for each added folder and `yabridgectl sync --prune`;
  remove the packages with the package manager.
- Route B: `"$HOME/.local/bin/nap-vm" uninstall` (keeps the Windows VM),
  `"$HOME/.local/bin/nap-vm" uninstall --purge` (deletes it too, after the user
  types `delete-windows`).

## Report back

End with a short report for the user: which plugins work through which
route, every check that failed and what you did about it, and anything you
changed outside the user's home directory (packages installed).
