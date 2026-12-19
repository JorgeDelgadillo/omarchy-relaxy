import QtQuick
import QtQuick.Controls as QQC2
import QtQuick.Dialogs
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui
import "Catalog.js" as Catalog
import "CommandQueue.js" as CommandQueue

Item {
  id: root

  property var bar: null
  property var anchorItem: null
  property var hostWidget: null
  property var service: null
  property bool opened: false
  property var mixerState: Catalog.defaultState()
  property var pendingVolumes: ({})
  property var pendingMasterVolume: null
  property var commandQueue: null
  property var activeRequest: null
  property var activeResponse: null
  property bool commandExitHandled: false
  property var editorSubmission: CommandQueue.createEditorSubmission()
  property string editorRequestId: ""
  property string editorErrorText: ""
  property var commandError: null
  property string editorMode: ""
  property string editorId: ""
  property string confirmAction: ""
  property var confirmPayload: ({})
  property var lastError: null
  property var stateRecovery: null
  property var stateSaveError: null
  property bool stateReadErrorLogged: false

  readonly property color panelForeground: Commons.Color.popups.text
  readonly property string panelFontFamily: root.bar && root.bar.fontFamily ? root.bar.fontFamily : Style.font.family
  readonly property string pluginDirectory: localPath(Qt.resolvedUrl(".."))
  readonly property string backendPath: pluginDirectory + "/backend/relaxy.py"
  readonly property string stateDirectory: Quickshell.env("XDG_STATE_HOME") || (Quickshell.env("HOME") + "/.local/state")
  readonly property string statePath: stateDirectory + "/relaxy/state.json"
  // Mirrors the backend socket fallback: $XDG_RUNTIME_DIR when set, otherwise
  // a per-user directory under $TMPDIR that the backend creates and verifies
  // as 0700 before binding the 0600 socket inside it.
  readonly property string runtimeDirectory: Quickshell.env("XDG_RUNTIME_DIR") || ((Quickshell.env("TMPDIR") || "/tmp") + "/relaxy-" + (Quickshell.env("USER") || "user"))
  readonly property string socketPath: runtimeDirectory + "/relaxy-" + (Quickshell.env("USER") || "user") + ".sock"
  readonly property string statusPath: runtimeDirectory + "/relaxy-" + (Quickshell.env("USER") || "user") + ".status.json"
  readonly property var preset: Catalog.activePreset(root.mixerState)
  readonly property string barGlyph: root.mixerState.playing ? "󰏤" : "󰐊"
  readonly property string tooltipText: "Relaxy · " + (root.mixerState.playing ? "Playing" : "Paused")
  readonly property string errorText: {
    if (!root.lastError) return "";
    const prefix = root.lastError.soundId ? root.soundTitle(root.lastError.soundId) + ": " : "";
    return "⚠ " + prefix + root.lastError.message;
  }
  readonly property string recoveryText: {
    if (!root.service) return "";
    if (root.service.recoveryState === "connecting" || root.service.recoveryState === "starting") {
      return "Relaxy is connecting to its sound backend…";
    }
    if (root.service.recoveryState === "restarting") {
      return "The sound backend stopped unexpectedly. Retrying in "
        + Math.ceil(Number(root.service.retryDelayMs || 0) / 1000) + "s (attempt "
        + root.service.retryAttempt + " of " + root.service.retryLimit + ").";
    }
    if (root.service.recoveryState === "unavailable") {
      return "The sound backend is unavailable after " + root.service.retryAttempt
        + " retries. Retry it or check the Omarchy shell logs.";
    }
    return "";
  }
  readonly property string stateRecoveryText: root.stateRecovery && root.stateRecovery.message
    ? String(root.stateRecovery.message) : "";
  readonly property string stateSaveErrorText: root.stateSaveError && root.stateSaveError.message
    ? "Saved settings were not changed: " + String(root.stateSaveError.message) : "";

  function soundTitle(soundId) {
    for (let groupIndex = 0; groupIndex < Catalog.groups.length; groupIndex += 1) {
      const sounds = Catalog.groups[groupIndex].sounds;
      for (let soundIndex = 0; soundIndex < sounds.length; soundIndex += 1) {
        if (sounds[soundIndex].id === soundId) return sounds[soundIndex].title;
      }
    }
    const customSounds = root.mixerState.customSounds || [];
    for (let customIndex = 0; customIndex < customSounds.length; customIndex += 1) {
      if (customSounds[customIndex].id === soundId) return customSounds[customIndex].name;
    }
    return soundId;
  }

  function localPath(url) {
    return decodeURIComponent(String(url).replace(/^file:\/\//, ""));
  }

  function open() {
    root.opened = true;
    stateFile.reload();
    statusFile.reload();
  }

  function close() {
    root.opened = false;
  }

  function toggle() {
    if (root.opened) root.close();
    else root.open();
  }

  function sendAction(action, payload, options) {
    if (!root.commandQueue) {
      root.commandQueue = CommandQueue.create(
        function(request) { root.startCommand(request); },
        function(request, response) { root.finishCommand(request, response); },
      );
    }
    return root.commandQueue.enqueue(action, payload, options);
  }

  function startCommand(request) {
    root.activeRequest = request;
    root.activeResponse = null;
    root.commandExitHandled = false;
    commandProcess.command = ["python3", "-B", root.backendPath, "--command", JSON.stringify(request), "--socket", root.socketPath];
    commandProcess.running = true;
  }

  function completeActiveCommand(exitCode) {
    let response = root.activeResponse;
    const request = root.activeRequest;
    root.activeRequest = null;
    root.activeResponse = null;
    if (request) {
      const failure = CommandQueue.failureMessage(response, exitCode, request.id);
      if (failure) response = {
        id: request.id,
        ok: false,
        error: failure,
        state: response && response.state ? response.state : null,
      };
      if (root.commandQueue) root.commandQueue.complete(request.id, response);
    }
    stateFile.reload();
  }

  function finishCommand(request, response) {
    const failure = CommandQueue.failureMessage(response, 0, request.id);
    if (response && response.state) {
      root.mixerState = response.state;
      root.reconcilePendingVolumes();
    }
    if (failure) {
      root.commandError = { action: request.action, message: failure };
      if (root.editorRequestId === request.id) {
        root.editorSubmission.settle(request.id, false);
        root.editorRequestId = "";
        root.editorErrorText = failure;
      }
    } else {
      root.commandError = null;
      if (root.editorRequestId === request.id) {
        root.editorSubmission.settle(request.id, true);
        root.editorRequestId = "";
        root.editorErrorText = "";
        editorDialog.close();
      }
    }
    if (failure && request.volumeTarget) {
      if (request.volumeTarget === "master" && root.pendingMasterVolume && root.pendingMasterVolume.requestId === request.id) {
        root.pendingMasterVolume = null;
      } else if (request.volumeTarget.indexOf("sound:") === 0) {
        const soundId = request.volumeTarget.slice("sound:".length);
        const pending = root.pendingVolumes[soundId];
        if (pending && pending.requestId === request.id) {
          const remaining = Object.assign({}, root.pendingVolumes);
          delete remaining[soundId];
          root.pendingVolumes = remaining;
        }
      }
    }
  }

  function volumeFor(soundId) {
    return root.pendingVolumes[soundId] !== undefined
      ? Number(root.pendingVolumes[soundId].value)
      : Catalog.volume(root.mixerState, soundId);
  }

  function setMasterVolumeFromSlider(next) {
    const requestId = root.sendAction("set-master-volume", { volume: next }, { volumeTarget: "master" });
    root.pendingMasterVolume = { value: Number(next), requestId: requestId };
  }

  function setSoundVolumeFromSlider(soundId, next) {
    const nextPending = Object.assign({}, root.pendingVolumes);
    const requestId = root.sendAction("set-sound-volume", { soundId: soundId, volume: next }, { volumeTarget: "sound:" + soundId });
    nextPending[soundId] = { value: Number(next), requestId: requestId };
    root.pendingVolumes = nextPending;
  }

  function clearPendingVolumes() {
    root.pendingMasterVolume = null;
    root.pendingVolumes = ({});
  }

  function reconcilePendingVolumes() {
    if (root.pendingMasterVolume && Math.abs(Number(root.mixerState.masterVolume) - root.pendingMasterVolume.value) < 0.001) {
      root.pendingMasterVolume = null;
    }

    const remaining = {};
    for (const soundId in root.pendingVolumes) {
      if (Math.abs(Catalog.volume(root.mixerState, soundId) - Number(root.pendingVolumes[soundId].value)) >= 0.001) {
        remaining[soundId] = root.pendingVolumes[soundId];
      }
    }
    root.pendingVolumes = remaining;
  }

  function reloadState() {
    try {
      const parsed = JSON.parse(stateFile.text());
      if (parsed && parsed.schemaVersion === 1) {
        root.stateReadErrorLogged = false;
        root.mixerState = parsed;
        root.reconcilePendingVolumes();
      } else if (!root.stateReadErrorLogged) {
        console.warn("relaxy state: unsupported state file was left untouched");
        root.stateReadErrorLogged = true;
      }
    } catch (error) {
      if (!root.stateReadErrorLogged) console.warn("relaxy state: " + error);
      root.stateReadErrorLogged = true;
    }
  }

  function reloadStatus() {
    try {
      const parsed = JSON.parse(statusFile.text());
      root.lastError = parsed && parsed.lastError ? parsed.lastError : null;
      root.stateRecovery = parsed && parsed.stateRecovery ? parsed.stateRecovery : null;
      root.stateSaveError = parsed && parsed.stateSaveError ? parsed.stateSaveError : null;
    } catch (error) {
      root.lastError = null;
      root.stateRecovery = null;
      root.stateSaveError = null;
    }
  }

  function openPresetEditor(mode, presetId, currentName) {
    root.editorMode = mode;
    root.editorId = presetId || "";
    root.editorErrorText = "";
    root.editorSubmission.setDraft(currentName || "");
    editorDialog.title = mode === "rename" ? "Rename preset" : "New preset";
    editorField.text = currentName || "";
    editorDialog.open();
    Qt.callLater(function() {
      editorField.selectAll();
      editorField.forceActiveFocus();
    });
  }

  function openCustomSoundEditor(soundId, currentName) {
    root.editorMode = "rename-custom";
    root.editorId = soundId;
    root.editorErrorText = "";
    root.editorSubmission.setDraft(currentName || "");
    editorDialog.title = "Rename custom sound";
    editorField.text = currentName || "";
    editorDialog.open();
    Qt.callLater(function() {
      editorField.selectAll();
      editorField.forceActiveFocus();
    });
  }

  function submitEditor() {
    if (root.editorSubmission.isPending()) return;
    const name = editorField.text.trim();
    if (!name) return;
    root.editorErrorText = "";
    root.commandError = null;
    let requestId;
    if (root.editorMode === "rename") {
      requestId = root.sendAction("rename-preset", { presetId: root.editorId, name: name });
    } else if (root.editorMode === "rename-custom") {
      requestId = root.sendAction("rename-custom-sound", { soundId: root.editorId, name: name });
    } else {
      requestId = root.sendAction("add-preset", { name: name });
    }
    if (root.editorSubmission.begin(requestId, name)) root.editorRequestId = requestId;
  }

  function confirm(action, payload, title, message) {
    root.confirmAction = action;
    root.confirmPayload = payload;
    confirmDialog.title = title;
    confirmMessage.text = message;
    confirmDialog.open();
  }

  FileView {
    id: stateFile
    path: root.statePath
    watchChanges: true
    printErrors: false
    onLoaded: root.reloadState()
    onFileChanged: reload()
  }

  FileView {
    id: statusFile
    path: root.statusPath
    watchChanges: true
    printErrors: false
    onLoaded: root.reloadStatus()
    onFileChanged: reload()
  }

  Timer {
    interval: 1200
    running: true
    onTriggered: {
      stateFile.reload();
      statusFile.reload();
    }
  }

  Process {
    id: commandProcess
    onRunningChanged: {
      if (!running && root.activeRequest && !root.commandExitHandled) {
        root.commandExitHandled = true;
        root.completeActiveCommand(-1);
      }
    }
    onExited: function(exitCode) {
      if (root.commandExitHandled) return;
      root.commandExitHandled = true;
      root.completeActiveCommand(exitCode);
    }
    stdout: SplitParser {
      onRead: function(line) {
        try {
          const response = JSON.parse(line);
          if (root.activeRequest && response && response.id === root.activeRequest.id) {
            root.activeResponse = response;
          }
        } catch (error) {
          console.warn("relaxy response: " + error);
        }
      }
    }
    stderr: SplitParser {
      onRead: function(line) { console.warn("relaxy command: " + line); }
    }
  }

  QQC2.Dialog {
    id: editorDialog
    width: Style.space(300)
    modal: true
    closePolicy: QQC2.Popup.NoAutoClose

    contentItem: Column {
      spacing: Style.space(8)

      Text {
        textFormat: Text.PlainText
        text: "Name"
        color: root.panelForeground
        font.family: root.panelFontFamily
        font.pixelSize: Style.font.caption
      }

      TextField {
        id: editorField
        width: parent.width
        enabled: !root.editorSubmission.isPending()
        foreground: root.panelForeground
        accent: Commons.Color.accent
        onTextChanged: root.editorSubmission.setDraft(text)
        onAccepted: root.submitEditor()
      }

      Text {
        width: parent.width
        visible: root.editorErrorText.length > 0
        text: root.editorErrorText
        textFormat: Text.PlainText
        color: Commons.Color.urgent
        font.family: root.panelFontFamily
        font.pixelSize: Style.font.body
        wrapMode: Text.WordWrap
      }

      Row {
        width: parent.width
        spacing: Style.space(8)

        Button {
          text: "Cancel"
          foreground: root.panelForeground
          enabled: !root.editorSubmission.isPending()
          onClicked: editorDialog.close()
        }

        Button {
          text: root.editorSubmission.isPending() ? "Saving…" : "Save"
          foreground: root.panelForeground
          enabled: !root.editorSubmission.isPending() && editorField.text.trim().length > 0
          onClicked: root.submitEditor()
        }
      }
    }
  }

  QQC2.Dialog {
    id: confirmDialog
    width: Style.space(320)
    modal: true
    standardButtons: QQC2.Dialog.Yes | QQC2.Dialog.No

    onAccepted: {
      root.sendAction(root.confirmAction, root.confirmPayload);
      confirmDialog.close();
    }

    contentItem: Text {
      id: confirmMessage
      textFormat: Text.PlainText
      width: parent.width
      color: root.panelForeground
      font.family: root.panelFontFamily
      font.pixelSize: Style.font.body
      wrapMode: Text.WordWrap
    }
  }

  FileDialog {
    id: soundFileDialog
    title: "Add custom sound"
    fileMode: FileDialog.OpenFile
    nameFilters: ["Audio files (*.ogg *.oga *.wav *.mp3 *.flac *.m4a)", "All files (*)"]

    onAccepted: {
      const path = root.localPath(selectedFile);
      const parts = path.split("/");
      const name = parts.length > 0 ? parts[parts.length - 1] : "Custom Sound";
      root.sendAction("add-custom-sound", { path: path, name: name.replace(/\.[^.]+$/, "") });
    }
  }

  QQC2.Dialog {
    id: settingsDialog
    width: Style.space(340)
    modal: true
    title: "Settings"
    standardButtons: QQC2.Dialog.Close

    contentItem: Column {
      spacing: Style.space(6)

      QQC2.CheckBox {
        text: "Start paused"
        checked: root.mixerState.startPaused
        onToggled: root.sendAction("set-start-paused", { value: checked })
      }

      QQC2.CheckBox {
        text: "Prevent suspend while playing"
        checked: root.mixerState.inhibitSuspension
        onToggled: root.sendAction("set-inhibit-suspension", { value: checked })
      }

      QQC2.CheckBox {
        text: "Hide inactive sound groups"
        checked: root.preset.hideInactive
        onToggled: root.sendAction("set-hide-inactive", { value: checked })
      }
    }
  }

  QQC2.Dialog {
    id: aboutDialog
    width: Style.space(380)
    modal: true
    title: "About Relaxy"
    standardButtons: QQC2.Dialog.Close

    contentItem: Column {
      width: parent.width
      spacing: Style.space(8)

      Text {
        textFormat: Text.PlainText
        width: parent.width
        text: "Relaxy " + Catalog.version
        color: root.panelForeground
        font.family: root.panelFontFamily
        font.pixelSize: Style.font.subtitle
        font.bold: true
      }

      Text {
        textFormat: Text.PlainText
        width: parent.width
        text: "An unofficial Omarchy plugin for mixing ambient sounds. Inspired by Blanket."
        color: root.panelForeground
        font.family: root.panelFontFamily
        font.pixelSize: Style.font.body
        wrapMode: Text.WordWrap
      }

      Text {
        textFormat: Text.PlainText
        width: parent.width
        text: "License " + Catalog.license + " · Author " + Catalog.author
        color: root.panelForeground
        font.family: root.panelFontFamily
        font.pixelSize: Style.font.body
        wrapMode: Text.WordWrap
      }

      Text {
        textFormat: Text.PlainText
        width: parent.width
        text: "The bundled recordings keep their original authors, editors, and licenses. Attribution is in assets/SOUNDS_LICENSES.md."
        color: root.panelForeground
        font.family: root.panelFontFamily
        font.pixelSize: Style.font.body
        wrapMode: Text.WordWrap
      }
    }
  }

  PopupCard {
    id: popup
    anchorItem: root.anchorItem
    bar: root.bar
    owner: root.hostWidget || root
    open: root.opened
    contentWidth: popup.fittedContentWidth(Style.space(380))
    contentHeight: popup.fittedContentHeight(contentColumn.implicitHeight + Style.space(16))

    Column {
      id: contentColumn
      anchors.fill: parent
      anchors.margins: Style.space(12)
      spacing: Style.space(10)

      Row {
        width: parent.width
        spacing: Style.space(8)

        Text {
          id: headerTitle
          textFormat: Text.PlainText
          text: "Relaxy"
          color: root.panelForeground
          font.family: root.panelFontFamily
          font.pixelSize: Style.font.subtitle
          font.bold: true
          verticalAlignment: Text.AlignVCenter
          anchors.verticalCenter: parent.verticalCenter
        }

        Item {
          width: Math.max(0, parent.width - headerTitle.implicitWidth - presetBox.width - playPauseButton.implicitWidth - Style.space(24))
          height: 1
        }

        QQC2.ComboBox {
          id: presetBox
          width: Style.space(150)
          model: root.mixerState.presets || []
          textRole: "name"
          currentIndex: Math.max(0, (root.mixerState.presets || []).findIndex(function(item) { return item.id === root.mixerState.activePresetId; }))
          onActivated: function(index) {
            if (root.mixerState.presets[index]) root.sendAction("set-preset", { presetId: root.mixerState.presets[index].id });
          }
        }

        Button {
          id: playPauseButton
          iconText: root.barGlyph
          foreground: root.panelForeground
          tooltipText: root.mixerState.playing ? "Pause" : "Play"
          onClicked: root.sendAction("toggle-playing", {})
        }
      }

      Row {
        width: parent.width
        spacing: Style.space(8)
        visible: root.lastError !== null

        Text {
          textFormat: Text.PlainText
          width: parent.width - Style.space(28)
          text: root.errorText
          color: Commons.Color.urgent
          font.family: root.panelFontFamily
          font.pixelSize: Style.font.body
          elide: Text.ElideRight
          verticalAlignment: Text.AlignVCenter
        }

        Button {
          iconText: "󰅖"
          foreground: root.panelForeground
          tooltipText: "Dismiss error"
          onClicked: root.sendAction("dismiss-error", {})
        }
      }

      Row {
        width: parent.width
        spacing: Style.space(8)
        visible: root.commandError !== null

        Text {
          width: parent.width - Style.space(28)
          text: root.commandError ? root.commandError.message : ""
          textFormat: Text.PlainText
          color: Commons.Color.urgent
          font.family: root.panelFontFamily
          font.pixelSize: Style.font.body
          wrapMode: Text.WordWrap
        }

        Button {
          iconText: "󰅖"
          foreground: root.panelForeground
          tooltipText: "Dismiss command error"
          onClicked: root.commandError = null
        }
      }

      Row {
        width: parent.width
        spacing: Style.space(8)
        visible: root.stateRecoveryText.length > 0

        Text {
          width: parent.width - (root.stateRecovery && root.stateRecovery.canRecover ? Style.space(116) : 0)
          text: root.stateRecoveryText
          textFormat: Text.PlainText
          color: root.stateRecovery && root.stateRecovery.status === "recovered" ? Commons.Color.accent : Commons.Color.urgent
          font.family: root.panelFontFamily
          font.pixelSize: Style.font.body
          wrapMode: Text.WordWrap
        }

        Button {
          visible: root.stateRecovery && root.stateRecovery.canRecover === true
          text: "Use defaults"
          foreground: root.panelForeground
          tooltipText: "Archive the current file and use default settings"
          onClicked: root.confirm(
            "recover-state",
            {},
            "Use default settings?",
            "Relaxy will preserve a private copy of the current state file, then replace it with defaults. This cannot restore the old state into this version of Relaxy."
          )
        }
      }

      Row {
        width: parent.width
        visible: root.stateSaveErrorText.length > 0

        Text {
          width: parent.width
          text: root.stateSaveErrorText
          textFormat: Text.PlainText
          color: Commons.Color.urgent
          font.family: root.panelFontFamily
          font.pixelSize: Style.font.body
          wrapMode: Text.WordWrap
        }
      }

      Row {
        width: parent.width
        spacing: Style.space(8)
        visible: root.recoveryText.length > 0

        Text {
          width: parent.width - (root.service && root.service.recoveryState === "unavailable" ? Style.space(96) : 0)
          text: root.recoveryText
          textFormat: Text.PlainText
          color: root.service && root.service.recoveryState === "unavailable" ? Commons.Color.urgent : Commons.Color.accent
          font.family: root.panelFontFamily
          font.pixelSize: Style.font.body
          wrapMode: Text.WordWrap
        }

        Button {
          visible: root.service && root.service.recoveryState === "unavailable"
          text: "Retry"
          foreground: root.panelForeground
          tooltipText: "Retry the Relaxy sound backend"
          onClicked: if (root.service) root.service.retryBackend()
        }
      }

      Item {
        width: parent.width
        height: Style.space(42)

        Text {
          textFormat: Text.PlainText
          anchors.left: parent.left
          anchors.top: parent.top
          anchors.bottom: parent.bottom
          width: Style.space(136)
          text: "Master volume"
          color: root.panelForeground
          font.family: root.panelFontFamily
          font.pixelSize: Style.font.body
          verticalAlignment: Text.AlignVCenter
        }

        PanelSlider {
          id: masterSlider
          bar: root.bar
          anchors.left: parent.left
          anchors.leftMargin: Style.space(144)
          anchors.right: parent.right
          anchors.top: parent.top
          anchors.bottom: parent.bottom
          minimum: 0
          maximum: 1
          value: root.pendingMasterVolume ? root.pendingMasterVolume.value : Number(root.mixerState.masterVolume || 0)
          onMoved: function(next) { root.setMasterVolumeFromSlider(next) }
        }
      }

      PanelSeparator { foreground: root.panelForeground }

      Flickable {
        id: soundsScroll
        width: parent.width
        height: Math.min(Style.space(480), soundsColumn.implicitHeight)
        contentHeight: soundsColumn.implicitHeight
        clip: true
        boundsBehavior: Flickable.StopAtBounds

        Column {
          id: soundsColumn
          width: soundsScroll.width
          spacing: Style.space(8)

          Repeater {
            model: Catalog.groups

            delegate: Column {
              width: soundsColumn.width
              spacing: Style.space(4)
              visible: !root.preset.hideInactive || modelData.sounds.some(function(sound) { return Catalog.isPlaying(root.mixerState, sound.id); })

              Text {
                textFormat: Text.PlainText
                text: modelData.title
                color: Commons.Color.accent
                font.family: root.panelFontFamily
                font.pixelSize: Style.font.caption
                font.bold: true
              }

              Repeater {
                model: modelData.sounds

                delegate: Item {
                  width: soundsColumn.width
                  height: Style.space(42)

                  Text {
                    id: soundIcon
                    textFormat: Text.PlainText
                    anchors.left: parent.left
                    anchors.top: parent.top
                    anchors.bottom: parent.bottom
                    width: Style.space(24)
                    text: "󰝚"
                    color: Catalog.isPlaying(root.mixerState, modelData.id) ? Commons.Color.accent : root.panelForeground
                    font.family: root.panelFontFamily
                    font.pixelSize: Style.font.icon
                    verticalAlignment: Text.AlignVCenter
                  }

                  Text {
                    id: soundName
                    textFormat: Text.PlainText
                    anchors.left: soundIcon.right
                    anchors.leftMargin: Style.space(8)
                    anchors.top: parent.top
                    anchors.bottom: parent.bottom
                    width: Style.space(104)
                    text: modelData.title
                    color: root.panelForeground
                    font.family: root.panelFontFamily
                    font.pixelSize: Style.font.body
                    elide: Text.ElideRight
                    verticalAlignment: Text.AlignVCenter
                  }

                  PanelSlider {
                    id: soundSlider
                    bar: root.bar
                    anchors.left: soundName.right
                    anchors.leftMargin: Style.space(8)
                    anchors.right: parent.right
                    anchors.top: parent.top
                    anchors.bottom: parent.bottom
                    minimum: 0
                    maximum: 1
                    value: root.volumeFor(modelData.id)
                    onMoved: function(next) { root.setSoundVolumeFromSlider(modelData.id, next) }
                  }

                  MouseArea {
                    anchors.left: parent.left
                    anchors.top: parent.top
                    anchors.bottom: parent.bottom
                    width: Style.space(144)
                    onClicked: root.sendAction("toggle-sound", { soundId: modelData.id, playing: !Catalog.isPlaying(root.mixerState, modelData.id) })
                  }
                }
              }
            }
          }

          Column {
            width: soundsColumn.width
            spacing: Style.space(4)
            visible: (root.mixerState.customSounds || []).length > 0

            Text {
              textFormat: Text.PlainText
              text: "Custom sounds"
              color: Commons.Color.accent
              font.family: root.panelFontFamily
              font.pixelSize: Style.font.caption
              font.bold: true
            }

            Repeater {
              model: root.mixerState.customSounds || []

              delegate: Item {
                width: soundsColumn.width
                height: Style.space(42)

                Text {
                  id: customSoundIcon
                  textFormat: Text.PlainText
                  anchors.left: parent.left
                  anchors.top: parent.top
                  anchors.bottom: parent.bottom
                  width: Style.space(24)
                  text: "󰝚"
                  color: Catalog.isPlaying(root.mixerState, modelData.id) ? Commons.Color.accent : root.panelForeground
                  font.family: root.panelFontFamily
                  font.pixelSize: Style.font.icon
                  verticalAlignment: Text.AlignVCenter
                }

                Text {
                  id: customSoundName
                  textFormat: Text.PlainText
                  anchors.left: customSoundIcon.right
                  anchors.leftMargin: Style.space(8)
                  anchors.top: parent.top
                  anchors.bottom: parent.bottom
                  width: Style.space(104)
                  text: modelData.name
                  color: root.panelForeground
                  font.family: root.panelFontFamily
                  font.pixelSize: Style.font.body
                  elide: Text.ElideRight
                  verticalAlignment: Text.AlignVCenter
                }

                Row {
                  id: customSoundActions
                  anchors.right: parent.right
                  anchors.verticalCenter: parent.verticalCenter
                  spacing: Style.space(8)

                  Button {
                    iconText: "󰏫"
                    foreground: root.panelForeground
                    tooltipText: "Rename custom sound"
                    onClicked: root.openCustomSoundEditor(modelData.id, modelData.name)
                  }

                  Button {
                    iconText: "󰆴"
                    foreground: root.panelForeground
                    tooltipText: "Remove custom sound"
                    onClicked: root.confirm("remove-custom-sound", { soundId: modelData.id }, "Remove custom sound", "Remove '" + modelData.name + "' from Relaxy?")
                  }
                }

                PanelSlider {
                  id: customSoundSlider
                  bar: root.bar
                  anchors.left: customSoundName.right
                  anchors.leftMargin: Style.space(8)
                  anchors.right: customSoundActions.left
                  anchors.rightMargin: Style.space(8)
                  anchors.top: parent.top
                  anchors.bottom: parent.bottom
                  minimum: 0
                  maximum: 1
                  value: root.volumeFor(modelData.id)
                  onMoved: function(next) { root.setSoundVolumeFromSlider(modelData.id, next) }
                }

                MouseArea {
                  anchors.left: parent.left
                  anchors.top: parent.top
                  anchors.bottom: parent.bottom
                  width: Style.space(144)
                  onClicked: root.sendAction("toggle-sound", { soundId: modelData.id, playing: !Catalog.isPlaying(root.mixerState, modelData.id) })
                }
              }
            }
          }
        }
      }

      Row {
        width: parent.width
        spacing: Style.space(6)

        Button {
          iconText: "󰐕"
          foreground: root.panelForeground
          tooltipText: "Add preset"
          onClicked: root.openPresetEditor("add", "", "")
        }

        Button {
          iconText: "󰏫"
          foreground: root.panelForeground
          tooltipText: "Rename preset"
          onClicked: root.openPresetEditor("rename", root.preset.id, root.preset.name)
        }

        Button {
          iconText: "󰆴"
          foreground: root.panelForeground
          tooltipText: "Remove preset"
          onClicked: root.confirm("remove-preset", { presetId: root.preset.id }, "Remove preset", "Remove '" + root.preset.name + "' from Relaxy?")
        }

        Button {
          iconText: "󰐑"
          foreground: root.panelForeground
          tooltipText: "Add custom sound"
          onClicked: soundFileDialog.open()
        }

        Button {
          iconText: "󰆴"
          foreground: root.panelForeground
          tooltipText: "Reset sound volumes"
          onClicked: {
            root.clearPendingVolumes();
            root.sendAction("reset-volumes", {});
          }
        }

        Button {
          iconText: "󰑐"
          foreground: root.panelForeground
          tooltipText: "Close"
          onClicked: root.close()
        }

        Button {
          iconText: "󰒓"
          foreground: root.panelForeground
          tooltipText: "Settings"
          onClicked: settingsDialog.open()
        }

        Button {
          iconText: "󰋼"
          foreground: root.panelForeground
          tooltipText: "About Relaxy"
          onClicked: aboutDialog.open()
        }
      }
    }
  }
}
