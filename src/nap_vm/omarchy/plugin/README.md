# Windows (nap-vm) — Omarchy bar widget

Plugin id `nap-audio.nap-vm`. One bar icon plus a small panel; `nap-vm applet
install` links this directory into `~/.config/omarchy/plugins/`.

## Bar

| State | Icon |
| --- | --- |
| VM stopped | dimmed glyph |
| VM running | normal glyph |
| Windows presented | normal glyph + accent dot |

Click toggles the panel, middle-click refreshes. A nap-vm window opening or
closing re-reads the state at once; otherwise the icon polls once a minute.

## Panel

- Hero: `Stopped` / `Starting` / `N windows · agent X`, plus any last failure.
- Memory bar, as long as the VM maximum: what Windows uses (accent), the rest of
  what it gets (the balloon target), and the empty track the balloon holds.
  Below it: Windows uses / Windows gets / Host RSS (QEMU on the host), Windows
  CPU (of its vCPUs) and QEMU on host (of all host cores); hover for the scale.
  When an app's profile raises the target: "Windows gets 16 GB (AudioGridderServer)".
- Actions in one row: Start/Stop VM (`nap-vm vm start --no-wait` / `nap-vm
  off`). Stop first asks the open Windows apps to close (up to 15 s); while a
  save prompt is still up the VM keeps running and the panel shows "Windows has
  unsaved work in <apps>; answer the dialogs or use nap-vm off --force".
  Refresh (`nap-vm apps refresh && nap-vm menu sync`), and Menu
  (`omarchy-menu summon windows-apps`, only when the menu placement gives
  Windows Apps its own route).
- Running: guest apps, one row per app with its processes summed, largest
  first (top 8, then "N more"): CPU (and its host-core equivalent), working
  set, process and window count. Trailing controls (`RowControls.qml`): the
  window icon (only without a window) runs `nap-vm apps show <slug>`, the
  moon/cup toggles `keep_awake`, the RAM chip (`16 GB` or `base`) opens a
  stepper (base/4/8/12/16/24/32 GB up to the VM maximum), both via `nap-vm apps
  set <slug> key=value`; the stop icon runs `nap-vm agent stop <pid>...` for
  all of the app's processes.
- Profiles (only when there are any): apps with `ram_gb` or `keep_awake` set
  that are not running, collapsed into one line; open it to edit them before
  launch (`apps_known` in the state).

Keys: `j`/`k` move, `Enter` activates (on a Profiles row: opens the RAM
stepper), `a` toggles keep-awake and `m` opens the RAM stepper of the app under
the cursor (`h`/`l` pick, `Enter` applies, `Esc` cancels),
`r` refreshes, `Esc` closes.

State comes from two reads that never wait for each other: `nap-vm state
--json --quick` (~80 ms: VM, agent, windows, profiles) every 2 s while open,
and `nap-vm state --json` (the ~3 s guest probe: running apps, memory, CPU)
every 5 s while open. The
keep-awake toggle, the RAM stepper and stop show their result
at once and reconcile with the first read after the action. There is no app
list and no menu placement control — `nap-vm menu placement set` and the
Omarchy menu own those.
