"""Windows entry point. Resources are read-only; all state lives in AppLocalDataLocation."""
import argparse
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import sys
import tempfile

from PySide6.QtCore import QCoreApplication, QEvent, QLockFile, QObject, QPoint, QStandardPaths, QTimer, QUrl
from PySide6.QtGui import QCursor, QIcon
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuick import QQuickWindow
from PySide6.QtQuickControls2 import QQuickStyle
from PySide6.QtWidgets import QApplication, QMenu, QMessageBox, QStyle, QSystemTrayIcon

if __package__:
    from .bridge import Bridge
else:
    from bridge import Bridge

RESOURCES = Path(__file__).resolve().parent


class Desktop:
    def __init__(self, app, data_dir, test_connection=None, open_url=None):
        self.app, self.data_dir = app, Path(data_dir)
        self.bridge = Bridge(data_dir, test_connection, open_url)
        QQuickWindow.setDefaultAlphaBuffer(True)
        self.engine = QQmlApplicationEngine()
        self.qml_errors = []
        self.engine.warnings.connect(self._qml_warning)
        assets = RESOURCES / "assets"
        if not (assets / "pet_idle.png").is_file():
            assets = RESOURCES.parent.parent / "assets"  # Source-tree fallback only.
        self.engine.rootContext().setContextProperty("bridge", self.bridge)
        self.engine.rootContext().setContextProperty("assetBase", QUrl.fromLocalFile(str(assets)).toString().rstrip("/") + "/")
        self.engine.load(QUrl.fromLocalFile(str(RESOURCES / "Main.qml")))
        self.engine.load(QUrl.fromLocalFile(str(RESOURCES / "Pet.qml")))
        roots = {root.objectName(): root for root in self.engine.rootObjects()}
        self.main_window = roots.get("workbenchWindow")
        self.pet_window = roots.get("petWindow")
        self.exit_code = 0
        self._quitting = False
        self.bridge.shutdownReady.connect(self.app.quit)
        if not self.main_window or not self.pet_window:
            self.exit_code = 1
            self.bridge.shutdown()
            return
        icon = QIcon(str(assets / "pet_idle.png"))
        if icon.isNull():
            icon = app.style().standardIcon(QStyle.SP_ComputerIcon)
        app.setWindowIcon(icon)
        self.menu = QMenu()
        self.menu.addAction("打开工作台", self.show_workbench)
        self.menu.addSeparator()
        self.dnd_action = self.menu.addAction("勿扰模式")
        self.dnd_action.setCheckable(True)
        self.dnd_action.triggered.connect(lambda checked: self.bridge.setOption("doNotDisturb", checked))
        self.pet_action = self.menu.addAction("显示桌宠")
        self.pet_action.setCheckable(True)
        self.pet_action.triggered.connect(lambda checked: self.bridge.setOption("petVisible", checked))
        self.menu.addSeparator()
        self.menu.addAction("退出星灵", self.quit)
        self.tray = QSystemTrayIcon(icon, app)
        self.tray.setObjectName("spriteTray")
        self.tray.setToolTip("星灵 · 本地知识工作台")
        self.tray.setContextMenu(self.menu)
        self.tray.activated.connect(lambda reason: self.show_workbench() if reason in (
            QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick) else None)
        self.tray.show()
        self.bridge.openRequested.connect(self.show_workbench)
        self.bridge.hideRequested.connect(self.hide_workbench)
        self.bridge.quitRequested.connect(self.quit)
        self.bridge.menuRequested.connect(lambda: self.menu.popup(QCursor.pos()))
        self.bridge.settingsChanged.connect(self.sync_settings)
        self.bridge.petMoved.connect(lambda: self.remember("pet", self.pet_window))
        self.bridge.notification.connect(lambda title, text: self.tray.showMessage(title, text))
        self.sync_settings()
        self.geometry_timer = QTimer(interval=650, singleShot=True)
        self.geometry_timer.timeout.connect(lambda: self.remember("main", self.main_window))
        for signal in (self.main_window.xChanged, self.main_window.yChanged,
                       self.main_window.widthChanged, self.main_window.heightChanged):
            signal.connect(lambda *_: self.geometry_timer.start())
        self.restore("main", self.main_window)
        self.restore("pet", self.pet_window)
        app.screenAdded.connect(self.screens_changed)
        app.screenRemoved.connect(self.screens_changed)
        for screen in app.screens():
            screen.availableGeometryChanged.connect(self.screens_changed)
        if test_connection:
            QTimer.singleShot(0, lambda: self.bridge.connectBackend(
                self.bridge.settings["distro"], self.bridge.settings["projectRoot"]))

    def _qml_warning(self, errors):
        self.qml_errors.extend(error.toString() for error in errors)
        for error in errors:
            logging.warning("QML: %s", error.toString())

    def sync_settings(self):
        self.dnd_action.setChecked(self.bridge.settings["doNotDisturb"])
        self.pet_action.setChecked(self.bridge.settings["petVisible"])

    def show_workbench(self):
        if not self._quitting:
            self.main_window.showNormal()
            self.clamp(self.main_window)
            self.main_window.raise_()
            self.main_window.requestActivate()

    def hide_workbench(self):
        if QSystemTrayIcon.isSystemTrayAvailable() or self.bridge.settings["petVisible"]:
            self.main_window.hide()
        else:
            self.quit()

    def clamp(self, window: QQuickWindow):
        center = QPoint(window.x() + window.width() // 2, window.y() + window.height() // 2)
        screen = self.app.screenAt(center) or self.app.primaryScreen()
        if not screen:
            return
        area = screen.availableGeometry()
        frame = window.frameMargins()
        width = min(window.width(), max(1, area.width() - frame.left() - frame.right()))
        height = min(window.height(), max(1, area.height() - frame.top() - frame.bottom()))
        window.resize(width, height)
        window.setPosition(max(area.left() + frame.left(), min(window.x(), area.right() - width - frame.right() + 1)),
                           max(area.top() + frame.top(), min(window.y(), area.bottom() - height - frame.bottom() + 1)))

    def restore(self, key, window):
        saved = self.bridge.positions.get(key, {})
        if all(isinstance(saved.get(k), int) for k in ("x", "y")):
            if key == "main" and all(isinstance(saved.get(k), int) for k in ("width", "height")):
                window.resize(max(360, saved["width"]), max(320, saved["height"]))
            window.setPosition(saved["x"], saved["y"])
        elif self.app.primaryScreen():
            area = self.app.primaryScreen().availableGeometry()
            window.setPosition(area.right() - window.width() - 30, area.bottom() - window.height() - 25) if key == "pet" else window.setPosition(
                area.x() + (area.width() - window.width()) // 2, area.y() + (area.height() - window.height()) // 2)
        self.clamp(window)

    def remember(self, key, window):
        if window.visibility() in (QQuickWindow.Visibility.Minimized, QQuickWindow.Visibility.Maximized, QQuickWindow.Visibility.FullScreen):
            return
        self.clamp(window)
        self.bridge.positions[key] = {"x": window.x(), "y": window.y(), "width": window.width(), "height": window.height()}
        self.bridge.persist()

    def screens_changed(self, *_):
        self.clamp(self.main_window)
        self.clamp(self.pet_window)

    def quit(self):
        if self._quitting:
            return
        self._quitting = True
        self.geometry_timer.stop()
        self.remember("main", self.main_window)
        self.remember("pet", self.pet_window)
        self.main_window.hide()
        self.pet_window.hide()
        self.tray.hide()
        self.bridge.shutdown()  # App quits only after the bounded worker has finished.

    def dispose(self):
        self.engine.deleteLater()
        QCoreApplication.sendPostedEvents(self.engine, QEvent.DeferredDelete)

    def smoke(self, expect_connection=False, result_path=None):
        self.smoke_timer = QTimer(interval=200)
        self.smoke_attempts = 0
        self.smoke_page = 0

        def check():
            self.smoke_attempts += 1
            if expect_connection and self.bridge.state["phase"] == "connecting" and self.smoke_attempts < 80:
                return
            if self.smoke_page < 5:
                self.main_window.setProperty("pageIndex", self.smoke_page)
                self.smoke_page += 1
                return  # Give each page a full event/render cycle before checking warnings.
            self.smoke_timer.stop()
            try:
                assert self.main_window and self.pet_window, "QML windows not created"
                for name in ("chatInput", "sendButton", "libraryQuery", "importButton", "taskDateInput",
                             "storagePreviewButton", "distroInput", "projectRootInput", "connectButton",
                             "alwaysOnTopSwitch", "doNotDisturbSwitch", "petVisibleSwitch", "refreshPlatformsButton",
                             "platformStart_qq", "platformStop_qq", "platformStart_bilibili", "platformStop_bilibili",
                             "platformStatus_qq", "platformStatus_bilibili", "bilibiliDryRun", "napCatButton",
                             "platformConfirmDialog", "storageTopicInput", "storagePrepareButton", "storagePlanLabel",
                             "storageBytesLabel", "storageOutputsText", "storageReviewedCheck", "storageCleanupButton",
                             "storagePrepareDialog", "storagePrepareConfirmButton", "storageCleanupDialog", "storageCleanupConfirmButton",
                             "taskCancelDialog", "taskCancelText"):
                    assert self.main_window.findChild(QObject, name) is not None, name
                assert self.main_window.findChild(QObject, "pageStack").property("count") == 5, "page count"
                assert self.main_window.findChild(QObject, "bilibiliDryRun").property("checked"), "dry run default"
                assert not self.main_window.findChild(QObject, "storageReviewedCheck").property("checked"), "review must be explicit"
                assert not self.main_window.findChild(QObject, "storageCleanupButton").property("enabled"), "unreviewed deletion disabled"
                assert self.pet_window.findChild(QObject, "petImage") is not None, "petImage"
                assert not self.qml_errors, "\n".join(self.qml_errors)
                if expect_connection:
                    assert self.bridge.state["connected"], self.bridge.state["error"]
                result = {"smoke": "ok", "pages": 5, "connected": self.bridge.state["connected"]}
            except AssertionError as error:
                result = {"smoke": "failed", "error": str(error)}
                self.exit_code = 1
            logging.info("Smoke test: %s", result)
            if result_path:
                try:
                    Path(result_path).write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
                except OSError:
                    self.exit_code = 1
                    logging.exception("Cannot write smoke-test result")
            if sys.stdout:
                print(json.dumps(result))
            self.quit()

        self.smoke_timer.timeout.connect(check)
        self.smoke_timer.start()


def main():
    parser = argparse.ArgumentParser(description="星灵 Windows 桌宠")
    parser.add_argument("--smoke-test", action="store_true", help="使用隔离配置检查 QML，不启动 WSL 或调用模型")
    parser.add_argument("--test-connection", metavar="JSON_FILE", help="测试专用：读取本机假服务的连接 JSON，不启动 WSL")
    parser.add_argument("--smoke-result", type=Path, help="将冒烟测试结果写入指定 JSON 文件")
    args = parser.parse_args()
    if args.smoke_result and not args.smoke_test:
        parser.error("--smoke-result requires --smoke-test")
    QQuickStyle.setStyle("Fusion")
    app = QApplication([sys.argv[0]])
    app.setOrganizationName("Sprite")
    app.setApplicationName("SpriteDesktop")
    app.setQuitOnLastWindowClosed(False)
    isolated = None
    if args.smoke_test or args.test_connection:
        # Test state stays beside the explicit fixture/result, never in real user settings.
        test_path = args.smoke_result or (Path(args.test_connection) if args.test_connection else None)
        parent = test_path.resolve().parent if test_path else Path(tempfile.gettempdir())
        parent.mkdir(parents=True, exist_ok=True)
        isolated = tempfile.TemporaryDirectory(prefix="smoke-", dir=parent)
        data_dir = Path(isolated.name)
    else:
        data_dir = Path(QStandardPaths.writableLocation(QStandardPaths.AppLocalDataLocation))
        data_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, handlers=[RotatingFileHandler(
        data_dir / "desktop.log", maxBytes=512 * 1024, backupCount=2, encoding="utf-8")])
    server_name = "sprite-desktop-" + hashlib.sha256(str(data_dir).encode()).hexdigest()[:20]
    lock = QLockFile(str(data_dir / "desktop.lock"))
    lock.setStaleLockTime(0)  # QLockFile checks real PIDs, including frozen executables.
    if not lock.tryLock(0):
        socket = QLocalSocket()
        socket.connectToServer(server_name)
        if socket.waitForConnected(500):
            socket.write(b"show")
            socket.waitForBytesWritten(500)
        else:
            QMessageBox.information(None, "星灵已在运行", "请从系统托盘打开工作台。")
        return 0
    QLocalServer.removeServer(server_name)
    server = QLocalServer(app)
    server.setSocketOptions(QLocalServer.UserAccessOption)
    server.listen(server_name)
    desktop = Desktop(app, data_dir, args.test_connection,
                      open_url=(lambda _url: False) if args.smoke_test or args.test_connection else None)

    def activate():
        while server.hasPendingConnections():
            socket = server.nextPendingConnection()
            socket.disconnectFromServer()
            socket.deleteLater()
        if desktop.main_window:
            desktop.show_workbench()

    server.newConnection.connect(activate)
    if args.smoke_test and desktop.main_window and desktop.pet_window:
        desktop.smoke(bool(args.test_connection), args.smoke_result)
    app.exec()
    server.close()
    lock.unlock()
    if args.smoke_test and args.smoke_result and not args.smoke_result.exists():
        args.smoke_result.write_text(json.dumps({"smoke": "failed", "errors": desktop.qml_errors}), encoding="utf-8")
    desktop.dispose()
    logging.shutdown()
    if isolated:
        isolated.cleanup()
    return desktop.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
