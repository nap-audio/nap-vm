import QtQuick
import Quickshell
import Quickshell.Hyprland
import Quickshell.Io
import qs.Commons
import qs.Ui
// Windows (nap-vm) bar widget: one icon, one panel over `nap-vm state --json`.
// The Omarchy menu stays the app list: no app rows here.
Panel {
  id: root
  moduleName: "nap-audio.nap-vm"
  ipcTarget: "nap-audio.nap-vm"
  manageIpc: false

  readonly property color foreground: bar ? bar.foreground : Color.foreground
  readonly property color urgent: bar ? bar.urgent : Color.urgent
  readonly property color dim: Qt.darker(foreground, 1.5)
  readonly property color faint: Qt.rgba(foreground.r, foreground.g, foreground.b, 0.3)
  readonly property string fontFamily: bar ? bar.fontFamily : Style.font.family
  readonly property string napVmCommand: String(setting("napVmCommand", "nap-vm") || "").trim() || "nap-vm"
  readonly property int procLimit: 8

  // Two reads that never wait for each other: `snapshot` is the fast one (`state --json --quick`,
  // ~80 ms: VM, agent, windows, profiles), `live` the guest probe (`state --json`, ~3 s: procs,
  // resources). A failed fast read keeps the last good one and sets lastError.
  property var snapshot: ({})
  property var live: ({})
  property bool loaded: false
  property string lastError: ""
  property string actionError: ""        // the last failed action's own message
  readonly property string errors: [lastError, actionError].filter(function(e) { return e !== "" }).join(" · ")
  property string pendingAction: ""      // key of the running action ("" idle)
  property string pendingLabel: ""
  property bool cursorActive: false
  property int cursorIndex: 0
  property bool profilesOpen: false
  property var stepperApp: null; property int stepperIndex: 0  // the app whose RAM stepper is open, its choice

  readonly property var vm: snapshot.vm || ({})
  readonly property var agent: snapshot.agent || ({})
  readonly property var res: vmRunning && live.resources || ({})
  // An app's profile comes from the fast read, so an edit shows on its Running row at once.
  readonly property var profileOf: {
    var m = {};
    (snapshot.apps_known || []).forEach(function(a) { m[a.slug] = a })
    return m
  }
  readonly property var procs: vmRunning && Array.isArray(live.procs) ? live.procs.map(function(p) {
    var a = profileOf[p.slug] || { ram_gb: 0, keep_awake: false }
    return p.slug ? Object.assign({}, p, { ram_gb: a.ram_gb, keep_awake: a.keep_awake }) : p
  }) : []
  readonly property var shownProcs: procs.slice(0, procLimit)
  readonly property var profiles: (snapshot.apps_known || []).filter(function(a) { return !procs.some(function(p) { return p.slug === a.slug }) })
  // Profile RAM choices up to the VM maximum; 0 = base ([vm] ram_gb).
  readonly property var ramChoices: [0, 4, 8, 12, 16, 24, 32].filter(function(g) { return g * 1024 <= (res.ram_max_mb || 32768) })
  // The running app whose profile sets the balloon target (window or keep_awake, ram_gb = the target).
  readonly property var ramDriver: procs.filter(function(p) { return (p.windows > 0 || p.keep_awake) && p.ram_gb > 0 && p.ram_gb === Math.round((res.ram_gets_mb || 0) / 1024) })[0] || null
  readonly property bool vmRunning: vm.running === true
  readonly property bool busy: actionProc.running
  readonly property bool showResources: vmRunning && known(res.ram_max_mb)
  readonly property int windowCount: Number((snapshot.session || {}).presenters) || 0
  // Only these placements give the menu a Windows Apps route to open.
  readonly property bool windowsMenuAvailable: snapshot.menu_placement === "windows-apps" || snapshot.menu_placement === "both"
  readonly property string heroStatus: {
    if (!loaded) return "Checking…"
    if (!vmRunning) return pendingAction === "vm" ? "Starting" : "Stopped"
    if (agent.ok !== true) return "Running · agent offline"
    return windowCount + (windowCount === 1 ? " window" : " windows") + (agent.version ? " · agent " + agent.version : "")
  }
  function gb(mb) { return (mb / 1024).toFixed(1) + " GB" }
  function known(v) { return v !== undefined && v !== null }
  function count(n, one, many) { return n + " " + (n === 1 ? one : many) }
  function share(mb) { return Math.min(1, (mb || 0) / (res.ram_max_mb || 1)) }

  // Memory and CPU at a glance; every figure carries its own label, the tooltip its scale.
  readonly property var stats: [
    { label: "Windows uses", swatch: Color.accent, value: known(res.ram_uses_mb) ? gb(res.ram_uses_mb) : "—", tip: "RAM in use inside Windows, without the pages the balloon holds" },
    { label: "Windows gets", swatch: root.faint, value: known(res.ram_gets_mb) ? gb(res.ram_gets_mb) + " / " + Math.round(res.ram_max_mb / 1024) : "—",
      tip: "Balloon target: what Windows may use now (app profiles raise it). The bar is the VM maximum; the empty rest is held by the balloon" },
    { label: "Host RSS", swatch: "", value: known(res.qemu_rss_mb) ? gb(res.qemu_rss_mb) : "—", tip: "QEMU's resident RAM on the host (anon + shared): what btop shows" },
    { label: "Windows CPU", swatch: "", value: known(res.cpu_pct) ? res.cpu_pct + "% of " + res.vcpus + " vCPU" : "paused", tip: "Share of the VM's vCPUs: 100% = all of them busy" },
    { label: "QEMU on host", swatch: "", value: known(res.qemu_cpu_pct) ? res.qemu_cpu_pct + "% of " + res.host_cores : "—", tip: "QEMU's share of all host cores (Windows plus emulation)" }
  ]

  readonly property var actions: [
    { key: "vm", icon: vmRunning ? "󰓛" : "󰐊", label: vmRunning ? "Stop VM" : "Start VM",
      enabled: loaded && !busy, tooltip: vmRunning ? "Shut Windows down (nap-vm off)" : "Boot the Windows VM" },
    { key: "apps", icon: "󰑐", label: "Refresh", enabled: !busy, tooltip: "Rediscover Windows apps and sync the Omarchy menu" }
  ].concat(windowsMenuAvailable
    ? [{ key: "menu", icon: "󰖳", label: "Menu", enabled: true, tooltip: "Open the Omarchy menu at Windows Apps" }] : [])

  // Cursor order: actions, process rows, the Profiles line and its rows.
  readonly property int procBase: actions.length
  readonly property int profileBase: procBase + shownProcs.length
  readonly property int profileEnd: profileBase + (profiles.length ? 1 + (profilesOpen ? profiles.length : 0) : 0)
  readonly property int lastIndex: profileEnd - 1

  function refresh() {
    fastPoll.poll()
    if (opened) slowPoll.poll()
  }
  // Tolerates noise before the object (a shell warning, a notice); null when there is none.
  function parse(raw) {
    var text = String(raw)
    try { var parsed = JSON.parse(text.substring(text.indexOf("{"))) } catch (e) { return null }
    return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : null
  }
  // Replaces a state property only when its content changed, so the rows keep hover and tooltips.
  function update(name, value) { if (JSON.stringify(value) !== JSON.stringify(root[name])) root[name] = value }
  function applyFast(raw) {
    var parsed = parse(raw)
    if (!parsed) { lastError = loaded ? "nap-vm state read failed" : "nap-vm unavailable"; return }
    delete parsed.daemon  // nap-vmd's raw state: its window rects churn, the panel reads none of it
    lastError = ""; loaded = true; update("snapshot", parsed)
    if (vmRunning && pendingAction === "vm") pendingAction = ""
  }
  function applySlow(raw) {
    var parsed = parse(raw)
    if (parsed) update("live", { procs: parsed.procs, resources: parsed.resources })
  }
  function run(command, key, label) {
    if (busy) return
    pendingAction = key; pendingLabel = label; actionError = ""
    actionProc.command = ["bash", "-lc", command]
    actionProc.running = true
  }
  // Shows an action's result before it is done: `reader` drops reads that started before the
  // action ended (they would undo the edit); the first read after it reconciles.
  function expect(reader, edit) { reader.acceptAfter = Infinity; edit() }
  function activate(index) {
    if (busy) return
    if (index >= profileBase && index < profileEnd) return index === profileBase ? (profilesOpen = !profilesOpen) : openStepper(target(index))
    var proc = shownProcs[index - procBase]
    if (index >= procBase && proc) {
      run(napVmCommand + " agent stop " + proc.processes.map(function(p) { return p.pid }).join(" "), "stop", "Stop " + proc.name)
      return expect(slowPoll, function() { live = Object.assign({}, live, { procs: live.procs.filter(function(p) { return p.name !== proc.name }) }) })
    }
    var action = actions[index]
    if (!action || !action.enabled) return
    if (action.key === "vm") run(napVmCommand + (vmRunning ? " off" : " vm start --no-wait"), "vm", action.label)
    else if (action.key === "apps") run(napVmCommand + " apps refresh && " + napVmCommand + " menu sync", "apps", "Refresh apps")
    else Quickshell.execDetached(["bash", "-lc", "omarchy-menu summon windows-apps"])
  }
  // The editable app at a cursor index: a known app's Running row or a Profiles row.
  function target(index) {
    var app = index < profileBase ? shownProcs[index - procBase] : profilesOpen && index < profileEnd ? profiles[index - profileBase - 1] : null
    return app && app.slug ? app : null
  }
  function setProfile(app, key, value, label) {
    if (!app || busy) return
    run(napVmCommand + " apps set " + app.slug + " " + key + "=" + value, "profile", label + " for " + app.name)
    expect(fastPoll, function() {
      var known = snapshot.apps_known || [], old = profileOf[app.slug]
      var entry = Object.assign({ slug: app.slug, name: app.name, ram_gb: 0, keep_awake: false }, old)
      entry[key] = value
      snapshot = Object.assign({}, snapshot, { apps_known: old ? known.map(function(a) { return a === old ? entry : a }) : known.concat([entry]) })
    })
  }
  function toggleAwake(app) { if (app) setProfile(app, "keep_awake", !app.keep_awake, "Keep awake") }
  function openStepper(app) { if (app) { stepperIndex = Math.max(0, ramChoices.indexOf(app.ram_gb)); stepperApp = app } }
  function stepRam(d) { stepperIndex = Math.max(0, Math.min(ramChoices.length - 1, stepperIndex + d)) }
  function setRam(app, value) { stepperApp = null; if (value !== app.ram_gb) setProfile(app, "ram_gb", value, "RAM") }
  function actionFinished(exitCode) {
    if (exitCode !== 0) {
      // The command's last words (the CLI reports on stderr), else the exit code.
      var out = (actionProc.stderr.text.trim() || actionProc.stdout.text.trim()).split("\n").pop().trim()
      // Exit 3: `nap-vm off` found windows open (save prompts) and kept the VM: its message is the answer.
      actionError = exitCode === 3 && out !== "" ? out.replace(/^off: /, "").substring(0, 200) : pendingLabel + " failed: " + (out !== "" ? out.substring(0, 200) : "exit " + exitCode)
    }
    pendingAction = ""; pendingLabel = ""
    var now = Date.now(), readers = [fastPoll, slowPoll]
    readers.forEach(function(r) { if (r.acceptAfter > now) r.acceptAfter = now })
    refresh()
  }
  function hover(index) { cursorActive = true; cursorIndex = index }
  function hasCursor(index) { return cursorActive && cursorIndex === index }

  implicitWidth: button.implicitWidth
  implicitHeight: button.implicitHeight
  onOpenedChanged: if (opened) {
    cursorActive = false; cursorIndex = 0; stepperApp = null
    fastPoll.poll()  // the probe's timer starts itself
    Qt.callLater(function() { keyCatcher.forceActiveFocus() })
  }
  Component.onCompleted: refresh()

  // One read at a time: a poll while it runs reruns it once at exit, so no refresh is lost.
  // A read that started before `acceptAfter` is dropped (an optimistic edit is pending).
  component Reader: Process {
    id: reader
    property string args: ""
    property double startedAt: 0
    property double acceptAfter: 0
    property bool again: false
    signal result(string text)
    function poll() {
      if (running) { again = true; return }
      command = ["bash", "-lc", root.napVmCommand + " " + args]
      startedAt = Date.now(); running = true
    }
    stdout: StdioCollector { waitForEnd: true; onStreamFinished: if (reader.startedAt >= reader.acceptAfter) reader.result(text) }
    onExited: if (again) { again = false; Qt.callLater(function() { reader.poll() }) }
  }
  Reader { id: fastPoll; args: "state --json --quick"; onResult: function(text) { root.applyFast(text) } }
  Reader { id: slowPoll; args: "state --json"; onResult: function(text) { root.applySlow(text) } }
  Process {
    id: actionProc
    stdout: StdioCollector { waitForEnd: true }
    stderr: StdioCollector { waitForEnd: true }
    onExited: function(exitCode) { root.actionFinished(exitCode) }
  }

  // Fast read every 2 s while open (VM, agent), every minute while closed (the bar icon;
  // window events below catch the common change); the guest probe every 5 s while open.
  Timer {
    interval: root.opened ? 2000 : 60000; running: true; repeat: true
    onTriggered: fastPoll.poll()
  }
  Timer { interval: 5000; running: root.opened && root.vmRunning; repeat: true; triggeredOnStart: true; onTriggered: slowPoll.poll() }
  // nap-vm windows are Hyprland windows: open/close re-reads at once, open or closed.
  Connections {
    target: Hyprland
    function onRawEvent(event) {
      // openwindow>>ADDRESS,WORKSPACE,CLASS,TITLE; closewindow>>ADDRESS (any window: only with ours up)
      if ((event.name === "openwindow" && /^[^,]*,[^,]*,nap-vm\./.test(String(event.data)))
          || (event.name === "closewindow" && root.windowCount > 0)) fastPoll.poll()
    }
  }

  IpcHandler {  // brand-scan: allow (Quickshell type name, not a brand)
    target: root.ipcTarget
    function open(): void { root.open() }
    function close(): void { root.close() }
    function toggle(): void { root.toggle() }
    function refresh(): string { root.refresh(); return "ok" }
    function status(): string { return root.heroStatus }
  }

  BarIconButton {
    id: button
    anchors.fill: parent; bar: root.bar; text: "󰖳"
    foreground: root.vmRunning ? root.barForeground : root.dim
    tooltipText: root.loaded ? "Windows · " + root.heroStatus : "Windows"
    onPressed: function(buttonCode) { if (buttonCode === Qt.MiddleButton) root.refresh(); else root.toggle() }
    // Accent dot while Windows is on screen.
    Rectangle {
      visible: root.windowCount > 0; width: Style.space(4); height: width; radius: width / 2; color: Color.accent
      anchors { right: parent.right; top: parent.top; margins: Style.space(1) }
    }
  }

  KeyboardPanel {
    id: panel
    anchorItem: button; owner: root; bar: root.bar; open: root.opened; focusTarget: keyCatcher
    contentWidth: panel.fittedContentWidth(Style.space(320))
    contentHeight: panel.fittedContentHeight(column.implicitHeight)
    PanelKeyCatcher {
      id: keyCatcher
      anchors.fill: parent
      onMoveRequested: function(dx, dy) {
        if (root.stepperApp) root.stepRam(dx)
        if (dy !== 0) { root.stepperApp = null; root.hover(Math.max(0, Math.min(root.lastIndex, root.cursorIndex + dy))) }
      }
      onActivateRequested: root.stepperApp ? root.setRam(root.stepperApp, root.ramChoices[root.stepperIndex]) : root.activate(root.cursorIndex)
      onCloseRequested: root.stepperApp ? root.stepperApp = null : root.close()
      onTextKey: function(t) {
        if (t === "r" || t === "R") root.refresh()
        else if (t === "a" || t === "A") root.toggleAwake(root.target(root.cursorIndex))
        else if (t === "m" || t === "M") root.openStepper(root.target(root.cursorIndex))
      }
      Column {
        id: column
        anchors.fill: parent; spacing: Style.space(12)
        PanelHero {
          title: "Windows"; meta: root.heroStatus; foreground: root.foreground; fontFamily: root.fontFamily
          iconComponent: Component {
            Text { text: "󰖳"; color: root.vmRunning ? root.foreground : root.dim; font.family: root.fontFamily; font.pixelSize: Style.font.display }
          }
        }
        Caption { visible: root.errors !== ""; width: parent.width; text: root.errors; color: root.urgent; wrapMode: Text.WordWrap }

        // Memory bar, VM maximum long: in use | rest of what Windows gets | held by the balloon (track).
        Item {
          visible: root.showResources
          width: parent.width; height: Style.space(6)
          Rectangle { anchors.fill: parent; radius: height / 2; color: Qt.rgba(root.foreground.r, root.foreground.g, root.foreground.b, 0.08) }
          Rectangle { height: parent.height; radius: height / 2; color: root.faint; width: parent.width * root.share(root.res.ram_gets_mb) }
          Rectangle { height: parent.height; radius: height / 2; color: Color.accent; width: parent.width * root.share(root.res.ram_uses_mb) }
        }
        Caption { visible: root.ramDriver !== null; width: parent.width; elide: Text.ElideRight
                  text: root.ramDriver ? "Windows gets " + root.ramDriver.ram_gb + " GB (" + root.ramDriver.name + ")" : "" }

        Grid {
          id: statGrid
          visible: root.showResources; width: parent.width; columns: 3; rowSpacing: Style.space(6)
          Repeater {
            model: root.stats
            Column {
              required property var modelData
              width: statGrid.width / 3
              HoverHandler { id: statHover }
              PanelToolTip { visible: statHover.hovered; text: modelData.tip; fontFamily: root.fontFamily }
              Row {
                spacing: Style.space(4)
                Rectangle { visible: modelData.swatch !== ""; color: modelData.swatch || "transparent"; width: Style.space(6); height: width; radius: 1; anchors.verticalCenter: parent.verticalCenter }
                Caption { text: modelData.label }
              }
              Text { text: modelData.value; color: root.foreground; font.family: root.fontFamily; font.pixelSize: Style.font.bodySmall }
            }
          }
        }

        Row {
          id: actionRow
          width: parent.width; spacing: Style.space(6)
          Repeater {
            model: root.actions
            Button {
              required property var modelData
              required property int index
              width: (actionRow.width - actionRow.spacing * (root.actions.length - 1)) / root.actions.length
              iconText: modelData.icon; text: modelData.label; tooltipText: modelData.tooltip
              iconSpinning: modelData.key === "apps" && root.pendingAction === "apps"
              fontSize: Style.font.bodySmall; iconSize: Style.font.body; verticalPadding: Style.space(4)
              foreground: root.foreground; fontFamily: root.fontFamily; bordered: true
              enabled: modelData.enabled; hasCursor: root.hasCursor(index)
              onClicked: root.activate(index)
              onHovered: function(h) { if (h) root.hover(index) }
            }
          }
        }
        Section {
          visible: root.procs.length > 0; title: "RUNNING"
          hint: root.procs.length > root.procLimit ? (root.procs.length - root.procLimit) + " more" : ""
          Repeater {
            model: root.shownProcs
            ListRow {
              required property var modelData
              required property int index
              cursorAt: root.procBase + index
              title: modelData.name; tooltip: "CPU: share of the VM's " + (root.res.vcpus || "?") + " vCPUs · RAM: working set, summed over its processes"
              detail: modelData.cpu_pct + "% CPU" + (root.res.vcpus ? " (" + (modelData.cpu_pct / 100 * root.res.vcpus).toFixed(1) + " cores)" : "") + " · " + modelData.ram_mb + " MB"
                + "\n" + root.count(modelData.processes.length, "process", "processes") + " · " + (modelData.windows > 0 ? root.count(modelData.windows, "window", "windows") : "no window")
              RowControls { panel: root; app: modelData }
              PanelActionButton {
                anchors.verticalCenter: parent.verticalCenter
                iconText: "󰓛"; tooltipText: "Stop " + modelData.name + " (" + root.count(modelData.processes.length, "process", "processes") + ")"
                foreground: root.foreground; hoverColor: root.urgent; fontFamily: root.fontFamily; enabled: !root.busy
                onClicked: root.activate(root.procBase + index)
              }
            }
          }
        }
        // Apps with a profile that are not running, e.g. an app's RAM set before launching it.
        Section {
          visible: root.profiles.length > 0; title: "PROFILES"
          ListRow {
            cursorAt: root.profileBase
            title: root.profiles.map(function(p) { return p.name }).join(", ")
            detail: root.count(root.profiles.length, "app", "apps") + " not running"; tooltip: root.profilesOpen ? "Hide" : "Show to set RAM and keep-awake before launch"
            PanelActionButton { iconText: root.profilesOpen ? "󰅃" : "󰅀"; foreground: root.dim; fontFamily: root.fontFamily; onClicked: root.activate(root.profileBase) }
          }
          Repeater {
            model: root.profilesOpen ? root.profiles : []
            ListRow {
              required property var modelData
              required property int index
              cursorAt: root.profileBase + 1 + index
              title: modelData.name; detail: "not running"; tooltip: "Applies the next time it runs"
              RowControls { panel: root; app: modelData }
            }
          }
        }
      }
    }
  }


  component Caption: Text { color: root.dim; font.family: root.fontFamily; font.pixelSize: Style.font.caption; textFormat: Text.PlainText }

  // Separator, section header, the rows, a muted one-line hint.
  component Section: Column {
    id: section
    property string title: ""; property string hint: ""
    default property alias rows: rowColumn.data
    width: parent ? parent.width : 0
    spacing: Style.space(4)
    PanelSeparator { foreground: root.foreground }
    PanelSectionHeader { text: section.title; foreground: root.foreground; fontFamily: root.fontFamily }
    Column { id: rowColumn; width: parent.width; spacing: Style.space(2) }
    Caption { visible: section.hint !== ""; text: section.hint }
  }

  // Two-line row (title elided from the right, muted detail) with trailing
  // controls, after the first-party DeviceRow; the Profiles line's click opens it.
  component ListRow: CursorSurface {
    id: row
    property int cursorAt: 0
    property string title: ""; property string detail: ""; property string tooltip: ""
    default property alias trailing: trailingRow.data
    width: parent ? parent.width : 0
    implicitHeight: Math.max(info.implicitHeight, trailingRow.implicitHeight) + Style.space(8)
    hasCursor: root.hasCursor(cursorAt)
    foreground: root.foreground
    MouseArea {
      id: rowMouse
      anchors.fill: parent; hoverEnabled: true
      cursorShape: row.cursorAt === root.profileBase ? Qt.PointingHandCursor : Qt.ArrowCursor
      onContainsMouseChanged: if (containsMouse) root.hover(row.cursorAt)
      onClicked: if (row.cursorAt === root.profileBase) root.activate(row.cursorAt)
    }
    PanelToolTip { visible: rowMouse.containsMouse && row.tooltip !== ""; text: row.tooltip; fontFamily: root.fontFamily }
    Column {
      id: info
      anchors { left: parent.left; leftMargin: Style.space(8); right: trailingRow.left; rightMargin: Style.space(8); verticalCenter: parent.verticalCenter }
      spacing: Style.space(1)
      Text { width: parent.width; text: row.title; elide: Text.ElideRight; color: root.foreground; font.family: root.fontFamily; font.pixelSize: Style.font.body; textFormat: Text.PlainText }
      Caption { width: parent.width; text: row.detail; elide: Text.ElideRight; wrapMode: Text.Wrap; maximumLineCount: 2 }
    }
    Row { id: trailingRow; spacing: Style.space(8); anchors { right: parent.right; rightMargin: Style.space(6); verticalCenter: parent.verticalCenter } }
  }
}
