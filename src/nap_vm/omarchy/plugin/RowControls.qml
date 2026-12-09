import QtQuick
import qs.Commons
import qs.Ui
// One app's controls on a Running or Profiles row: Show (a running app without a window),
// keep-awake toggle and RAM chip. The chip opens a stepper (‹ 16 GB ›): the arrows (h/l) pick, the chip (Enter) applies.
Row {
  id: controls
  required property var panel
  property var app: ({})
  readonly property bool editing: panel.stepperApp !== null && panel.stepperApp.slug === app.slug
  readonly property int pending: panel.ramChoices[panel.stepperIndex] || 0
  function label(gb) { return gb ? gb + " GB" : "base" }
  visible: app.slug !== ""   // a process of no known app: nothing to set
  anchors.verticalCenter: parent ? parent.verticalCenter : undefined
  spacing: Style.space(2)

  PanelActionButton {
    // Profiles rows carry no window count: only a running, windowless app has something to show.
    visible: !controls.editing && controls.app.windows === 0; anchors.verticalCenter: parent.verticalCenter
    iconText: "󰖯"; tooltipText: "Show " + controls.app.name + "'s window"
    foreground: controls.panel.foreground; fontFamily: controls.panel.fontFamily; enabled: !controls.panel.busy
    onClicked: controls.panel.run(controls.panel.napVmCommand + " apps show " + controls.app.slug, "show", "Show " + controls.app.name)
  }
  PanelActionButton {
    visible: !controls.editing; anchors.verticalCenter: parent.verticalCenter
    iconText: controls.app.keep_awake ? "󰅶" : "󰖔"
    tooltipText: "Keep Windows awake while this app runs (a): " + (controls.app.keep_awake ? "on" : "off")
    foreground: controls.app.keep_awake ? Color.accent : controls.panel.dim; fontFamily: controls.panel.fontFamily
    enabled: !controls.panel.busy
    onClicked: controls.panel.toggleAwake(controls.app)
  }
  PanelActionButton {
    visible: controls.editing; anchors.verticalCenter: parent.verticalCenter
    iconText: "󰅁"; tooltipText: "Less (h)"; foreground: controls.panel.foreground; fontFamily: controls.panel.fontFamily
    onClicked: controls.panel.stepRam(-1)
  }
  Button {
    anchors.verticalCenter: parent.verticalCenter
    text: controls.label(controls.editing ? controls.pending : controls.app.ram_gb)
    tooltipText: controls.editing ? "Apply (Enter) · Esc cancels" : "Windows RAM while this app runs (m); base = the VM's default"
    selected: controls.editing; bordered: true; enabled: !controls.panel.busy
    fontSize: Style.font.caption; verticalPadding: Style.space(2)
    foreground: controls.panel.foreground; fontFamily: controls.panel.fontFamily
    onClicked: controls.editing ? controls.panel.setRam(controls.app, controls.pending) : controls.panel.openStepper(controls.app)
  }
  PanelActionButton {
    visible: controls.editing; anchors.verticalCenter: parent.verticalCenter
    iconText: "󰅂"; tooltipText: "More (l)"; foreground: controls.panel.foreground; fontFamily: controls.panel.fontFamily
    onClicked: controls.panel.stepRam(1)
  }
}
