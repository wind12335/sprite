import QtQuick
import QtQuick.Controls
import QtQuick.Window

ApplicationWindow {
    id: pet
    objectName: "petWindow"
    title: "星灵桌宠"
    width: 156; height: 184
    visible: bridge.settings.petVisible
    color: "transparent"
    flags: Qt.Tool | Qt.FramelessWindowHint | Qt.WindowDoesNotAcceptFocus | (bridge.settings.alwaysOnTop ? Qt.WindowStaysOnTopHint : 0)
    property bool blinking: false
    property real floatOffset: 0
    readonly property bool working: bridge.state.running > 0 || bridge.state.submitting
    readonly property bool calm: bridge.settings.doNotDisturb
    onClosing: function(close) { close.accepted = false; bridge.setOption("petVisible", false) }
    SequentialAnimation on floatOffset {
        loops: Animation.Infinite; running: pet.visible && !pet.calm
        NumberAnimation { to: -5; duration: 1700; easing.type: Easing.InOutSine }
        NumberAnimation { to: 0; duration: 1700; easing.type: Easing.InOutSine }
    }
    Timer {
        interval: 4300; repeat: true; running: pet.visible && !pet.calm
        onTriggered: { pet.blinking = true; blinkEnd.restart() }
    }
    Timer { id: blinkEnd; interval: 150; onTriggered: pet.blinking = false }
    Rectangle {
        x: 40; y: 141; width: 76; height: 10; radius: 38
        color: "#250e1020"; scale: 1 + pet.floatOffset / 40
    }
    Image {
        objectName: "petImage"
        x: 12; y: 9 + pet.floatOffset; width: 132; height: 132
        source: assetBase + "pet_" + (bridge.state.phase === "error" ? "error" : pet.working ? "working" : pet.blinking ? "blink" : "idle") + ".png"
        fillMode: Image.PreserveAspectFit; smooth: false; asynchronous: true
    }
    Rectangle {
        x: 19; y: 151; width: 118; height: 25; radius: 12
        color: "#ee202538"; border.color: "#65547294"
        Row {
            anchors.centerIn: parent; spacing: 7
            Rectangle {
                anchors.verticalCenter: parent.verticalCenter; width: 5; height: 5; radius: 3
                color: bridge.state.phase === "error" ? "#efaab5" : bridge.state.connected ? "#9ccebb" : "#c0b2f4"
            }
            Text {
                color: "#e9e5f7"; font.family: "Microsoft YaHei UI"; font.pixelSize: 11
                text: pet.calm ? "星灵 · 勿扰" : bridge.state.phase === "connecting" ? "正在连接" : pet.working ? "星灵 · 工作中" : bridge.state.connected ? "星灵 · 在这里" : "点我开始设置"
            }
        }
    }
    MouseArea {
        id: dragArea; objectName: "petDragArea"
        anchors.fill: parent; acceptedButtons: Qt.LeftButton | Qt.RightButton
        hoverEnabled: true; cursorShape: pressed ? Qt.ClosedHandCursor : Qt.OpenHandCursor
        property point pressPoint
        property point windowOrigin
        property bool moved: false
        onPressed: function(mouse) {
            pressPoint = mapToGlobal(mouse.x, mouse.y)
            windowOrigin = Qt.point(pet.x, pet.y)
            moved = false
        }
        onPositionChanged: function(mouse) {
            if (!pressed || !(pressedButtons & Qt.LeftButton)) return
            var point = mapToGlobal(mouse.x, mouse.y)
            var dx = point.x - pressPoint.x, dy = point.y - pressPoint.y
            if (moved || Math.abs(dx) + Math.abs(dy) > 6) {
                moved = true; pet.x = windowOrigin.x + dx; pet.y = windowOrigin.y + dy
            }
        }
        onReleased: function(mouse) {
            if (mouse.button === Qt.RightButton) bridge.showPetMenu()
            else if (moved) bridge.rememberPet()
            else bridge.openWorkbench()
        }
        onCanceled: bridge.rememberPet()
        ToolTip.visible: containsMouse && !pressed
        ToolTip.delay: 1200
        ToolTip.text: "单击打开工作台 · 拖动移动 · 右键菜单"
    }
}
