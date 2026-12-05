import QtQuick
import qs.Ui

// Adapted from Omarchy's menu bar widget (the same ue900 glyph in the
// omarchy icon font). Toggling through `omarchy.menu` lets the registry
// route the call to whichever menu implementation is enabled, so this
// button keeps working if OmaRay is disabled.
BarWidget {
  id: root
  moduleName: "datbuiquoc035.omaray"

  implicitWidth: root.vertical ? root.barSize : button.implicitWidth
  implicitHeight: root.vertical ? button.implicitHeight : root.barSize

  BarIconButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    text: "\ue900"
    fontFamily: "omarchy"
    onPressed: function(pressedButton) {
      if (!root.bar) return
      if (pressedButton === Qt.RightButton) root.bar.run("xdg-terminal-exec")
      else if (!root.bar.shell || typeof root.bar.shell.toggle !== "function" || !root.bar.shell.toggle("omarchy.menu", JSON.stringify({ menu: "root" })))
        root.bar.run("omarchy-shell shell toggle omarchy.menu '{\"menu\":\"root\"}'")
    }
  }
}
