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
  property double updatedAtMs: 0
  property bool loading: false
  property bool loadError: false
  property double nowMs: Date.now()

  property bool codexResetArmed: false
  property bool codexResetBusy: false
  property string codexResetNotice: ""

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
    const args = ["/usr/bin/python3", "-IB", helperPath(), "--panel"]
    if (force) args.push("--refresh")
    fetchProcess.command = args
    fetchProcess.running = true
  }

  function triggerCodexReset() {
    if (root.codexResetBusy) return
    if (!root.codexResetArmed) {
      root.codexResetArmed = true
      root.codexResetNotice = ""
      armResetTimer.restart()
      return
    }
    armResetTimer.stop()
    root.codexResetArmed = false
    root.codexResetBusy = true
    root.codexResetNotice = ""
    resetProcess.command = ["/usr/bin/python3", "-IB", helperPath(), "--consume-codex-reset"]
    resetProcess.running = true
  }

  function formatDuration(ms) {
    const target = Number(ms)
    if (!isFinite(target) || target <= 0) return ""
    const diffMin = Math.max(0, Math.round((target - root.nowMs) / 60000))
    if (diffMin < 60) {
      return strings.t("min").arg(Commons.I18n.formatNumber(diffMin, 0))
    }
    const hours = Math.floor(diffMin / 60)
    const mins = diffMin % 60
    if (hours < 24) {
      return mins > 0
        ? strings.t("hourMin").arg(Commons.I18n.formatNumber(hours, 0)).arg(Commons.I18n.formatNumber(mins, 0))
        : strings.t("hour").arg(Commons.I18n.formatNumber(hours, 0))
    }
    const days = Math.floor(hours / 24)
    const remH = hours % 24
    return remH > 0
      ? strings.t("dayHour").arg(Commons.I18n.formatNumber(days, 0)).arg(Commons.I18n.formatNumber(remH, 0))
      : strings.t("day").arg(Commons.I18n.formatNumber(days, 0))
  }

  function formatReset(ms, compact) {
    const target = Number(ms)
    if (!isFinite(target) || target <= 0 || !isFinite(new Date(target).getTime())) return ""
    if (target <= root.nowMs) return strings.t("resetDue")
    const duration = formatDuration(Math.max(target, root.nowMs + 60000))
    return compact || target - root.nowMs >= 86400000 ? duration : duration + " (" + formatClock(target) + ")"
  }

  function resetTooltip(ms) {
    const target = Number(ms)
    const date = new Date(target)
    if (!isFinite(target) || target <= 0 || !isFinite(date.getTime())) return strings.t("resetUnknown")
    const timestamp = date.toLocaleString(Qt.locale(Commons.I18n.formatLocale), Locale.ShortFormat)
    return strings.t(target <= root.nowMs ? "resetPendingAt" : "resetAt").arg(timestamp)
  }

  function statusText(status) {
    switch (String(status || "")) {
      case "Waiting for auth": return strings.t("waitingAuth")
      case "Sign-in expired": return strings.t("signInExpired")
      case "Limits paused": return strings.t("limitsPaused")
      case "Unavailable": return strings.t("unavailable")
      case "Offline": return strings.t("offline")
      default: return String(status || "")
    }
  }

  function splitLimitLabel(label) {
    const s = String(label || "").trim()
    const m = s.match(/^(.*?)\s*(5h|Weekly)$/i)
    if (!m) return { prefix: "", window: "" }
    return { prefix: m[1].trim(), window: m[2] }
  }

  function limitRows(limits) {
    if (!limits || !limits.length) return []
    const rows = []
    let i = 0
    while (i < limits.length) {
      const cur = limits[i]
      const next = i + 1 < limits.length ? limits[i + 1] : null
      if (next) {
        const a = splitLimitLabel(cur.label)
        const b = splitLimitLabel(next.label)
        if (a.window !== "" && b.window !== "" && a.prefix === b.prefix && a.window.toLowerCase() !== b.window.toLowerCase()) {
          rows.push({
            group: a.prefix,
            items: [
              { label: a.window, percent: cur.percent, resetsAtMs: cur.resetsAtMs },
              { label: b.window, percent: next.percent, resetsAtMs: next.resetsAtMs }
            ]
          })
          i += 2
          continue
        }
      }
      rows.push({
        group: "",
        items: [cur]
      })
      i += 1
    }
    return rows
  }

  function formatClock(ms) {
    const d = new Date(ms)
    if (!isFinite(d.getTime())) return ""
    return String(d.getHours()).padStart(2, "0") + ":" + String(d.getMinutes()).padStart(2, "0")
  }

  function formatUpdated(ms) {
    const t = Number(ms)
    return isFinite(t) && t > 0 ? formatClock(t) : ""
  }

  Timer {
    id: armResetTimer
    interval: 5000
    repeat: false
    onTriggered: root.codexResetArmed = false
  }

  Timer {
    id: clearNoticeTimer
    interval: 6000
    repeat: false
    onTriggered: root.codexResetNotice = ""
  }

  Process {
    id: resetProcess
    running: false
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        try {
          const res = JSON.parse(text)
          const outcome = String(res && res.outcome || "")
          if (outcome === "reset" || outcome === "alreadyRedeemed") {
            root.codexResetNotice = strings.t("resetDone")
          } else if (outcome === "nothingToReset") {
            root.codexResetNotice = strings.t("resetNothing")
          } else if (outcome === "noCredit") {
            root.codexResetNotice = strings.t("resetNone")
          } else {
            root.codexResetNotice = strings.t("resetFailed")
          }
        } catch (e) {
          root.codexResetNotice = strings.t("resetFailed")
        }
        clearNoticeTimer.restart()
      }
    }
    onExited: function (code) {
      root.codexResetBusy = false
      if (code !== 0 && root.codexResetNotice === "") {
        root.codexResetNotice = strings.t("resetFailed")
        clearNoticeTimer.restart()
      }
      root.refresh(false)
    }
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
            root.updatedAtMs = Number(data.updatedAtMs) || Date.now()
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
    if (opened) {
      root.nowMs = Date.now()
    } else {
      root.codexResetArmed = false
      armResetTimer.stop()
    }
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
    contentWidth: panel.fittedContentWidth(Commons.Style.space(414))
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
            text: root.loading ? strings.t("refreshing") : root.formatUpdated(root.updatedAtMs)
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
            radius: Commons.Style.space(6)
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
            id: provCol
            required property var modelData
            width: column.width
            spacing: Commons.Style.space(5)

            readonly property int credits: Number(modelData.resetCredits) > 0 ? Math.floor(Number(modelData.resetCredits)) : 0
            readonly property string creditExpText: root.formatDuration(modelData.resetCreditExpiresAtMs)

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
                width: Math.min(implicitWidth, Math.max(0, parent.width - tierText.width - Commons.Style.space(12)))
                elide: Text.ElideRight
                textFormat: Text.PlainText
                text: String(modelData.name || modelData.id || "")
                color: root.ink
                font.family: root.panelFont
                font.pixelSize: Commons.Style.font.bodySmall
                font.weight: Font.DemiBold
              }

              Text {
                anchors.left: nameText.right
                anchors.right: tierText.left
                anchors.margins: Commons.Style.space(6)
                anchors.verticalCenter: parent.verticalCenter
                textFormat: Text.PlainText
                text: String(modelData.account || "")
                color: root.dim
                elide: Text.ElideMiddle
                font.family: root.panelFont
                font.pixelSize: Commons.Style.font.caption
              }

              Text {
                id: tierText
                anchors.right: parent.right
                anchors.verticalCenter: parent.verticalCenter
                width: Math.min(implicitWidth, parent.width * 0.46)
                elide: Text.ElideRight
                textFormat: Text.PlainText
                text: String(modelData.tier || "")
                color: root.dim
                font.family: root.panelFont
                font.pixelSize: Commons.Style.font.caption
              }
            }

            Text {
              visible: String(modelData.status || "") !== ""
                && (modelData.id === "claude-desktop" || !modelData.limits || modelData.limits.length === 0)
              width: parent.width
              textFormat: Text.PlainText
              text: modelData.id === "claude-desktop"
                ? strings.t("claudeCodeStatus").arg(root.statusText(modelData.status))
                : root.statusText(modelData.status)
              color: root.dim
              font.family: root.panelFont
              font.pixelSize: Commons.Style.font.caption
              elide: Text.ElideRight
            }

            Repeater {
              model: root.limitRows(modelData.limits)

              Column {
                id: rowGroup
                required property var modelData
                width: column.width
                spacing: Commons.Style.space(2)

                readonly property bool isPair: modelData.items && modelData.items.length > 1
                readonly property real cellGap: Commons.Style.space(10)

                Text {
                  visible: String(rowGroup.modelData.group || "") !== ""
                  width: parent.width
                  textFormat: Text.PlainText
                  text: String(rowGroup.modelData.group || "")
                  color: root.dim
                  font.family: root.panelFont
                  font.pixelSize: Commons.Style.font.caption
                  font.weight: Font.Medium
                }

                Row {
                  width: parent.width
                  spacing: rowGroup.cellGap

                  Repeater {
                    model: rowGroup.modelData.items || []

                    Column {
                      required property var modelData
                      width: rowGroup.isPair
                        ? Math.floor((rowGroup.width - rowGroup.cellGap) / 2)
                        : rowGroup.width
                      spacing: Commons.Style.space(2)

                      readonly property real pct: Math.max(0, Math.min(1, Number(modelData.percent) || 0))
                      readonly property string resetText: root.formatReset(modelData.resetsAtMs, rowGroup.isPair)

                      HoverHandler {
                        id: resetHover
                      }

                      PanelToolTip {
                        visible: resetHover.hovered
                        text: root.resetTooltip(modelData.resetsAtMs)
                      }

                      Item {
                        width: parent.width
                        implicitHeight: Math.max(limitLabel.implicitHeight, limitValue.implicitHeight)

                        Text {
                          id: limitLabel
                          anchors.left: parent.left
                          anchors.right: limitValue.left
                          anchors.rightMargin: Commons.Style.space(4)
                          textFormat: Text.PlainText
                          elide: Text.ElideRight
                          text: String(modelData.label || "")
                          color: root.dim
                          font.family: root.panelFont
                          font.pixelSize: Commons.Style.font.caption
                        }

                        Text {
                          id: limitValue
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
                        radius: Commons.Style.space(2)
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

            // Codex reset credits bar + 2-step confirm button (earliest expiring credit)
            Item {
              visible: modelData.id === "codex" && (provCol.credits > 0 || root.codexResetNotice !== "")
              width: parent.width
              implicitHeight: Math.max(creditInfo.implicitHeight, resetCreditBtn.implicitHeight)

              Text {
                id: creditInfo
                anchors.left: parent.left
                anchors.right: resetCreditBtn.left
                anchors.rightMargin: Commons.Style.space(6)
                anchors.verticalCenter: parent.verticalCenter
                textFormat: Text.PlainText
                elide: Text.ElideRight
                text: root.codexResetNotice !== ""
                  ? root.codexResetNotice
                  : (strings.tn("resets", provCol.credits).arg(Commons.I18n.formatNumber(provCol.credits, 0))
                     + (provCol.creditExpText !== "" ? " · " + strings.t("expiresIn").arg(provCol.creditExpText) : ""))
                color: root.codexResetNotice !== "" ? root.accent : root.dim
                font.family: root.panelFont
                font.pixelSize: Commons.Style.font.caption
              }

              Rectangle {
                id: resetCreditBtn
                visible: provCol.credits > 0
                anchors.right: parent.right
                anchors.verticalCenter: parent.verticalCenter
                implicitWidth: resetCreditLabel.implicitWidth + Commons.Style.space(12)
                implicitHeight: resetCreditLabel.implicitHeight + Commons.Style.space(6)
                radius: Commons.Style.space(4)
                color: root.codexResetArmed ? root.urgent : (resetCreditArea.containsMouse ? root.accent : root.track)

                Text {
                  id: resetCreditLabel
                  anchors.centerIn: parent
                  textFormat: Text.PlainText
                  text: root.codexResetBusy
                    ? strings.t("resetting")
                    : (root.codexResetArmed ? strings.t("confirmReset") : strings.t("useReset"))
                  color: root.ink
                  font.family: root.panelFont
                  font.pixelSize: Commons.Style.font.caption
                  font.weight: root.codexResetArmed ? Font.DemiBold : Font.Normal
                }

                MouseArea {
                  id: resetCreditArea
                  anchors.fill: parent
                  hoverEnabled: true
                  enabled: !root.codexResetBusy
                  cursorShape: Qt.PointingHandCursor
                  onClicked: root.triggerCodexReset()
                }
              }
            }
          }
        }
      }
    }
  }
}
