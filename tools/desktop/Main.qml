import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Window

ApplicationWindow {
    id: window
    objectName: "workbenchWindow"
    title: "星灵 · 本地知识工作台"
    visible: true
    width: Math.min(1060, Screen.desktopAvailableWidth - 32)
    height: Math.min(780, Screen.desktopAvailableHeight - 56)
    minimumWidth: Math.min(620, Screen.desktopAvailableWidth - 32)
    minimumHeight: Math.min(440, Screen.desktopAvailableHeight - 56)
    color: "#10131f"
    font.family: "Microsoft YaHei UI"
    font.pixelSize: 13
    property int pageIndex: 4
    property bool bilibiliDryRun: true
    readonly property color accent: "#c0b2f4"
    readonly property color muted: "#959caf"
    readonly property color panel: "#1a1f30"
    readonly property bool connected: bridge.state.connected
    palette.window: color
    palette.windowText: "#edf0fa"
    palette.text: "#edf0fa"
    palette.base: "#111624"
    palette.alternateBase: panel
    palette.button: "#292f44"
    palette.buttonText: "#edf0fa"
    palette.highlight: "#8876c5"
    palette.highlightedText: "#ffffff"
    palette.placeholderText: "#838da4"
    onClosing: function(close) { close.accepted = false; bridge.hideWorkbench() }
    function busy(operation) { return bridge.state.busy.indexOf(operation) >= 0 }
    function bytes(value) {
        value = Number(value || 0)
        return value >= 1048576 ? (value / 1048576).toFixed(1) + " MiB" : (value / 1024).toFixed(1) + " KiB"
    }
    function taskStatus(status) {
        return ({queued: "排队中", running: "执行中", succeeded: "已完成", failed: "失败"})[status] || status || "未知"
    }
    function platformStatus(status) {
        return ({stopped: "已停止", starting: "启动中", running: "运行中", auth_required: "需要认证",
                 connection_error: "连接异常", failed: "启动失败", stopping: "停止中", conflict: "实例冲突"})[status] || "未获取"
    }
    function confirmPlatform(platformId, action) {
        if (platformConfirm.visible || busy("platform:" + platformId)) return
        platformConfirm.platformId = platformId
        platformConfirm.action = action
        platformConfirm.dryRun = window.bilibiliDryRun
        platformConfirm.open()
    }
    function confirmStorageCleanup() {
        if (!bridge.storage.can_cleanup || storageCleanupConfirm.visible) return
        // Copy the reviewed plan, never bind this dialog to a changing preview.
        storageCleanupConfirm.planId = bridge.storage.plan_id
        storageCleanupConfirm.revision = bridge.storage.revision
        storageCleanupConfirm.candidateCount = bridge.storage.candidate_count
        storageCleanupConfirm.reclaimableBytes = bridge.storage.reclaimable_bytes
        storageCleanupConfirm.open()
    }
    property string cancelTarget: ""
    function confirmCancelTask(taskId) {
        window.cancelTarget = taskId
        cancelDialog.open()
    }

    function sendMessage() {
        if (connected && !bridge.state.submitting && chatInput.text.trim().length > 0 && chatInput.text.length <= 12000) {
            bridge.sendChat(chatInput.text); chatInput.clear()
        }
    }
    component Body: Label { color: "#d6dbea"; textFormat: Text.PlainText; wrapMode: Text.Wrap; lineHeight: 1.25 }
    component Hint: Body { color: window.muted; font.pixelSize: 12 }
    component Card: Rectangle { color: window.panel; radius: 14; border.color: "#2b3045" }
    component Action: Button {
        id: button
        property bool primary: false
        property bool danger: false
        implicitHeight: 38
        leftPadding: 16; rightPadding: 16
        hoverEnabled: true
        contentItem: Text {
            text: button.text; font: button.font; textFormat: Text.PlainText
            color: !button.enabled ? "#646c83" : button.primary ? "#211c35" : "#e7eaf4"
            horizontalAlignment: Text.AlignHCenter; verticalAlignment: Text.AlignVCenter
        }
        background: Rectangle {
            radius: 9
            color: !button.enabled ? "#222739" : button.danger ? (button.down ? "#8e253c" : "#ab304a") : button.primary ? (button.down ? "#9c89d7" : window.accent) : (button.hovered ? "#343b54" : "#272e43")
            border.color: button.activeFocus ? window.accent : "transparent"
        }
    }
    component PlatformCard: Card {
        id: platformCard
        required property string platformId
        readonly property var platformInfo: bridge.platforms[platformId === "qq" ? 0 : 1] || {}
        readonly property bool pending: window.busy("platform:" + platformId)
        Layout.fillWidth: true; implicitHeight: platformColumn.implicitHeight + 28
        ColumnLayout {
            id: platformColumn; anchors.left: parent.left; anchors.right: parent.right; anchors.top: parent.top; anchors.margins: 14; spacing: 10
            RowLayout {
                Body { text: platformCard.platformId === "qq" ? "QQ / NapCat" : "Bilibili / B站"; font.pixelSize: 17; font.bold: true; Layout.fillWidth: true }
                Label { objectName: "platformStatus_" + platformCard.platformId; text: window.platformStatus(platformCard.platformInfo.state); color: window.accent }
            }
            Hint { objectName: "platformPids_" + platformCard.platformId; Layout.fillWidth: true; text: "PID：" + ((platformCard.platformInfo.pids || []).join("、") || "—") }
            Body { objectName: "platformMessage_" + platformCard.platformId; Layout.fillWidth: true; text: platformCard.platformInfo.message || ""; visible: text.length > 0 }
            Hint {
                Layout.fillWidth: true
                text: platformCard.platformId === "qq" ? "启动后可能真实回复 QQ 消息，并调用模型消耗额度。" : "默认单轮 watch --once。非预演可公开发评论、动态、专栏，并调用模型消耗额度。"
            }
            CheckBox {
                objectName: platformCard.platformId === "bilibili" ? "bilibiliDryRun" : ""
                visible: platformCard.platformId === "bilibili"; text: "预演（不公开发送）"; checked: window.bilibiliDryRun
                enabled: !platformCard.pending; onToggled: window.bilibiliDryRun = checked
            }
            Flow {
                Layout.fillWidth: true; spacing: 8
                Action {
                    objectName: "platformStart_" + platformCard.platformId; text: platformCard.pending ? "处理中…" : "启动"; primary: true
                    enabled: window.connected && !!platformCard.platformInfo.can_start && !platformCard.pending
                    onClicked: window.confirmPlatform(platformCard.platformId, "start")
                }
                Action {
                    objectName: "platformStop_" + platformCard.platformId; text: "停止"
                    enabled: window.connected && !!platformCard.platformInfo.can_stop && !platformCard.pending
                    onClicked: window.confirmPlatform(platformCard.platformId, "stop")
                }
                Action {
                    objectName: platformCard.platformId === "qq" ? "napCatButton" : ""
                    visible: platformCard.platformId === "qq"; text: "NapCat 管理页"; onClicked: bridge.openNapCat()
                }
            }
        }
    }
    header: ToolBar {
        height: 78
        background: Rectangle { color: "#151928"; Rectangle { anchors.bottom: parent.bottom; width: parent.width; height: 1; color: "#292e42" } }
        RowLayout {
            anchors.fill: parent; anchors.margins: 18; spacing: 12
            Rectangle {
                width: 42; height: 42; radius: 12; color: "#2c2845"
                Image { anchors.fill: parent; anchors.margins: 3; source: assetBase + "pet_idle.png"; fillMode: Image.PreserveAspectFit; smooth: false }
            }
            ColumnLayout {
                spacing: 2
                Label { text: "星灵  /  SPRITE"; font.pixelSize: 18; font.bold: true; color: "#f4f1ff" }
                Hint { text: "本地知识 · 随时相伴" }
            }
            Item { Layout.fillWidth: true }
            Rectangle { width: 7; height: 7; radius: 4; color: connected ? "#91c5b3" : bridge.state.phase === "error" ? "#e6a1aa" : window.muted }
            Label { objectName: "connectionStatus"; text: bridge.state.statusText; color: window.muted }
            Action { objectName: "refreshButton"; text: "刷新"; enabled: connected && !busy("poll"); onClicked: bridge.refresh() }
        }
    }
    ColumnLayout {
        anchors.fill: parent; spacing: 0
        Rectangle {
            Layout.fillWidth: true; implicitHeight: visible ? noticeRow.implicitHeight + 18 : 0
            visible: bridge.state.notice.length > 0; color: "#2a263e"
            RowLayout {
                id: noticeRow; anchors.fill: parent; anchors.leftMargin: 20; anchors.rightMargin: 12; anchors.topMargin: 9; anchors.bottomMargin: 9
                Body { objectName: "noticeLabel"; Layout.fillWidth: true; text: bridge.state.notice; font.pixelSize: 12 }
                ToolButton { text: "关闭"; onClicked: bridge.clearNotice(); implicitHeight: 25 }
            }
        }
        RowLayout {
            Layout.fillWidth: true; Layout.fillHeight: true; spacing: 0
            Rectangle {
                Layout.preferredWidth: window.width < 780 ? 112 : 170; Layout.fillHeight: true; color: "#151928"
                ColumnLayout {
                    anchors.fill: parent; anchors.margins: 12; spacing: 8
                    Hint { text: "工作空间"; Layout.leftMargin: 10; Layout.topMargin: 10; Layout.bottomMargin: 12 }
                    Repeater {
                        model: ["聊天", "知识库", "任务与存储", "平台", "设置"]
                        delegate: Button {
                            id: nav; required property int index; required property string modelData
                            objectName: "nav" + ["Chat", "Library", "Tasks", "Platforms", "Settings"][index]
                            Layout.fillWidth: true; implicitHeight: 46
                            onClicked: { window.pageIndex = index; if (index === 1 && connected) bridge.loadLibrary(libraryQuery.text) }
                            contentItem: Label { text: nav.modelData; color: window.pageIndex === nav.index ? window.accent : window.muted; leftPadding: 12; verticalAlignment: Text.AlignVCenter; font.bold: window.pageIndex === nav.index }
                            background: Rectangle { radius: 10; color: window.pageIndex === nav.index ? "#2a2841" : nav.hovered ? "#202638" : "transparent" }
                        }
                    }
                    Item { Layout.fillHeight: true }
                    Rectangle { Layout.fillWidth: true; height: 1; color: "#2b3045" }
                    Hint { Layout.fillWidth: true; Layout.margins: 8; text: "仅本机连接\n数据留在 WSL"; lineHeight: 1.6 }
                }
            }
            StackLayout {
                id: pages; objectName: "pageStack"
                Layout.fillWidth: true; Layout.fillHeight: true; Layout.margins: window.width < 780 ? 16 : 26
                currentIndex: window.pageIndex
                ColumnLayout {
                    spacing: 14
                    Label { text: "和星灵聊聊"; font.pixelSize: 25; font.bold: true; color: "#f2effa" }
                    Hint { text: "基于你的知识库回答，来源可追溯。发送问题会调用模型并消耗额度。"; Layout.fillWidth: true }
                    Card {
                        Layout.fillHeight: true; Layout.fillWidth: true; clip: true
                        Column {
                            anchors.centerIn: parent; width: parent.width - 50; spacing: 12; visible: bridge.messages.length === 0
                            Label { width: parent.width; text: "让零散的知识，重新连接。"; font.pixelSize: 20; color: window.accent; horizontalAlignment: Text.AlignHCenter; wrapMode: Text.Wrap }
                            Hint { width: parent.width; text: connected ? "导入资料，或直接提出你的问题。\n回答由后端模型生成，不会自动公开发送。" : "先在设置中连接 WSL，再开始对话。"; horizontalAlignment: Text.AlignHCenter }
                        }
                        ListView {
                            id: conversation; objectName: "chatList"; anchors.fill: parent; anchors.margins: 14
                            model: bridge.messages; spacing: 12; clip: true
                            ScrollBar.vertical: ScrollBar {}
                            property bool followBottom: true
                            onCountChanged: Qt.callLater(positionViewAtEnd)
                            onMovementStarted: followBottom = false
                            onMovementEnded: followBottom = atYEnd
                            onContentHeightChanged: { if (followBottom) Qt.callLater(positionViewAtEnd) }
                            delegate: Rectangle {
                                id: messageCard; required property var modelData; required property int index
                                property bool expandedSources: false
                                width: conversation.width; height: messageColumn.implicitHeight + 24; radius: 10
                                color: modelData.role === "user" ? "#29263f" : "#202638"
                                ColumnLayout {
                                    id: messageColumn; anchors.left: parent.left; anchors.right: parent.right; anchors.top: parent.top; anchors.margins: 12; spacing: 8
                                    RowLayout {
                                        Label { text: messageCard.modelData.role === "user" ? "你" : "星灵"; color: window.accent; font.bold: true }
                                        BusyIndicator { visible: messageCard.modelData.status === "pending"; running: visible; implicitWidth: 18; implicitHeight: 18 }
                                        Item { Layout.fillWidth: true }
                                        Action { objectName: "retryChat_" + messageCard.index; text: "重试"; visible: messageCard.modelData.status === "failed"; enabled: connected && !bridge.state.submitting; implicitHeight: 30; onClicked: bridge.retryChat(messageCard.index) }
                                    }
                                    TextArea {
                                        objectName: "chatMessage_" + messageCard.index
                                        Layout.fillWidth: true; text: messageCard.modelData.text || ""; readOnly: true; selectByMouse: true
                                        textFormat: TextEdit.PlainText; wrapMode: TextEdit.Wrap; color: messageCard.modelData.status === "failed" ? "#edb3bd" : "#e3e6f0"
                                        padding: 0; background: null
                                    }
                                    ToolButton {
                                        objectName: "sourceToggle_" + messageCard.index
                                        visible: (messageCard.modelData.sources || []).length > 0
                                        text: (messageCard.expandedSources ? "收起" : "查看") + "来源 · " + (messageCard.modelData.sources || []).length
                                        onClicked: messageCard.expandedSources = !messageCard.expandedSources
                                    }
                                    ColumnLayout {
                                        Layout.fillWidth: true; visible: messageCard.expandedSources
                                        Repeater {
                                            model: messageCard.modelData.sources || []
                                            delegate: ColumnLayout {
                                                required property var modelData; Layout.fillWidth: true; spacing: 5
                                                Body { Layout.fillWidth: true; text: modelData.title || "未命名来源"; font.bold: true }
                                                Hint { Layout.fillWidth: true; text: [modelData.file || "", modelData.section || ""].filter(Boolean).join(" · ") }
                                                TextArea { Layout.fillWidth: true; text: modelData.text || ""; visible: text.length > 0; readOnly: true; selectByMouse: true; textFormat: TextEdit.PlainText; wrapMode: TextEdit.Wrap; color: window.muted; padding: 0; background: null }
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                    Card {
                        Layout.fillWidth: true; implicitHeight: 122
                        ColumnLayout {
                            anchors.fill: parent; anchors.margins: 12; spacing: 4
                            ScrollView {
                                Layout.fillWidth: true; Layout.fillHeight: true; clip: true
                                TextArea {
                                    id: chatInput; objectName: "chatInput"; placeholderText: connected ? "问问你的知识库…" : "连接后即可提问"; enabled: connected
                                    wrapMode: TextEdit.Wrap; selectByMouse: true; background: null
                                    Keys.onReturnPressed: function(event) { if (!(event.modifiers & Qt.ShiftModifier)) { window.sendMessage(); event.accepted = true } else event.accepted = false }
                                }
                            }
                            RowLayout {
                                Hint { Layout.fillWidth: true; text: "Enter 发送 · Shift + Enter 换行" }
                                Action { objectName: "sendButton"; primary: true; text: bridge.state.submitting ? "提交中…" : "发送"; enabled: connected && !bridge.state.submitting && chatInput.text.trim().length > 0 && chatInput.text.length <= 12000; onClicked: window.sendMessage() }
                            }
                        }
                    }
                }
                ColumnLayout {
                    spacing: 14
                    RowLayout {
                        Label { text: "知识库"; font.pixelSize: 25; font.bold: true; Layout.fillWidth: true; color: "#f2effa" }
                        Action { objectName: "importButton"; primary: true; text: busy("import") ? "上传中…" : "导入文档"; enabled: connected && !busy("import"); onClicked: bridge.chooseImport() }
                    }
                    Hint { Layout.fillWidth: true; text: "拖入单个 PDF / MD / TXT，最大 20 MiB。PDF 解析会调用模型并消耗额度；MD/TXT 直接入库。" }
                    RowLayout {
                        Layout.fillWidth: true; spacing: 10
                        Repeater {
                            model: [ {label: "文档", value: (bridge.state.summary.knowledge || {}).documents || 0}, {label: "知识片段", value: (bridge.state.summary.knowledge || {}).chunks || 0}, {label: "已归档", value: (bridge.state.summary.knowledge || {}).archived_documents || 0} ]
                            delegate: Card {
                                required property var modelData; Layout.fillWidth: true; implicitHeight: 78
                                Column { anchors.left: parent.left; anchors.top: parent.top; anchors.margins: 14; spacing: 4
                                    Label { text: connected ? String(modelData.value) : "—"; color: window.accent; font.pixelSize: 22; font.bold: true }
                                    Hint { text: modelData.label }
                                }
                            }
                        }
                    }
                    RowLayout {
                        TextField { id: libraryQuery; objectName: "libraryQuery"; Layout.fillWidth: true; placeholderText: "检索标题与知识内容"; enabled: connected; onAccepted: bridge.loadLibrary(text) }
                        Action { objectName: "searchButton"; text: busy("library") ? "检索中…" : "检索"; enabled: connected && !busy("library"); onClicked: bridge.loadLibrary(libraryQuery.text) }
                    }
                    ScrollView {
                        id: libraryScroll; Layout.fillWidth: true; Layout.fillHeight: true; clip: true; contentWidth: availableWidth
                        ColumnLayout {
                            width: libraryScroll.availableWidth; spacing: 10
                            Hint { visible: bridge.searchHits.length > 0; text: "内容检索 · " + bridge.searchHits.length + " 条" }
                            Repeater {
                                model: bridge.searchHits
                                delegate: Card {
                                    required property var modelData; Layout.fillWidth: true; implicitHeight: hitColumn.implicitHeight + 24
                                    ColumnLayout {
                                        id: hitColumn; anchors.left: parent.left; anchors.right: parent.right; anchors.top: parent.top; anchors.margins: 12
                                        Body { Layout.fillWidth: true; text: modelData.title || "未命名来源"; color: window.accent; font.bold: true }
                                        Hint { Layout.fillWidth: true; text: [modelData.file || "", modelData.section || ""].filter(Boolean).join(" · ") }
                                        TextArea { Layout.fillWidth: true; text: modelData.text || ""; readOnly: true; selectByMouse: true; textFormat: TextEdit.PlainText; wrapMode: TextEdit.Wrap; color: "#d6dbea"; padding: 0; background: null }
                                    }
                                }
                            }
                            Hint { text: "文档列表 · " + bridge.documents.length + " 项（最多 100 项）"; Layout.topMargin: 8 }
                            Repeater {
                                model: bridge.documents
                                delegate: Card {
                                    required property var modelData; required property int index
                                    Layout.fillWidth: true; implicitHeight: docRow.implicitHeight + 24
                                    RowLayout {
                                        id: docRow; anchors.left: parent.left; anchors.right: parent.right; anchors.top: parent.top; anchors.margins: 12
                                        ColumnLayout {
                                            Layout.fillWidth: true
                                            Body { Layout.fillWidth: true; text: modelData.title || "未命名文档"; font.bold: true }
                                            Hint { Layout.fillWidth: true; text: (modelData.kind || "文档") + " · " + window.bytes(modelData.size_bytes) + (modelData.archived ? " · 已归档" : "") }
                                            Hint { Layout.fillWidth: true; text: modelData.path || ""; maximumLineCount: 2; elide: Text.ElideMiddle }
                                        }
                                        Action { objectName: "pinDocument_" + index; text: modelData.pinned ? "取消置顶" : "置顶"; enabled: connected && !busy("pin"); onClicked: bridge.pinDocument(String(modelData.id), !modelData.pinned) }
                                    }
                                }
                            }
                            Body { Layout.fillWidth: true; Layout.topMargin: 28; horizontalAlignment: Text.AlignHCenter; visible: bridge.documents.length === 0 && bridge.searchHits.length === 0; text: connected ? "暂无匹配内容，试试导入资料或更换关键词。" : "连接 WSL 后，在这里管理你的本地知识。"; color: window.muted }
                        }
                    }
                }
                ScrollView {
                    id: tasksScroll; objectName: "tasksScroll"; clip: true; contentWidth: availableWidth
                    ColumnLayout {
                        width: tasksScroll.availableWidth; spacing: 16
                        Label { text: "任务与存储"; font.pixelSize: 25; font.bold: true; color: "#f2effa" }
                        Hint { Layout.fillWidth: true; text: "按需运行，不在后台自动调用模型。QQ / B站服务请在平台页管理。" }
                        Card {
                            Layout.fillWidth: true; implicitHeight: actionColumn.implicitHeight + 28
                            ColumnLayout {
                                id: actionColumn; anchors.left: parent.left; anchors.right: parent.right; anchors.top: parent.top; anchors.margins: 14; spacing: 12
                                Body { text: "创建任务"; font.bold: true }
                                Hint { Layout.fillWidth: true; text: "以下任务会调用模型并消耗额度；抓取与入库可能访问网络。执行前需要确认。" }
                                TextField { id: taskDate; objectName: "taskDateInput"; Layout.fillWidth: true; placeholderText: "可选日期 YYYY-MM-DD；留空由后端决定"; maximumLength: 10 }
                                Flow {
                                    Layout.fillWidth: true; spacing: 8
                                    Repeater {
                                        model: [{kind: "digest", label: "生成日报"}, {kind: "ingest", label: "抓取与入库"}, {kind: "paper", label: "分析论文"}]
                                        delegate: Action {
                                            required property var modelData
                                            objectName: modelData.kind + "TaskButton"; text: modelData.label; enabled: connected && !busy("task")
                                            onClicked: { taskConfirm.kind = modelData.kind; taskConfirm.taskLabel = modelData.label; taskConfirm.open() }
                                        }
                                    }
                                }
                            }
                        }
                        RowLayout {
                            Body { text: "最近任务"; font.bold: true; Layout.fillWidth: true }
                            Hint { text: "运行中 " + (bridge.state.running || 0) }
                        }
                        Hint { visible: bridge.tasks.length === 0; text: connected ? "暂无任务。这里会显示真实后台进度与结果。" : "连接后可查看后台任务。" }
                        Repeater {
                            model: bridge.tasks
                            delegate: Card {
                                id: taskCard; required property var modelData; required property int index; property bool expanded: false
                                Layout.fillWidth: true; implicitHeight: taskColumn.implicitHeight + 24
                                ColumnLayout {
                                    id: taskColumn; anchors.left: parent.left; anchors.right: parent.right; anchors.top: parent.top; anchors.margins: 12; spacing: 8
                                    RowLayout {
                                        Body { objectName: "taskKind_" + taskCard.index; text: ({chat: "对话", digest: "日报", ingest: "抓取入库", paper: "论文分析", import: "文档导入", retention_prepare: "知识整理", retention_cleanup: "原件清理"})[taskCard.modelData.kind] || taskCard.modelData.kind || "后台任务"; Layout.fillWidth: true; font.bold: true }
                                        Label { text: window.taskStatus(taskCard.modelData.status); color: taskCard.modelData.status === "failed" ? "#edb3bd" : window.accent }
                                    }
                                    Hint { Layout.fillWidth: true; text: String(taskCard.modelData.id || "") + " · " + (taskCard.modelData.updated_at || taskCard.modelData.created_at || "") }
                                    Body { Layout.fillWidth: true; visible: text.length > 0; text: taskCard.modelData.error || taskCard.modelData.progress || ""; color: taskCard.modelData.error ? "#edb3bd" : "#d6dbea" }
                                    ToolButton {
                                        objectName: "taskCancel_" + taskCard.index
                                        visible: !!taskCard.modelData.cancelable && !taskCard.modelData.cancel_requested
                                        text: "取消任务"; enabled: connected
                                        onClicked: window.confirmCancelTask(taskCard.modelData.id)
                                    }
                                    Hint { Layout.fillWidth: true; visible: !!taskCard.modelData.cancel_requested && taskCard.modelData.status === "running"; text: "已请求取消：正在等待当前步骤结束（通常一两分钟内）…" }
                                    ToolButton { objectName: "taskResult_" + taskCard.index; visible: !!taskCard.modelData.result; text: taskCard.expanded ? "收起结果" : "查看结果"; onClicked: taskCard.expanded = !taskCard.expanded }
                                    TextArea { Layout.fillWidth: true; visible: taskCard.expanded; text: JSON.stringify(taskCard.modelData.result || {}, null, 2); readOnly: true; selectByMouse: true; textFormat: TextEdit.PlainText; wrapMode: TextEdit.Wrap; background: null; color: window.muted }
                                }
                            }
                        }
                        Card {
                            Layout.fillWidth: true; implicitHeight: storageColumn.implicitHeight + 28
                            ColumnLayout {
                                id: storageColumn; anchors.left: parent.left; anchors.right: parent.right; anchors.top: parent.top; anchors.margins: 14; spacing: 12
                                Body { text: "知识整理与释放空间"; font.bold: true; font.pixelSize: 17; Layout.fillWidth: true }
                                Hint {
                                    Layout.fillWidth: true
                                    text: "先生成单篇详细知识稿（创新、术语、公式、图表、实验与限制）及专题综述，综述附录保留原笔记全文。成功并核对后才可删除已覆盖的 absorbed PDF 与 archive 冗余笔记；失败或提取不全的原件保留。"
                                }
                                TextField { id: storageTopic; objectName: "storageTopicInput"; Layout.fillWidth: true; placeholderText: "综述标题 / 分析角度；留空为“知识库整理”"; enabled: connected && !bridge.storage.busy; selectByMouse: true }
                                Hint { Layout.fillWidth: true; text: "主题仅用于综述标题与分析角度，不是文件筛选条件。整理会调用模型并消耗额度，此阶段不会删除任何文件。" }
                                Flow {
                                    Layout.fillWidth: true; spacing: 8
                                    Action {
                                        objectName: "storagePrepareButton"; primary: true; text: "生成详细知识稿与综述"
                                        enabled: connected && !bridge.storage.busy && !busy("preview")
                                        onClicked: { storagePrepareConfirm.topic = storageTopic.text.trim() || "知识库整理"; storagePrepareConfirm.open() }
                                    }
                                    Action { objectName: "storagePreviewButton"; text: busy("preview") ? "读取中…" : "刷新清理预览"; enabled: connected && !busy("preview"); onClicked: bridge.previewStorage() }
                                }
                                Body { objectName: "storagePlanLabel"; Layout.fillWidth: true; text: "计划 ID：" + (bridge.preview.plan_id || "无（旧版或尚未生成有效计划，仅可查看）") }
                                Body { objectName: "storageBytesLabel"; Layout.fillWidth: true; text: "占用 " + window.bytes((bridge.preview.usage || bridge.state.summary.storage || {}).total_bytes) + "   ·   可释放 " + String(bridge.preview.reclaimable_bytes || 0) + " 字节（" + window.bytes(bridge.preview.reclaimable_bytes) + "）" }
                                Body { text: "保留输出（相对路径）"; font.bold: true }
                                TextArea {
                                    objectName: "storageOutputsText"; Layout.fillWidth: true; text: (bridge.preview.retained_outputs || []).join("\n") || "暂无保留输出"
                                    readOnly: true; selectByMouse: true; textFormat: TextEdit.PlainText; wrapMode: TextEdit.Wrap; padding: 0; background: null; color: window.muted
                                }
                                Body { text: "待删除原件 · " + (bridge.preview.candidates || []).length + " 项"; font.bold: true }
                                Repeater {
                                    model: bridge.preview.candidates || []
                                    delegate: Body {
                                        required property var modelData; required property int index; objectName: "storageCandidate_" + index; Layout.fillWidth: true
                                        text: modelData.name + " · " + (modelData.kind === "pdf" ? "PDF" : modelData.kind === "note" ? "笔记" : "原件") + " · " + String(modelData.size_bytes || 0) + " 字节\n" + (modelData.reason || "")
                                        font.pixelSize: 12
                                    }
                                }
                                Body { text: "受保护原件 · " + (bridge.preview.protected || []).length + " 项"; font.bold: true }
                                Repeater {
                                    model: bridge.preview.protected || []
                                    delegate: Hint { required property var modelData; required property int index; objectName: "storageProtected_" + index; Layout.fillWidth: true; text: modelData.name + "\n保留原因：" + (modelData.reason || "") }
                                }
                                Repeater { model: bridge.preview.notes || []; delegate: Hint { required property string modelData; Layout.fillWidth: true; text: modelData } }
                                Repeater { model: bridge.preview.warnings || []; delegate: Hint { required property string modelData; Layout.fillWidth: true; text: modelData; color: "#e9c493" } }
                                CheckBox {
                                    id: storageReviewed; objectName: "storageReviewedCheck"; Layout.fillWidth: true; Layout.minimumWidth: 0
                                    text: "我已核对创新、术语、公式、图表、实验和限制，确认知识稿满足需要，并接受删除原件后的细节损失"
                                    checked: bridge.storage.reviewed; enabled: bridge.storage.reviewable
                                    onToggled: bridge.setStorageReviewed(checked)
                                    contentItem: Body { text: storageReviewed.text; leftPadding: storageReviewed.indicator.width + storageReviewed.spacing; verticalAlignment: Text.AlignVCenter }
                                }
                                Hint { Layout.fillWidth: true; text: "不会自动删除。删除不可撤销，不进入垃圾桶，也不保留永久备份。仅清理本次后端校验通过的计划；计划变化后必须重新核对。"; color: "#edb3bd" }
                                Action { objectName: "storageCleanupButton"; danger: true; text: "确认删除已覆盖原件"; enabled: bridge.storage.can_cleanup; onClicked: window.confirmStorageCleanup() }
                            }
                        }
                    }
                }
                ScrollView {
                    id: platformsScroll; clip: true; contentWidth: availableWidth
                    ColumnLayout {
                        width: platformsScroll.availableWidth; spacing: 16
                        RowLayout {
                            Label { text: "平台"; font.pixelSize: 25; font.bold: true; color: "#f2effa"; Layout.fillWidth: true }
                            Action { objectName: "refreshPlatformsButton"; text: "刷新状态"; enabled: connected && !busy("platforms"); onClicked: bridge.refreshPlatforms() }
                        }
                        Hint { Layout.fillWidth: true; text: "QQ 与 B站各自仅允许一个实例。退出桌宠不终止平台，请在此分别停止。停止只针对后端验证的单个平台进程。" }
                        PlatformCard { platformId: "qq" }
                        PlatformCard { platformId: "bilibili" }
                        Hint { Layout.fillWidth: true; text: "NapCat 认证失效时会打开本机管理页，每次故障仅提示一次。管理页不携带 token，桌宠不读取或修改凭据。" }
                    }
                }
                ScrollView {
                    id: settingsScroll; clip: true; contentWidth: availableWidth
                    ColumnLayout {
                        width: settingsScroll.availableWidth; spacing: 16
                        Label { text: "安顿好，再出发。"; font.pixelSize: 25; font.bold: true; color: "#f2effa" }
                        Hint { Layout.fillWidth: true; text: "Windows 负责陪伴与交互，知识和模型继续留在你的 WSL 环境。" }
                        Card {
                            Layout.fillWidth: true; implicitHeight: connectionColumn.implicitHeight + 32
                            ColumnLayout {
                                id: connectionColumn; anchors.left: parent.left; anchors.right: parent.right; anchors.top: parent.top; anchors.margins: 16; spacing: 12
                                Body { text: "连接 WSL 后端"; font.bold: true; font.pixelSize: 16 }
                                Hint { text: "发行版" }
                                RowLayout {
                                    ComboBox { id: distro; objectName: "distroInput"; Layout.fillWidth: true; editable: true; model: bridge.distros; editText: bridge.settings.distro; enabled: bridge.state.phase !== "connecting" }
                                    Action { objectName: "listDistrosButton"; text: busy("distros") ? "读取中…" : "检测发行版"; enabled: !busy("distros") && bridge.state.phase !== "connecting"; onClicked: bridge.listDistros() }
                                }
                                Hint { text: "Linux 项目绝对路径" }
                                TextField { id: projectRoot; objectName: "projectRootInput"; Layout.fillWidth: true; text: bridge.settings.projectRoot; enabled: bridge.state.phase !== "connecting"; selectByMouse: true }
                                Hint { Layout.fillWidth: true; text: "连接时优先复用已运行的服务，否则启动项目内的桌面 API。只使用 127.0.0.1:47615；令牌仅保存在内存。" }
                                Body { objectName: "connectionError"; Layout.fillWidth: true; visible: bridge.state.error.length > 0; text: bridge.state.error; color: "#edb3bd" }
                                RowLayout {
                                    BusyIndicator { running: bridge.state.phase === "connecting"; visible: running; implicitHeight: 28; implicitWidth: 28 }
                                    Action { objectName: "connectButton"; primary: true; text: bridge.state.phase === "connecting" ? "正在连接…" : connected ? "重新连接" : "连接后端"; enabled: bridge.state.busy.length === 0 && bridge.state.phase !== "connecting" && distro.editText.trim().length > 0 && projectRoot.text.trim().length > 0; onClicked: bridge.connectBackend(distro.editText, projectRoot.text) }
                                    Hint { text: connected ? "已认证 · " + (bridge.state.summary.version || "") : "首次启动不会自动连接"; Layout.fillWidth: true }
                                }
                            }
                        }
                        Card {
                            Layout.fillWidth: true; implicitHeight: optionsColumn.implicitHeight + 32
                            ColumnLayout {
                                id: optionsColumn; anchors.left: parent.left; anchors.right: parent.right; anchors.top: parent.top; anchors.margins: 16; spacing: 10
                                Body { text: "桌面偏好"; font.bold: true; font.pixelSize: 16 }
                                Switch { objectName: "alwaysOnTopSwitch"; text: "桌宠始终置顶"; checked: bridge.settings.alwaysOnTop; onToggled: bridge.setOption("alwaysOnTop", checked) }
                                Switch { objectName: "doNotDisturbSwitch"; text: "勿扰模式 · 暂停动画与任务提醒"; checked: bridge.settings.doNotDisturb; onToggled: bridge.setOption("doNotDisturb", checked) }
                                Switch { objectName: "petVisibleSwitch"; text: "在桌面显示星灵"; checked: bridge.settings.petVisible; onToggled: bridge.setOption("petVisible", checked) }
                                Hint { Layout.fillWidth: true; text: "拖动桌宠调整位置，单击打开工作台，右键打开菜单。位置自动记忆。关闭工作台后可从托盘重新打开。" }
                            }
                        }
                        Hint { Layout.fillWidth: true; text: "不开机自启，不自动启动 QQ / B站；平台操作需确认。退出只关闭桌面客户端，不终止平台或 WSL 服务。" }
                        Action { objectName: "quitButton"; text: "退出星灵"; onClicked: bridge.requestQuit() }
                    }
                }
            }
        }
    }
    Dialog {
        id: cancelDialog; objectName: "taskCancelDialog"
        anchors.centerIn: parent; width: Math.min(window.width - 40, 430)
        modal: true; title: "取消这个任务？"
        standardButtons: Dialog.Ok | Dialog.Cancel
        ColumnLayout {
            spacing: 10
            Label { objectName: "taskCancelText"; Layout.fillWidth: true; wrapMode: Text.Wrap
                    text: "取消在当前步骤结束后生效，通常很快。已经生成的详细稿和笔记会保留，不会删除任何文件；未处理的部分以后可以重新运行。" }
        }
        onAccepted: { bridge.cancelTask(window.cancelTarget); window.cancelTarget = "" }
        onRejected: window.cancelTarget = ""
    }
    Dialog {
        id: taskConfirm; objectName: "taskConfirmDialog"
        property string kind: ""; property string taskLabel: ""
        anchors.centerIn: parent; width: Math.min(window.width - 40, 430)
        modal: true; title: "确认" + taskLabel
        standardButtons: Dialog.Ok | Dialog.Cancel
        contentItem: Body { text: "此操作会调用模型并消耗额度。" + (taskConfirm.kind === "ingest" ? "抓取与入库还可能访问网络。" : "") + "\n任务提交后由 WSL 后端执行，关闭窗口不会取消任务。是否继续？" }
        onAccepted: bridge.newTask(kind, taskDate.text)
        Component.onCompleted: { standardButton(Dialog.Ok).text = "确认执行"; standardButton(Dialog.Cancel).text = "取消" }
    }
    Dialog {
        id: storagePrepareConfirm; objectName: "storagePrepareDialog"
        property string topic: ""
        readonly property bool canConfirm: window.connected && !bridge.storage.busy && !window.busy("preview")
        anchors.centerIn: parent; width: Math.min(window.width - 40, 510)
        modal: true; title: "确认生成详细知识稿与综述"
        standardButtons: Dialog.Ok | Dialog.Cancel
        contentItem: Body {
            objectName: "storagePrepareText"
            text: "此操作会调用模型并产生模型费用，但不会立即删除任何文件。\n综述主题：" + storagePrepareConfirm.topic +
                  "\n主题仅用于标题与分析角度，不是筛选条件。后台将升级 absorbed PDF 为单篇详细知识稿，汇总 archive 并保留原笔记全文附录。失败或提取不全的原件保留。\n完成后请刷新并核对保留输出，再单独确认不可逆删除。关闭窗口不会取消任务。"
        }
        onAccepted: { if (canConfirm) bridge.prepareStorage(topic) }
        Component.onCompleted: {
            standardButton(Dialog.Ok).text = "确认模型费用并生成"
            standardButton(Dialog.Ok).objectName = "storagePrepareConfirmButton"
            standardButton(Dialog.Ok).enabled = Qt.binding(function() { return storagePrepareConfirm.canConfirm })
            standardButton(Dialog.Cancel).text = "取消"
        }
    }
    Dialog {
        id: storageCleanupConfirm; objectName: "storageCleanupDialog"
        property string planId: ""
        property int revision: -1
        property int candidateCount: 0
        property double reclaimableBytes: 0
        readonly property bool canConfirm: bridge.storage.can_cleanup && planId === bridge.storage.plan_id && revision === bridge.storage.revision
        anchors.centerIn: parent; width: Math.min(window.width - 40, 510)
        modal: true; title: "永久删除原件 · 不可撤销"
        standardButtons: Dialog.Ok | Dialog.Cancel
        contentItem: Body {
            objectName: "storageCleanupText"; color: "#edb3bd"
            text: "将永久删除本次已核对计划中的 " + storageCleanupConfirm.candidateCount + " 项原件，共 " + String(storageCleanupConfirm.reclaimableBytes) +
                  " 字节（" + window.bytes(storageCleanupConfirm.reclaimableBytes) + "）。\n计划 ID：" + storageCleanupConfirm.planId +
                  "\n删除不可撤销，不进入垃圾桶，也不保留永久备份。仅清理后端重新校验通过的本次计划；校验失败将拒绝删除。\n请确认已核对详细知识稿、创新、术语、公式、图表、实验与限制及综述附录。" +
                  (storageCleanupConfirm.canConfirm ? "\n是否永久删除以上原件？" : "\n计划或连接状态已变化，当前禁止确认。请取消并刷新预览、重新核对。")
        }
        onAccepted: { if (canConfirm) bridge.cleanupStorage(planId, revision, bridge.storage.reviewed) }
        Component.onCompleted: {
            standardButton(Dialog.Ok).text = "永久删除"
            standardButton(Dialog.Ok).objectName = "storageCleanupConfirmButton"
            standardButton(Dialog.Ok).enabled = Qt.binding(function() { return storageCleanupConfirm.canConfirm })
            standardButton(Dialog.Cancel).text = "取消"
        }
    }
    Dialog {
        id: platformConfirm; objectName: "platformConfirmDialog"
        property string platformId: ""
        property string action: ""
        property bool dryRun: true
        anchors.centerIn: parent; width: Math.min(window.width - 40, 460)
        modal: true; title: "确认" + (action === "start" ? "启动 " : "停止 ") + (platformId === "qq" ? "QQ" : "Bilibili")
        standardButtons: Dialog.Ok | Dialog.Cancel
        contentItem: Body {
            objectName: "platformConfirmText"
            text: (platformConfirm.action === "stop" ? "仅停止后端已验证的本平台进程，不会停止另一平台或 WSL 服务。" :
                  platformConfirm.platformId === "qq" ? "QQ 启动后可能真实回复消息，并调用模型消耗额度。" :
                  "B站默认执行单轮 watch --once。" + (platformConfirm.dryRun ? "本次为预演，不公开发送，但仍可能访问网络、调用模型消耗额度。" : "本次不是预演，可公开发评论、动态、专栏，并调用模型消耗额度。")) +
                  "\n退出桌宠不终止平台。是否继续？"
        }
        onAccepted: {
            if (action === "start") bridge.startPlatform(platformId, dryRun)
            else if (action === "stop") bridge.stopPlatform(platformId)
        }
        Component.onCompleted: { standardButton(Dialog.Ok).text = "确认执行"; standardButton(Dialog.Cancel).text = "取消" }
    }
    DropArea {
        id: documentDrop; objectName: "importDropArea"; anchors.fill: parent
        onDropped: function(drop) { if (drop.hasUrls) { bridge.importUrls(drop.urls); drop.acceptProposedAction() } }
        Rectangle {
            anchors.fill: parent; visible: documentDrop.containsDrag; color: "#ed191e31"; border.width: 2; border.color: window.accent; radius: 12
            Column {
                anchors.centerIn: parent; width: parent.width - 40; spacing: 12
                Label { width: parent.width; text: "松开以导入知识库"; color: window.accent; font.pixelSize: 26; horizontalAlignment: Text.AlignHCenter; wrapMode: Text.Wrap }
                Hint { width: parent.width; text: "单个 PDF / MD / TXT · 最大 20 MiB"; horizontalAlignment: Text.AlignHCenter }
            }
        }
    }
}
