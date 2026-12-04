"""Qt bridge: GUI-only state, one serialized worker for all WSL/HTTP/file imports."""
import json
import logging
from datetime import date
from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import QObject, Property, QThread, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QFileDialog

if __package__:
    from .client import Client, PLATFORM_IDS, platform_snapshot, valid_plan_id
else:
    from client import Client, PLATFORM_IDS, platform_snapshot, valid_plan_id

DEFAULTS = {"distro": "Ubuntu-22.04", "projectRoot": "",
            "alwaysOnTop": True, "doNotDisturb": False, "petVisible": True}


class Worker(QObject):
    completed = Signal(str, object, str)

    def __init__(self, client):
        super().__init__()
        self.client = client

    @Slot(str, object)
    def execute(self, operation, data):
        try:
            self.completed.emit(operation, self.client.execute(operation, data), "")
        except Exception as error:
            logging.warning("Desktop operation failed: %s (%s)", operation, type(error).__name__)
            self.completed.emit(operation, None, self.client.safe_error(error))

    @Slot()
    def close(self):
        self.client.close()


class Bridge(QObject):
    stateChanged = Signal()
    settingsChanged = Signal()
    messagesChanged = Signal()
    tasksChanged = Signal()
    libraryChanged = Signal()
    previewChanged = Signal()
    distrosChanged = Signal()
    platformsChanged = Signal()
    dispatch = Signal(str, object)
    openRequested = Signal()
    hideRequested = Signal()
    quitRequested = Signal()
    petMoved = Signal()
    menuRequested = Signal()
    notification = Signal(str, str)
    shutdownReady = Signal()

    def __init__(self, data_dir, test_connection=None, open_url=None):
        super().__init__()
        self.data_dir = Path(data_dir)
        self.config_path = self.data_dir / "settings.json"
        self._settings = dict(DEFAULTS)
        self.positions = {}
        try:
            saved = json.loads(self.config_path.read_text("utf-8"))
            for key, default in DEFAULTS.items():
                if isinstance(saved.get(key), type(default)):
                    self._settings[key] = saved[key]
            self.positions = saved.get("positions", {}) if isinstance(saved.get("positions"), dict) else {}
        except (OSError, ValueError, AttributeError):
            pass
        self._state = {"phase": "disconnected", "statusText": "尚未连接", "error": "", "notice": "",
                       "summary": {}, "running": 0}
        self._messages, self._tasks, self._documents, self._hits, self._distros = [], [], [], [], []
        self._preview, self._pending, self._tracking = {}, {}, {}
        self._storage_tasks = {}
        self._storage_reviewed = False
        self._storage_revision = 0
        self._storage_preview_current = False
        self._owned = set()
        self._platforms = platform_snapshot({})["items"]
        self._auth_events = set()
        self._open_url = open_url if open_url is not None else QDesktopServices.openUrl
        self._query = ""
        self._closing = False
        self._session = str(uuid4())
        self.client = Client(data_dir, test_connection)
        self.thread = QThread(self)
        self.worker = Worker(self.client)
        self.worker.moveToThread(self.thread)
        self.dispatch.connect(self.worker.execute)
        self.worker.completed.connect(self._completed)
        self.thread.finished.connect(self.worker.close)
        self.thread.finished.connect(self.worker.deleteLater)
        self.thread.finished.connect(self.shutdownReady)
        self.thread.start()
        self.poll_timer = QTimer(self, interval=2500)
        self.poll_timer.timeout.connect(self._poll)

    @Property("QVariantMap", notify=stateChanged)
    def state(self):
        return dict(self._state, connected=self._state["phase"] == "connected",
                    busy=list(self._pending), submitting="chat" in self._pending)

    @Property("QVariantMap", notify=settingsChanged)
    def settings(self):
        return dict(self._settings)

    @Property("QVariantList", notify=messagesChanged)
    def messages(self):
        return self._messages

    @Property("QVariantList", notify=tasksChanged)
    def tasks(self):
        return self._tasks

    @Property("QVariantList", notify=libraryChanged)
    def documents(self):
        return self._documents

    @Property("QVariantList", notify=libraryChanged)
    def searchHits(self):
        return self._hits

    @Property("QVariantList", notify=distrosChanged)
    def distros(self):
        return self._distros

    @Property("QVariantMap", notify=previewChanged)
    def preview(self):
        return self._preview

    @Property("QVariantMap", notify=stateChanged)
    def storage(self):
        plan_id = self._preview.get("plan_id")
        plan_id = plan_id if valid_plan_id(plan_id) else ""
        candidates = self._preview.get("candidates")
        count = len(candidates) if isinstance(candidates, list) else 0
        reclaimable = self._preview.get("reclaimable_bytes", 0)
        reclaimable = reclaimable if type(reclaimable) is int and reclaimable >= 0 else 0
        busy = bool(self._storage_tasks) or any(op in self._pending for op in ("retention_prepare", "retention_cleanup"))
        available = (self.state["connected"] and self._storage_preview_current and bool(plan_id)
                     and count > 0 and not busy and "preview" not in self._pending)
        return {"plan_id": plan_id, "revision": self._storage_revision, "reviewed": self._storage_reviewed,
                "candidate_count": count, "reclaimable_bytes": reclaimable, "busy": busy,
                "reviewable": available, "can_cleanup": available and self._storage_reviewed}

    @Property("QVariantList", notify=platformsChanged)
    def platforms(self):
        return self._platforms

    def persist(self):
        try:
            temporary = self.config_path.with_suffix(".tmp")
            temporary.write_text(json.dumps(dict(self._settings, positions=self.positions), ensure_ascii=False), "utf-8")
            temporary.replace(self.config_path)
        except OSError:
            self._state["notice"] = "无法保存偏好设置，请检查用户数据目录权限"
            self.stateChanged.emit()

    def _submit(self, operation, data=None, require_connection=True):
        if self._closing or operation in self._pending:
            return False
        if require_connection and not self.state["connected"]:
            self._state["notice"] = "请先在设置页连接 WSL 后端"
            self.stateChanged.emit()
            return False
        self._pending[operation] = data or {}
        self.stateChanged.emit()
        self.dispatch.emit(operation, data or {})
        return True

    @Slot(str, str)
    def connectBackend(self, distro, root):
        if self._pending or self._closing:
            return
        self._settings.update(distro=distro.strip(), projectRoot=root.strip())
        self.persist()
        self.settingsChanged.emit()
        self._state.update(phase="connecting", statusText="连接中…", error="", notice="")
        self._invalidate_storage()
        self.poll_timer.stop()
        self._set_platforms({})
        self._submit("connect", dict(self._settings), False)

    @Slot()
    def listDistros(self):
        self._submit("distros", require_connection=False)

    @Slot()
    def refresh(self):
        self._poll()
        self.loadLibrary(self._query)

    @Slot()
    def _poll(self):
        if not self._pending and self.state["connected"]:
            self._submit("poll", {"tracking": list(dict.fromkeys([*self._tracking, *self._storage_tasks]))})

    @Slot()
    def refreshPlatforms(self):
        self._submit("platforms")

    def _platform_action(self, platform_id, action, dry_run=True):
        if platform_id not in PLATFORM_IDS or "platform:" + platform_id in self._pending:
            return
        item = next(item for item in self._platforms if item["id"] == platform_id)
        if not item["can_" + action]:
            self._state["notice"] = "当前平台状态不允许此操作，请刷新状态后重试"
            self.stateChanged.emit()
            return
        self._submit("platform:" + platform_id, {"action": action, "confirm": True, "dry_run": dry_run})

    @Slot(str, bool)
    def startPlatform(self, platform_id, dry_run):
        self._platform_action(platform_id, "start", dry_run)

    @Slot(str)
    def stopPlatform(self, platform_id):
        self._platform_action(platform_id, "stop")

    @Slot()
    def openNapCat(self):
        try:
            opened = self._open_url(QUrl("http://127.0.0.1:6099/webui"))
        except Exception:
            opened = False
        if not opened:
            self._state["notice"] = "无法打开 NapCat 管理页，请点击管理页按钮重试，或手动访问 http://127.0.0.1:6099/webui"
            self.stateChanged.emit()

    def _set_platforms(self, result):
        snapshot = platform_snapshot(result)
        if self._platforms != snapshot["items"]:
            self._platforms = snapshot["items"]
            self.platformsChanged.emit()
        if snapshot["error"]:
            self._state["notice"] = snapshot["error"]
        for item in self._platforms:
            event = item["auth_event"]
            if item["id"] == "qq" and item["state"] == "auth_required" and event and event not in self._auth_events:
                self._auth_events.add(event)
                self.openNapCat()

    @Slot(str)
    def loadLibrary(self, query):
        self._query = query
        self._submit("library", {"query": query})

    @Slot(str)
    def sendChat(self, text):
        text = text.strip()
        if not text or len(text) > 12000 or not self.state["connected"] or "chat" in self._pending:
            return
        self._messages.append({"role": "user", "text": text, "status": "sent", "sources": []})
        request_id = uuid4().hex
        self._messages.append({"role": "assistant", "text": "正在思考…", "status": "pending",
                               "sources": [], "prompt": text, "taskId": "", "requestId": request_id})
        self.messagesChanged.emit()
        self._submit("chat", {"text": text, "session_id": self._session, "request_id": request_id,
                              "index": len(self._messages) - 1})

    @Slot(int)
    def retryChat(self, index):
        if not 0 <= index < len(self._messages) or "chat" in self._pending or not self.state["connected"]:
            return
        message = self._messages[index]
        if message.get("status") != "failed":
            return
        if message.get("taskId"):
            message["requestId"] = uuid4().hex
        message.update(text="正在重新提交…", status="pending", sources=[], taskId="")
        self.messagesChanged.emit()
        self._submit("chat", {"text": message["prompt"], "session_id": self._session,
                              "request_id": message["requestId"], "index": index})

    @Slot(str, str)
    def newTask(self, kind, day):
        if kind not in ("digest", "ingest", "paper"):
            return
        payload = {"kind": kind}
        if day.strip():
            try:
                payload["date"] = date.fromisoformat(day.strip()).isoformat()
            except ValueError:
                self._state["notice"] = "日期格式应为 YYYY-MM-DD"
                self.stateChanged.emit()
                return
        self._submit("task", payload)

    @Slot(str)
    def cancelTask(self, task_id):
        """请求取消后台任务。协作式：在安全点生效，已完成的部分保留。"""
        if not self.state["connected"]:
            return
        self._submit("cancel", {"id": str(task_id)})

    @Slot(str, bool)
    def pinDocument(self, document_id, pinned):
        self._submit("pin", {"id": document_id, "pinned": pinned})

    def _invalidate_storage(self):
        # A monotonic revision also invalidates dialogs after A -> B -> A or reconnect.
        self._storage_revision += 1
        self._storage_reviewed = False
        self._storage_preview_current = False

    @Slot()
    def previewStorage(self):
        self._submit("preview")

    @Slot(bool)
    def setStorageReviewed(self, reviewed):
        self._storage_reviewed = reviewed is True and self.storage["reviewable"]
        self.stateChanged.emit()

    @Slot(str)
    def prepareStorage(self, topic):
        if not self.state["connected"] or self.storage["busy"] or "preview" in self._pending:
            return
        self._invalidate_storage()
        self._submit("retention_prepare", {"confirm": True, "topic": topic})

    @Slot(str, int, bool)
    def cleanupStorage(self, plan_id, revision, reviewed):
        snapshot = self.storage
        if (reviewed is not True or not snapshot["can_cleanup"] or plan_id != snapshot["plan_id"]
                or revision != snapshot["revision"]):
            self._state["notice"] = "清理计划已变化、连接中断或尚未核对；请刷新预览并重新确认"
            self.stateChanged.emit()
            return
        self._invalidate_storage()
        self._submit("retention_cleanup", {"confirm": True, "reviewed": reviewed, "plan_id": plan_id})

    @Slot()
    def chooseImport(self):
        if not self.state["connected"] or "import" in self._pending:
            return
        path, _ = QFileDialog.getOpenFileName(None, "导入单个文档（最大 20 MiB）", "", "知识文档 (*.pdf *.md *.txt)")
        if path:
            self._submit("import", {"path": path})

    @Slot("QVariantList")
    def importUrls(self, urls):
        if len(urls) != 1 or not QUrl(urls[0]).isLocalFile():
            self._state["notice"] = "请拖入单个本地 PDF、MD 或 TXT 文件；不支持文件夹"
            self.stateChanged.emit()
            return
        self._submit("import", {"path": QUrl(urls[0]).toLocalFile()})

    @Slot(str, bool)
    def setOption(self, key, enabled):
        if key in ("alwaysOnTop", "doNotDisturb", "petVisible"):
            self._settings[key] = enabled
            self.persist()
            self.settingsChanged.emit()

    @Slot()
    def openWorkbench(self):
        self.openRequested.emit()

    @Slot()
    def hideWorkbench(self):
        self.hideRequested.emit()

    @Slot()
    def requestQuit(self):
        self.quitRequested.emit()

    @Slot()
    def rememberPet(self):
        self.petMoved.emit()

    @Slot()
    def showPetMenu(self):
        self.menuRequested.emit()

    @Slot()
    def clearNotice(self):
        self._state["notice"] = ""
        self.stateChanged.emit()

    def _apply_task(self, task):
        task_id, status = str(task.get("id", "")), task.get("status", "queued")
        if task_id in self._tracking:
            message = self._messages[self._tracking[task_id]]
            old = dict(message)
            if status == "succeeded":
                result = task.get("result") or {}
                answer = result.get("answer")
                message.update(status="succeeded" if isinstance(answer, str) and answer else "failed",
                    text=answer if isinstance(answer, str) and answer else "任务已完成，但后端未返回回答。",
                    sources=result.get("sources") or [])
            elif status == "failed":
                message.update(status="failed", text=task.get("error") or "任务失败，请重试")
            else:
                message.update(status="pending", text=task.get("progress") or ("正在排队…" if status == "queued" else "正在思考…"))
            if status in ("succeeded", "failed"):
                self._tracking.pop(task_id, None)
            if old != message:
                self.messagesChanged.emit()
        if task_id in self._storage_tasks and status == "running" and task.get("progress"):
            # 整理任务可能持续数小时：把后端的真实进度（第N篇/第N段）带到界面上
            self._state["notice"] = str(task["progress"])
            self.stateChanged.emit()
        if task_id in self._storage_tasks and status == "failed" and "用户取消" in (task.get("error") or ""):
            self._storage_tasks.pop(task_id, None)
            self._invalidate_storage()
            self._state["notice"] = "整理已取消；已生成的详细稿保留，未处理的资料未改动。"
            self.stateChanged.emit()
            self.previewStorage()
            return
        if task_id in self._storage_tasks and status in ("succeeded", "failed"):
            self._storage_tasks.pop(task_id)
            self._invalidate_storage()
            self.previewStorage()
            if status == "failed":
                self._state["notice"] = task.get("error") or "知识整理或清理任务失败，请查看任务详情"
        if task_id in self._owned and status in ("succeeded", "failed"):
            self._owned.discard(task_id)
            if not self._settings["doNotDisturb"]:
                self.notification.emit("星灵 · 任务" + ("完成" if status == "succeeded" else "失败"), "打开工作台查看结果")
            self.loadLibrary(self._query)

    @Slot(str, object, str)
    def _completed(self, operation, result, error):
        context = self._pending.pop(operation, {})
        if self._closing:
            return
        if error:
            if operation in ("connect", "poll", "preview", "retention_prepare", "retention_cleanup"):
                self._invalidate_storage()
            if operation in ("connect", "poll"):
                self._state.update(phase="error", statusText="连接失败", error=error, running=0)
                self._set_platforms({"error": error})
                self.poll_timer.stop()
                for index in self._tracking.values():
                    self._messages[index].update(status="waiting", text="连接中断。重新连接后会继续查询原任务，不会自动重复提交。")
                if self._tracking:
                    self.messagesChanged.emit()
            if operation.startswith("platform:"):
                platform_id = operation.removeprefix("platform:")
                self._set_platforms({"items": [item if item["id"] != platform_id else
                    {"id": platform_id, "message": error} for item in self._platforms]})
            self._state["notice"] = error
            if operation == "chat":
                self._messages[context["index"]].update(status="failed", text=error + "。重试会先查询原请求，不会重复创建已受理的任务。")
                self.messagesChanged.emit()
        elif operation in ("connect", "poll"):
            summary = result.get("status", {})
            self._state.update(phase="connected", statusText="运行中", error="", summary=summary,
                               running=summary.get("running_tasks", 0))
            if operation == "connect":
                self._state["notice"] = "已安全连接本机 WSL 服务"
                self.poll_timer.start()
                self.loadLibrary(self._query)
                self.previewStorage()
            else:
                tasks = result.get("tasks") or []
                if tasks != self._tasks:
                    self._tasks = tasks
                    self.tasksChanged.emit()
                for task in tasks:
                    self._apply_task(task)
            self._set_platforms(result.get("platforms", {}))
        elif operation == "platforms" or operation.startswith("platform:"):
            self._set_platforms(result)
        elif operation == "distros":
            self._distros = result
            self.distrosChanged.emit()
        elif operation == "library":
            self._documents, self._hits = result["documents"], result["hits"]
            self.libraryChanged.emit()
            if self._query != context.get("query", ""):
                self.loadLibrary(self._query)
        elif operation == "preview":
            fields = ("plan_id", "candidates", "protected", "retained_outputs", "reclaimable_bytes", "warnings")
            if any(self._preview.get(key) != result.get(key) for key in fields):
                self._invalidate_storage()
            self._preview = result
            self._storage_preview_current = self.state["connected"]
            self.previewChanged.emit()
        elif operation == "pin":
            self.loadLibrary(self._query)
        elif operation in ("chat", "task", "import", "retention_prepare", "retention_cleanup"):
            task = result.get("task") or {}
            task_id = str(task.get("id") or "")
            if task_id:
                self._owned.add(task_id)
                if operation in ("retention_prepare", "retention_cleanup"):
                    self._storage_tasks[task_id] = operation
                if operation == "chat":
                    self._messages[context["index"]]["taskId"] = task_id
                    self._tracking[task_id] = context["index"]
                self._state["notice"] = "任务已提交；可在任务页查看进度"
                self._apply_task(task)
            else:
                self._state["notice"] = "后端未返回任务编号，请先检查任务列表再重试"
                if operation == "chat":
                    self._messages[context["index"]].update(status="failed", text=self._state["notice"])
                    self.messagesChanged.emit()
            self._poll()
        self.stateChanged.emit()

    def shutdown(self):
        if self._closing:
            return
        self._closing = True
        self.poll_timer.stop()
        self.client.cancelled.set()  # Thread-safe cancellation; network operations have finite timeouts.
        self.thread.requestInterruption()
        self.thread.quit()
