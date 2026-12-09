# Changelog

All notable changes; versions follow [Semantic Versioning](https://semver.org).

## 0.1.0 (unreleased)

Review round 2 (before any release):

- Everything sent or opened in Windows (and the AudioGridder server installer)
  is staged as exact bytes in a new folder, copied into a new folder in
  Windows and SHA-256-checked there before it runs; no existing file is reused.
- The download watcher asks about the staged copy (name, size, SHA-256).
- The shared folder is read-only to Windows by default.
- Host and agent authenticate each other (HMAC challenge-response, protocol 12);
  the agent accepts only QEMU's host address.
- First install: an explicit state machine (`nap-vm-state.json`); `setup`
  waits for the install, checks the first logon and prepares `L:` and the share.
- Windows security defaults kept (Defender, VBS); concessions in `[guest]`.
  virtio-win pinned; only the pinned IVSHMEM signer trusted.
- Downloads: HTTPS on every redirect, bounded, unique temp files.
- Uninstall removes only recorded files; `--purge` lists every path and asks
  separately for a library disk outside the VM directory.
- VM commands refuse to run on non-x86_64 hosts before changing anything.


- First version, cut out of a private VM project (credited in NOTICE.md) with a fresh history.
- `install.sh`/`uninstall.sh`: user-level install of the `nap-vm` command,
  ownership-safe with a SHA-256 record, dry-run.
- `nap-vm install --iso`: unattended Windows install from the user's ISO, any
  edition (listed and asked), no key unless `[vm] product_key_file` is set.
- `nap-vm setup`: window daemon, app discovery, Omarchy menu and launcher
  entries, bar applet, AudioGridder (pinned 1.2.0 downloads), opt-in download
  watcher, optional CLAP rack (release download, not available yet).
- `nap-vm open`, `send --run`, `doctor`, `uninstall [--purge]`; `--dry-run`
  on every command that changes something.
- Left out of the carried-over code: USB passthrough, Scream audio, CPU pinning,
  ssh, printers, URL handoff, adopting an existing VM, the library share.
