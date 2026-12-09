# Credits and third-party notices

nap-vm is MIT-licensed, Copyright (c) 2026 Not A Phase Audio (see `LICENSE`).

## Carried-over code: hyprwin (MIT)

nap-vm was cut out of hyprwin, a private project that runs Windows apps as
Hyprland windows (Copyright (c) 2026 Göktuğ Vatandaş, MIT). Only the parts this
job needs were carried over, renamed and adapted, with a fresh history:

- `src/nap_vm/`: the VM (`vm/`), the window-daemon client (`daemon.py`), app
  discovery (`guest/`), launcher entries (`desktop/`), the Omarchy menu, applet
  and setup (`omarchy/`), display and config handling;
- `crates/nap-vmd`, `crates/nap-vm-agent`, `crates/nap-vm-proto`: the Wayland
  window daemon, the guest agent and their protocol (USB passthrough removed);
- `guest/`: the first-logon payload and the app discovery script;
- the bar applet (`src/nap_vm/omarchy/plugin/`, USB section removed).

New in nap-vm: `install.sh`/`uninstall.sh`, the ownership manifest
(`owned.py`), dry-run (`fx.py`), `deps.py` (doctor), `audiogridder.py`,
`watch.py`, `rack.py`, `uninstall.py`, `units.py`, the CLI and the tests for them.

## Ported source: WinPodX (MIT)

Copyright (c) 2026 Kim DaeHyun (<kernalix7@kodenet.io>).
<https://github.com/kernalix7/winpodx>

Files ported from WinPodX (via hyprwin) are listed with their upstream path in
`upstream/PROVENANCE.toml`. The guest payload under `guest/oem/` and
`guest/scripts/discover_apps.ps1` also derive from WinPodX.

## Downloaded at install time, never bundled

Each is fetched from its upstream over HTTPS (also on every redirect), with a
size limit, and checked against a SHA-256 pinned in the source.

- **virtio-win drivers** 0.1.302 (Red Hat), <https://github.com/virtio-win/virtio-win-pkg-scripts>
- **IVSHMEM driver**, virtio-win prewhql 0.1-161 (Red Hat), as documented by
  Looking Glass, <https://looking-glass.io>
- **MttVDD virtual display**, Virtual Display Driver (MIT),
  <https://github.com/VirtualDrivers/Virtual-Display-Driver>
- **WinFsp** (GPLv3 with FLOSS exception), <https://github.com/winfsp/winfsp>
- **AudioGridder** 1.2.0 (MIT), <https://github.com/apohl79/audiogridder>

## Thanks

- **Dockur Windows** (<https://github.com/dockur/windows>): the QEMU device layout
  the VM definition follows.
- **Looking Glass**: the shared-memory (IVSHMEM) path between guest and host.
- **Omarchy** (<https://omarchy.org>): the desktop nap-vm integrates into.

## Runtime dependencies (not bundled)

QEMU, OVMF, virtiofsd, xorriso, 7-Zip, wimlib, a Rust toolchain with the
x86_64-pc-windows-gnu target and MinGW-w64, and the Hyprland/Omarchy desktop.
