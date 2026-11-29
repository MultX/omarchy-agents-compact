import QtQuick
import Quickshell.Io
import qs.Commons as Commons
import qs.Ui

Panel {
  id: root
  moduleName: "mtx.agents"
  ipcTarget: "mtx.agents"
  implicitWidth: button.implicitWidth
  implicitHeight: button.implicitHeight

  readonly property color ink: bar ? bar.foreground : Commons.Color.foreground
  readonly property color dim: Qt.darker(ink, 1.55)
  readonly property color accent: Commons.Color.accent
  readonly property color urgent: bar ? bar.urgent : Commons.Color.urgent
  readonly property color track: Commons.Style.selectedFillFor(ink, accent)
  readonly property string panelFont: bar ? bar.fontFamily : Commons.Style.font.family

  property var providers: []
  property string updatedAt: ""
  property bool loading: false
  property bool loadError: false
  property double nowMs: Date.now()

  Commons.Translations {
    id: strings
    directory: Qt.resolvedUrl("i18n")
  }

  function helperPath() {
    return decodeURIComponent(String(Qt.resolvedUrl("fetch_usage.py")).replace(/^(?:file|qs):\/\//, ""))
  }

  function refresh(force) {
    if (fetchProcess.running) return
    root.loading = true
    root.loadError = false
    const args = ["/usr/bin/python3", "-IB", helperPath()]
    if (force) args.push("--refresh")
    fetchProcess.command = args
    fetchProcess.running = true
  }

  function formatReset(iso) {
    if (!iso) return ""
    const target = Date.parse(iso)
    if (!isFinite(target)) return ""
    const diffMin = Math.max(0, Math.round((target - root.nowMs) / 60000))
    if (diffMin < 60) {
      return strings.t("min").arg(Commons.I18n.formatNumber(diffMin, 0)) + " (" + formatClock(target) + ")"
    }
    const hours = Math.floor(diffMin / 60)
    const mins = diffMin % 60
    if (hours < 24) {
      const dur = mins > 0
        ? strings.t("hourMin").arg(Commons.I18n.formatNumber(hours, 0)).arg(Commons.I18n.formatNumber(mins, 0))
        : strings.t("hour").arg(Commons.I18n.formatNumber(hours, 0))
      return dur + " (" + formatClock(target) + ")"
    }
    const days = Math.floor(hours / 24)
    const remH = hours % 24
    return remH > 0
      ? strings.t("dayHour").arg(Commons.I18n.formatNumber(days, 0)).arg(Commons.I18n.formatNumber(remH, 0))
      : strings.t("day").arg(Commons.I18n.formatNumber(days, 0))
  }

  function formatClock(ms) {
    const d = new Date(ms)
    if (!isFinite(d.getTime())) return ""
    return String(d.getHours()).padStart(2, "0") + ":" + String(d.getMinutes()).padStart(2, "0")
  }

  function formatUpdated(iso) {
    if (!iso) return ""
    const ms = Date.parse(iso)
    return isFinite(ms) ? formatClock(ms) : ""
  }

  function tierMeta(item) {
    const parts = []
    if (item && item.tier) parts.push(String(item.tier))
    const credits = item && Number(item.resetCredits) > 0 ? Math.floor(Number(item.resetCredits)) : 0
    if (credits > 0) parts.push(strings.tn("resets", credits).arg(Commons.I18n.formatNumber(credits, 0)))
    return parts.join(" · ")
  }

  Process {
    id: fetchProcess
    running: false
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        try {
          const data = JSON.parse(text)
          if (data && Array.isArray(data.providers)) {
            root.providers = data.providers
            root.updatedAt = String(data.updatedAt || "")
            root.loadError = false
          } else {
            root.loadError = true
          }
        } catch (e) {
          root.loadError = true
        }
      }
    }
    onExited: function (code) {
      root.loading = false
      if (code !== 0) root.loadError = true
    }
  }

  Timer {
    interval: 300000
    running: true
    repeat: true
    triggeredOnStart: true
    onTriggered: root.refresh(false)
  }

  Timer {
    interval: 60000
    running: root.opened
    repeat: true
    onTriggered: root.nowMs = Date.now()
  }

  onOpenedChanged: {
    if (opened) root.nowMs = Date.now()
  }

  WidgetButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    text: "󰚩"
    tooltipText: strings.t("title")
    horizontalMargin: 4
    fontSize: Commons.Style.font.bodySmall
    pressFeedbackButtons: Qt.LeftButton | Qt.MiddleButton
    onPressed: function (btn) {
      if (btn === Qt.LeftButton) root.toggle()
      else if (btn === Qt.MiddleButton) root.refresh(true)
    }
  }

  KeyboardPanel {
    id: panel
    anchorItem: button
    owner: root
    bar: root.bar
    open: root.opened
    focusTarget: panel.loadedContent
    contentWidth: panel.fittedContentWidth(Commons.Style.space(304))
    contentHeight: panel.fittedContentHeight(panel.loadedContentHeight)

    content: PanelKeyCatcher {
      implicitHeight: column.implicitHeight
      anchors.fill: parent
      onCloseRequested: root.close()
      onTabRequested: function (direction) { root.switchPanel(direction) }
      onTextKey: function (key) {
        if (key === "r" || key === "R" || key === "к" || key === "К") root.refresh(true)
      }

      Column {
        id: column
        width: parent.width
        spacing: Commons.Style.space(10)

        // Compact header
        Item {
          width: parent.width
          implicitHeight: Math.max(headerTitle.implicitHeight, refreshBtn.implicitHeight)

          Text {
            id: headerTitle
            anchors.left: parent.left
            anchors.verticalCenter: parent.verticalCenter
            textFormat: Text.PlainText
            text: strings.t("title")
            color: root.ink
            font.family: root.panelFont
            font.pixelSize: Commons.Style.font.body
            font.weight: Font.DemiBold
          }

          Text {
            anchors.right: refreshBtn.left
            anchors.rightMargin: Commons.Style.space(8)
            anchors.verticalCenter: parent.verticalCenter
            textFormat: Text.PlainText
            text: root.loading ? strings.t("refreshing") : root.formatUpdated(root.updatedAt)
            color: root.dim
            font.family: root.panelFont
            font.pixelSize: Commons.Style.font.caption
          }

          Rectangle {
            id: refreshBtn
            anchors.right: parent.right
            anchors.verticalCenter: parent.verticalCenter
            width: Commons.Style.space(24)
            height: Commons.Style.space(24)
            radius: Commons.Style.radius(6)
            color: refreshArea.containsMouse ? root.track : "transparent"

            Text {
              anchors.centerIn: parent
              textFormat: Text.PlainText
              text: "󰑓"
              color: root.loading ? root.dim : root.ink
              font.family: root.panelFont
              font.pixelSize: Commons.Style.font.body
            }

            MouseArea {
              id: refreshArea
              anchors.fill: parent
              hoverEnabled: true
              cursorShape: Qt.PointingHandCursor
              onClicked: root.refresh(true)
            }
          }
        }

        Text {
          visible: root.loadError
          width: parent.width
          textFormat: Text.PlainText
          text: strings.t("error")
          color: root.urgent
          font.family: root.panelFont
          font.pixelSize: Commons.Style.font.caption
        }

        Text {
          visible: !root.loadError && root.providers.length === 0 && !root.loading
          width: parent.width
          textFormat: Text.PlainText
          text: strings.t("empty")
          color: root.dim
          font.family: root.panelFont
          font.pixelSize: Commons.Style.font.caption
        }

        Repeater {
          model: root.providers

          Column {
            required property var modelData
            width: column.width
            spacing: Commons.Style.space(5)

            Rectangle {
              width: parent.width
              height: 1
              color: root.track
              opacity: 0.6
            }

            Item {
              width: parent.width
              implicitHeight: nameText.implicitHeight

              Text {
                id: nameText
                anchors.left: parent.left
                textFormat: Text.PlainText
                text: String(modelData.name || modelData.id || "")
                color: root.ink
                font.family: root.panelFont
                font.pixelSize: Commons.Style.font.bodySmall
                font.weight: Font.DemiBold
              }

              Text {
                anchors.right: parent.right
                anchors.verticalCenter: parent.verticalCenter
                textFormat: Text.PlainText
                text: root.tierMeta(modelData)
                color: root.dim
                font.family: root.panelFont
                font.pixelSize: Commons.Style.font.caption
              }
            }

            Text {
              visible: (!modelData.limits || modelData.limits.length === 0) && String(modelData.status || "") !== ""
              width: parent.width
              textFormat: Text.PlainText
              text: String(modelData.status || "") === "Waiting for auth" ? strings.t("waitingAuth") : String(modelData.status || "")
              color: root.dim
              font.family: root.panelFont
              font.pixelSize: Commons.Style.font.caption
              elide: Text.ElideRight
            }

            Repeater {
              model: modelData.limits || []

              Column {
                required property var modelData
                width: column.width
                spacing: Commons.Style.space(2)

                readonly property real pct: Math.max(0, Math.min(1, Number(modelData.percent) || 0))
                readonly property string resetText: root.formatReset(String(modelData.resetsAt || ""))

                Item {
                  width: parent.width
                  implicitHeight: limitLabel.implicitHeight

                  Text {
                    id: limitLabel
                    anchors.left: parent.left
                    textFormat: Text.PlainText
                    text: String(modelData.label || "")
                    color: root.dim
                    font.family: root.panelFont
                    font.pixelSize: Commons.Style.font.caption
                  }

                  Text {
                    anchors.right: parent.right
                    textFormat: Text.PlainText
                    text: Math.round(pct * 100) + "%" + (resetText !== "" ? " · ↻ " + resetText : "")
                    color: pct >= 0.85 ? root.urgent : root.ink
                    font.family: root.panelFont
                    font.pixelSize: Commons.Style.font.caption
                  }
                }

                Rectangle {
                  width: parent.width
                  height: Commons.Style.space(4)
                  radius: Commons.Style.radius(2)
                  color: root.track

                  Rectangle {
                    width: Math.round(parent.width * pct)
                    height: parent.height
                    radius: parent.radius
                    color: pct >= 0.85 ? root.urgent : root.accent
                  }
                }
              }
            }
          }
        }
      }
    }
  }
}
