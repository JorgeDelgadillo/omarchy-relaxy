import QtQuick
import qs.Commons
import qs.Commons as Commons
import qs.Ui

BarWidget {
  id: root
  moduleName: "jdelgadillo.relaxy"

  function injectPanel() {
    const panel = panelLoader.item;
    if (!panel) return;
    if ("bar" in panel) panel.bar = root.bar;
    if ("anchorItem" in panel) panel.anchorItem = button;
    if ("hostWidget" in panel) panel.hostWidget = root;
    if ("service" in panel && root.bar && root.bar.shell && typeof root.bar.shell.serviceFor === "function") {
      panel.service = root.bar.shell.serviceFor(root.moduleName);
    }
  }

  readonly property bool opened: panelLoader.item ? panelLoader.item.opened === true : false

  function open() {
    root.injectPanel();
    if (panelLoader.item) panelLoader.item.open();
  }

  function close() {
    if (panelLoader.item) panelLoader.item.close();
  }

  function toggle() {
    if (root.opened) root.close();
    else root.open();
  }

  function closeForPopoutSwitch() {
    root.close();
  }

  readonly property bool popoutSwitchClosing: false

  visible: true
  implicitWidth: root.vertical ? root.barSize : button.implicitWidth
  implicitHeight: root.vertical ? button.implicitHeight : root.barSize

  Loader {
    id: panelLoader
    active: true
    source: Qt.resolvedUrl("ui/Panel.qml")
    visible: false
    onLoaded: {
      root.injectPanel();
      Qt.callLater(root.injectPanel);
    }
  }

  BarIconButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    foreground: root.bar ? root.bar.barForeground : Commons.Color.foreground
    text: panelLoader.item ? panelLoader.item.barGlyph : "󰝚"
    slotSize: Style.bar.statusSlot
    tooltipText: panelLoader.item ? panelLoader.item.tooltipText : "Relaxy"

    onPressed: function(buttonCode) {
      if (buttonCode === Qt.RightButton) root.toggle();
      else if (buttonCode === Qt.MiddleButton) {
        if (panelLoader.item) panelLoader.item.sendAction("toggle-playing", {});
      } else root.toggle();
    }
  }

  onBarChanged: injectPanel()
}
