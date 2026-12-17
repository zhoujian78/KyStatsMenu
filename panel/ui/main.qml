import QtQuick 2.15
import QtQuick.Controls 2.15 as Controls
import QtQuick.Layouts 1.15
import QtQuick.Window 2.15
import org.ukui.quick.widgets 1.0
import org.ukui.quick.items 1.0
import Org.Ukui.Statmon 1.0 as Bridge

WidgetItem {
    id: root
    readonly property bool horizontal: Widget.orientation === Types.Horizontal
    readonly property bool dark: 0.2126 * systemPalette.window.r
                                 + 0.7152 * systemPalette.window.g
                                 + 0.0722 * systemPalette.window.b < 0.5

    SystemPalette { id: systemPalette }
    readonly property color foreground: dark ? "#fafbff" : "#11151b"
    readonly property bool twoRows: horizontal && height >= 40
    readonly property int textSize: twoRows ? Math.min(15, Math.floor(height / 3.45)) : 13

    // Keep the display compatible with existing 1.0.15 metric payloads.
    function fields(kind, reading) {
        if (!reading)
            return []
        if (!horizontal)
            return [["", reading.short]]
        var parts = reading.text.split(" ")
        switch (kind) {
        case "cpu":
        case "memory":
            return [[parts[0], parts[1]]]
        case "temp":
            return [["CPU", parts[1]], ["SSD", parts[4]]]
        case "net":
            return [["↑", parts[0].slice(1)], ["↓", parts[1].slice(1)]]
        case "disk":
            return [["读", parts[1]], ["写", parts[3]]]
        default:
            return [["", reading.text]]
        }
    }

    readonly property var metricsByKind: {
        var entries = {}
        var readings = metrics.items
        for (var i = 0; i < readings.length; ++i) {
            var item = readings[i]
            entries[item.kind] = item
        }
        return entries
    }

    Layout.fillHeight: horizontal
    Layout.fillWidth: !horizontal
    Layout.preferredWidth: horizontal ? metricsLayout.implicitWidth : 0
    Layout.preferredHeight: horizontal ? 0 : metricsLayout.implicitHeight

    Bridge.Metrics { id: metrics }

    Timer {
        interval: 1000
        running: true
        repeat: true
        triggeredOnStart: true
        onTriggered: metrics.refresh()
    }

    Timer {
        id: detailClick
        interval: Qt.styleHints.mouseDoubleClickInterval + 20
        property var button: null

        onTriggered: {
            var target = button
            button = null
            if (target && target.visible)
                target.openDetail()
        }
    }

    GridLayout {
        id: metricsLayout
        anchors.centerIn: parent
        columns: root.horizontal ? Math.max(1, metrics.items.length) : 1
        columnSpacing: 0
        rowSpacing: 0

        Repeater {
            model: [
                { kind: "cpu", label: "CPU", sample: "100%", count: 1 },
                { kind: "memory", label: "内存", sample: "100%", count: 1 },
                { kind: "temp", label: "CPU", sample: "888°C", count: 2 },
                { kind: "net", label: "↓", sample: "8888.8M", count: 2 },
                { kind: "disk", label: "读", sample: "8888.8M", count: 2 },
                { kind: "card", label: "", sample: "KyStatsMenu", count: 1 }
            ]

            Controls.ToolButton {
                id: metricButton
                readonly property int fieldCount: modelData.count
                readonly property bool network: modelData.kind === "net"
                readonly property var reading: root.metricsByKind[modelData.kind]
                readonly property var entries: root.fields(modelData.kind, reading)
                readonly property bool stacked: root.twoRows && modelData.count === 1 && modelData.label !== ""
                readonly property int labelWidth: modelData.label ? Math.ceil(labelSize.advanceWidth) + 3 : 0
                readonly property int valueWidth: Math.ceil(valueSize.advanceWidth) + 2
                readonly property int fieldWidth: stacked ? Math.max(labelWidth, valueWidth) : labelWidth + valueWidth
                readonly property int slotWidth: (root.twoRows ? fieldWidth : fieldWidth * modelData.count
                                                  + 8 * (modelData.count - 1)) + 16
                visible: reading !== undefined
                Layout.minimumWidth: root.horizontal ? slotWidth : 0
                Layout.preferredWidth: root.horizontal ? slotWidth : root.width
                Layout.maximumWidth: root.horizontal ? slotWidth : root.width
                Layout.preferredHeight: root.horizontal ? Math.min(root.height, 48) : 32
                padding: 0
                hoverEnabled: true
                Accessible.name: reading ? reading.text : ""
                Controls.ToolTip.text: Accessible.name
                Controls.ToolTip.visible: hovered && !root.horizontal

                TextMetrics {
                    id: labelSize
                    font.pixelSize: root.textSize
                    font.weight: Font.Medium
                    text: modelData.label
                }
                TextMetrics {
                    id: valueSize
                    font.pixelSize: root.textSize
                    font.weight: Font.DemiBold
                    text: modelData.sample
                }

                contentItem: Item {
                    Rectangle {
                        anchors.left: parent.left
                        anchors.verticalCenter: parent.verticalCenter
                        width: 1
                        height: Math.round(parent.height * 0.52)
                        color: root.foreground
                        opacity: 0.15
                        visible: root.horizontal && metricButton.fieldCount > 1
                                 && metrics.items.length && metrics.items[0].kind !== modelData.kind
                    }

                    Grid {
                        anchors.centerIn: parent
                        columns: root.twoRows ? 1 : 2
                        columnSpacing: 8
                        Repeater {
                            model: root.horizontal ? metricButton.fieldCount : 1
                            Item {
                                readonly property var entry: metricButton.entries[index] || ["", ""]
                                width: root.horizontal ? metricButton.fieldWidth : metricButton.width
                                height: metricButton.stacked ? 2 * (root.textSize + 4) : root.textSize + 4
                                Text {
                                    text: parent.entry[0]
                                    font: labelSize.font
                                    color: metricButton.network
                                           ? (root.dark ? "#82d5ff" : "#005b84") : root.foreground
                                    opacity: metricButton.network ? 1 : 0.86
                                    width: metricButton.stacked ? parent.width : metricButton.labelWidth
                                    horizontalAlignment: Text.AlignHCenter
                                    verticalAlignment: Text.AlignVCenter
                                    height: root.textSize + 4
                                }
                                Text {
                                    text: parent.entry[1]
                                    font: valueSize.font
                                    color: root.foreground
                                    anchors.right: parent.right
                                    anchors.bottom: parent.bottom
                                    width: root.horizontal && !metricButton.stacked ? metricButton.valueWidth : parent.width
                                    height: root.textSize + 4
                                    horizontalAlignment: metricButton.stacked || !root.horizontal ? Text.AlignHCenter : Text.AlignRight
                                    verticalAlignment: Text.AlignVCenter
                                    fontSizeMode: Text.HorizontalFit
                                    minimumPixelSize: 10
                                    elide: Text.ElideRight
                                }
                            }
                        }
                    }
                }
                background: Rectangle {
                    radius: 6
                    color: root.dark ? "#20ffffff" : "#16000000"
                    visible: metricButton.hovered || metricButton.visualFocus
                }

                onClicked: {
                    if (modelData.kind === "card") {
                        detailClick.stop()
                        detailClick.button = null
                        metrics.open("card", 0, 0)
                        return
                    }
                    detailClick.button = metricButton
                    detailClick.restart()
                }

                onDoubleClicked: {
                    detailClick.stop()
                    detailClick.button = null
                    if (modelData.kind !== "card")
                        metrics.open("card", 0, 0)
                }

                function openDetail() {
                    var center = mapToItem(root, width / 2, height / 2)
                    var edge = "bottom"
                    switch (Widget.container.position) {
                    case Types.Top:
                        edge = "top"
                        center.y = root.height
                        break
                    case Types.Left:
                        edge = "left"
                        center.x = root.width
                        break
                    case Types.Right:
                        edge = "right"
                        center.x = 0
                        break
                    default:
                        center.y = 0
                        break
                    }

                    if (typeof metrics.openAnchored !== "function" ||
                            Screen.width <= 0 || Screen.height <= 0) {
                        var fallback = mapToGlobal(width / 2, height / 2)
                        metrics.open(modelData.kind, Math.round(fallback.x), Math.round(fallback.y))
                        return
                    }
                    var point = root.mapToGlobal(center.x, center.y)
                    metrics.openAnchored(modelData.kind, Screen.name, edge,
                                         (point.x - Screen.virtualX) / Screen.width,
                                         (point.y - Screen.virtualY) / Screen.height)
                }
            }
        }
    }
}
