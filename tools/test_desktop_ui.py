import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlsplit
from unittest.mock import Mock

from PySide6.QtCore import QObject, QPointF, Qt, QUrl
from PySide6.QtQuickControls2 import QQuickStyle
from PySide6.QtQml import QQmlEngine, QQmlExpression
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

sys.path.insert(0, str(Path(__file__).resolve().parent / "desktop"))
from app import Desktop


class Fixture(BaseHTTPRequestHandler):
    jobs = []
    requests = []
    pinned = False
    fail_chat = False
    fail_status = False
    fail_chat_response = False
    storage_code = 200
    storage_preview = {"usage": {"total_bytes": 8192}, "candidates": [], "reclaimable_bytes": 0,
                       "automatic_deletion": False, "notes": ["纯内存 fixture；不读写任何真实原件。"]}
    platform_code = 200
    platform_gate = threading.Event()
    platforms = [{"id": platform_id, "state": "stopped", "running": False, "pids": [],
                  "message": "离线平台 fixture", "auth_event": "", "can_start": True, "can_stop": False}
                 for platform_id in ("qq", "bilibili")]

    @staticmethod
    def plan(plan_id):
        return {"plan_id": plan_id, "usage": {"total_bytes": 8192}, "automatic_deletion": False,
                "candidates": [
                    {"name": "papers/absorbed/fixture.pdf", "size_bytes": 2048, "kind": "pdf", "reason": "详细知识稿完整覆盖"},
                    {"name": "archive/fixture.md", "size_bytes": 1024, "kind": "note", "reason": "原笔记全文已保留在综述附录"}],
                "protected": [{"name": "papers/absorbed/incomplete.pdf", "reason": "公式与图表提取不全，保留原件"}],
                "retained_outputs": ["knowledge/papers/fixture-detail.md", "knowledge/reviews/fixture-review.md"],
                "reclaimable_bytes": 3072, "notes": ["纯内存计划；测试不会删除磁盘文件。"]}

    def log_message(self, *args):
        pass

    def handle_api(self):
        if self.headers.get("Authorization") != "Bearer fixture-token":
            self.send_response(401)
            self.end_headers()
            return
        parsed = urlsplit(self.path)
        path = parsed.path
        if path == "/v1/status" and type(self).fail_status:
            self.send_response(503)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"]))) if self.command == "POST" else {}
        type(self).requests.append((self.command, path, body))
        docs = [{"id": "a" * 32, "title": "CUDA / vLLM 验证笔记", "kind": "paper",
                 "path": "archive/2026-12-03_test.md", "source_id": "fixture:1", "archived": True,
                 "pinned": type(self).pinned, "size_bytes": 1024, "updated_at": 1796284800}]
        query = parse_qs(parsed.query).get("q", [""])[0]
        if query == "no-match":
            docs = []
        hit = {"document_id": "a" * 32, "title": "CUDA / vLLM 验证笔记", "file": "archive/test.md",
               "section": "测试来源", "text": "这是离线界面测试数据，不是真实模型回答。", "score": 1}
        code = 200
        if path == "/v1/status":
            result = {"version": "0.2.0", "name": "fixture", "ready": True, "running_tasks": 0,
                      "knowledge": {"documents": 1, "archived_documents": 1, "chunks": 3, "paper_documents": 1},
                      "storage": {"total_bytes": 1024, "pdf_bytes": 0, "report_bytes": 1024, "subtitle_bytes": 0}}
        elif path == "/v1/platforms" or path.startswith("/v1/platforms/"):
            code = type(self).platform_code
            result = {"items": self.platforms} if code == 200 else {"error": "fixture platform unavailable"}
            if self.command == "POST" and code == 200:
                platform_id, action = path.split("/")[-2:]
                if platform_id not in ("qq", "bilibili") or action not in ("start", "stop") or body.get("confirm") is not True:
                    code, result = 400, {"error": "invalid platform request"}
                elif not self.platform_gate.wait(8):
                    code, result = 503, {"error": "fixture gate timed out"}
                else:
                    item = next(item for item in self.platforms if item["id"] == platform_id)
                    item.update(state="starting" if action == "start" else "stopped", running=action == "start",
                                pids=[1111 if platform_id == "qq" else 2222] if action == "start" else [],
                                message="离线启动已受理" if action == "start" else "离线停止完成",
                                auth_event="", can_start=action == "stop", can_stop=action == "start")
        elif path == "/v1/documents":
            result = {"items": docs}
        elif path == "/v1/search":
            result = {"hits": [hit] if docs else []}
        elif path.endswith("/pin"):
            type(self).pinned = body["pinned"]
            result = {"ok": True}
        elif path == "/v1/storage/preview":
            result = type(self).storage_preview
        elif path in ("/v1/storage/prepare", "/v1/storage/cleanup") and self.command == "POST":
            code = type(self).storage_code
            if code != 200:
                result = {"error": "fixture 计划校验失败：原件已变化，拒绝删除"}
            elif (body.get("confirm") is not True or
                  (path.endswith("prepare") and (set(body) != {"confirm", "topic"} or not isinstance(body.get("topic"), str))) or
                  (path.endswith("cleanup") and (set(body) != {"confirm", "reviewed", "plan_id"} or
                   body.get("reviewed") is not True or not body.get("plan_id") or
                   body.get("plan_id") != type(self).storage_preview.get("plan_id")))):
                code, result = 400, {"error": "invalid retention request"}
            else:
                task = {"id": f"{len(self.jobs) + 1:032x}", "kind": "retention_" + path.rsplit("/", 1)[-1],
                        "status": "running", "progress": "纯内存任务；等待测试完成", "error": "", "result": None}
                self.jobs.insert(0, task)
                result = {"task": task}
        elif path in ("/v1/chat", "/v1/import") or path == "/v1/tasks" and self.command == "POST":
            kind = "chat" if path.endswith("chat") else "import" if path.endswith("import") else body["kind"]
            failed = kind == "chat" and type(self).fail_chat
            task = next((t for t in self.jobs if kind == "chat" and t.get("request_id") == body["request_id"]), None)
            if task is None:
                task = {"id": f"{len(self.jobs) + 1:032x}", "kind": kind,
                        "status": "failed" if failed else "succeeded", "created_at": "2026-12-03",
                        "updated_at": "2026-12-03", "progress": "已完成", "error": "模拟模型暂时不可用" if failed else "",
                        "request_id": body.get("request_id"),
                        "result": None if failed else {"answer": "离线测试回答：KV Cache 减少重复计算 [1]。", "sources": [hit]}}
                self.jobs.insert(0, task)
            if kind == "chat" and type(self).fail_chat_response:
                type(self).fail_chat_response = False
                self.close_connection = True
                return
            result = {"task": task}
        elif path == "/v1/tasks":
            result = {"tasks": self.jobs}
        else:
            result = {"task": next(t for t in self.jobs if t["id"] == path.rsplit("/", 1)[-1])}
        encoded = json.dumps(result).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    do_GET = handle_api
    do_POST = handle_api


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--screenshots", type=Path, required=True)
    args = parser.parse_args()
    args.screenshots.mkdir(parents=True, exist_ok=True)
    QQuickStyle.setStyle("Fusion")
    app = QApplication([sys.argv[0]])
    app.setQuitOnLastWindowClosed(False)
    Fixture.platform_gate.set()
    server = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    with tempfile.TemporaryDirectory(prefix="sprite-ui-test-", dir=args.screenshots.resolve()) as directory:
        root = Path(directory)
        (root / "settings.json").write_text(json.dumps({"distro": "Ubuntu-22.04", "projectRoot": "/fixture/project"}))
        connection = root / "connection.json"
        connection.write_text(json.dumps({"url": f"http://127.0.0.1:{server.server_port}", "token": "fixture-token"}))
        open_url = Mock(return_value=True)
        desktop = Desktop(app, root, str(connection), open_url=open_url)

        def wait(condition, label, timeout=12):
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                app.processEvents()
                if condition():
                    return
                QTest.qWait(30)
            raise AssertionError(label)

        def find(name, required=True):
            script = '''(function(name) {
                let seen = [];
                function visit(node) {
                    if (!node || seen.indexOf(node) >= 0) return null;
                    seen.push(node);
                    if (node.objectName === name) return node;
                    let lists = [node.data || [], node.children || [], [node.contentItem]];
                    for (let list of lists) for (let child of list) {
                        let found = visit(child);
                        if (found) return found;
                    }
                    return null;
                }
                return visit(this);
            }).call(this, ''' + json.dumps(name) + ")"
            expression = QQmlExpression(QQmlEngine.contextForObject(desktop.main_window), desktop.main_window, script)
            item, _ = expression.evaluate()
            if expression.hasError():
                raise AssertionError(expression.error().toString())
            if item is not None:
                QQmlEngine.setObjectOwnership(item, QQmlEngine.CppOwnership)
            if item is None and required:
                raise AssertionError(f"missing UI object: {name}")
            return item

        def click(name):
            wait(lambda: find(name, False) is not None, "UI item not created: " + name)
            item = find(name)
            if not item.property("enabled"):
                raise AssertionError(f"disabled UI object: {name}")
            point = item.mapToScene(QPointF(item.width() / 2, item.height() / 2)).toPoint()
            QTest.mouseClick(desktop.main_window, Qt.LeftButton, Qt.NoModifier, point)
            QTest.qWait(150)

        def shot(name):
            QTest.qWait(250)
            if not desktop.main_window.grabWindow().save(str(args.screenshots / f"{name}.png")):
                raise AssertionError("screenshot failed")

        def storage_posts():
            return [(path, body) for method, path, body in Fixture.requests
                    if method == "POST" and path.startswith("/v1/storage/")]

        def storage_click(name):
            # Storage follows the task list; scroll real controls into the viewport.
            QTest.qWait(80)
            item = find(name)
            flickable = find("tasksScroll").property("contentItem")
            y = item.mapToItem(flickable, QPointF(0, 0)).y()
            limit = max(0, flickable.property("contentHeight") - flickable.height())
            flickable.setProperty("contentY", min(limit, max(0, flickable.property("contentY") + y - 24)))
            QTest.qWait(100)
            click(name)

        def refresh_storage(snapshot):
            wait(lambda: not desktop.bridge.state["busy"], "storage refresh busy")
            Fixture.storage_preview = snapshot
            desktop.bridge.previewStorage()
            wait(lambda: not desktop.bridge.state["busy"], "storage preview pending")
            assert desktop.bridge.preview == snapshot

        def finish_storage(kind, snapshot, error=""):
            task = next(task for task in Fixture.jobs if task["kind"] == kind and task["status"] == "running")
            Fixture.storage_preview = snapshot
            task.update(status="failed" if error else "succeeded", error=error,
                        progress="", result=None if error else {"offline": True})
            before = len(Fixture.requests)
            poll_platforms()
            requested = [path for method, path, _ in Fixture.requests[before:] if method == "GET"]
            assert "/v1/storage/preview" in requested, "terminal storage task must refresh preview"
            assert "/v1/documents" in requested, "terminal storage task must refresh library"
            assert desktop.bridge.preview == snapshot
            assert not desktop.bridge.storage["busy"]
            index = next(i for i, item in enumerate(desktop.bridge.tasks) if item["id"] == task["id"])
            assert find("taskKind_" + str(index)).property("text") == (
                "知识整理" if kind == "retention_prepare" else "原件清理")

        def platform_posts():
            return [(path, body) for method, path, body in Fixture.requests
                    if method == "POST" and path.startswith("/v1/platforms/")]

        def poll_platforms():
            wait(lambda: not desktop.bridge.state["busy"], "platform polling busy")
            desktop.bridge._poll()
            wait(lambda: not desktop.bridge.state["busy"], "platform polling failed")

        def publish_platform(platform_id, state, **values):
            item = next(item for item in Fixture.platforms if item["id"] == platform_id)
            item.update(state=state, auth_event="", message="离线状态：" + state,
                        can_start=state in ("stopped", "failed"), can_stop=state not in ("stopped", "failed"))
            item.update(values)
            poll_platforms()

        try:
            assert desktop.main_window.property("pageIndex") == 4
            assert find("pageStack").property("count") == 5
            assert find("platformStatus_qq").property("text") == "未获取"
            assert not find("platformStart_qq").property("enabled")
            wait(lambda: desktop.bridge.state["connected"], "mock connection failed")
            wait(lambda: len(desktop.bridge.documents) == 1, "library failed")
            desktop.bridge.setOption("doNotDisturb", True)
            desktop.main_window.show()
            QTest.qWaitForWindowExposed(desktop.main_window)
            shot("settings")
            click("navChat")
            assert desktop.main_window.property("pageIndex") == 0
            find("chatInput").setProperty("text", "Explain KV Cache")
            click("sendButton")
            wait(lambda: desktop.bridge.messages[-1]["status"] == "succeeded", "chat failed")
            wait(lambda: find("sourceToggle_1", False) is not None, "citation missing")
            click("sourceToggle_1")
            shot("chat")
            Fixture.fail_chat = True
            find("chatInput").setProperty("text", "Failure test")
            click("sendButton")
            wait(lambda: desktop.bridge.messages[-1]["status"] == "failed", "failure not shown")
            Fixture.fail_chat = False
            click("retryChat_3")
            wait(lambda: desktop.bridge.messages[-1]["status"] == "succeeded", "retry failed")
            failed_requests = [body for method, path, body in Fixture.requests if path == "/v1/chat"]
            assert failed_requests[-1]["request_id"] != failed_requests[-2]["request_id"]
            Fixture.fail_chat_response = True
            find("chatInput").setProperty("text", "Lost response test")
            click("sendButton")
            wait(lambda: desktop.bridge.messages[-1]["status"] == "failed", "lost response not shown")
            accepted = len(Fixture.jobs)
            click("retryChat_5")
            wait(lambda: desktop.bridge.messages[-1]["status"] == "succeeded", "lost response retry failed")
            assert len(Fixture.jobs) == accepted
            retried_requests = [body for method, path, body in Fixture.requests if path == "/v1/chat"]
            assert retried_requests[-1]["request_id"] == retried_requests[-2]["request_id"]
            click("navLibrary")
            wait(lambda: not desktop.bridge.state["busy"], "library busy")
            click("pinDocument_0")
            wait(lambda: desktop.bridge.documents[0]["pinned"], "pin failed")
            find("libraryQuery").setProperty("text", "CUDA")
            click("searchButton")
            wait(lambda: len(desktop.bridge.searchHits) == 1, "search failed")
            shot("library")
            find("libraryQuery").setProperty("text", "no-match")
            click("searchButton")
            wait(lambda: not desktop.bridge.documents and not desktop.bridge.searchHits, "empty search failed")
            imported = root / "imported.txt"
            imported.write_text("Fixture note", encoding="utf-8")
            desktop.bridge.importUrls([QUrl.fromLocalFile(str(imported)).toString()])
            wait(lambda: any(t["kind"] == "import" for t in Fixture.jobs), "import failed")
            click("navTasks")
            wait(lambda: not desktop.bridge.state["busy"], "tasks busy")
            before = len(Fixture.jobs)
            click("digestTaskButton")
            assert find("taskConfirmDialog").property("visible")
            assert len(Fixture.jobs) == before
            find("taskConfirmDialog").reject()
            assert len(Fixture.jobs) == before
            click("digestTaskButton")
            find("taskConfirmDialog").accept()
            wait(lambda: any(t["kind"] == "digest" for t in Fixture.jobs), "confirmed task not submitted")
            wait(lambda: not desktop.bridge.state["busy"], "task result busy")
            desktop.bridge.refresh()
            wait(lambda: any(t["kind"] == "digest" for t in desktop.bridge.tasks), "task result missing from UI")
            wait(lambda: not desktop.bridge.state["busy"], "retention tests busy")
            desktop.bridge.poll_timer.stop()
            assert not find("storageReviewedCheck").property("checked")
            assert not find("storageCleanupButton").property("enabled")
            legacy = Fixture.plan(None)
            legacy.pop("plan_id")
            refresh_storage(legacy)
            assert desktop.bridge.preview["automatic_deletion"] is False
            assert "无（旧版" in find("storagePlanLabel").property("text")
            assert "3072 字节" in find("storageBytesLabel").property("text")
            assert "knowledge/papers/fixture-detail.md" in find("storageOutputsText").property("text")
            assert "详细知识稿完整覆盖" in find("storageCandidate_0").property("text")
            assert "提取不全" in find("storageProtected_0").property("text")
            assert not find("storageReviewedCheck").property("enabled")
            assert not find("storageCleanupButton").property("enabled")
            desktop.bridge.cleanupStorage("a" * 32, desktop.bridge.storage["revision"], True)
            assert not storage_posts()
            refresh_storage(Fixture.plan(None))
            assert not find("storageCleanupButton").property("enabled")
            empty_plan = dict(Fixture.plan("e" * 32), candidates=[], reclaimable_bytes=0)
            refresh_storage(empty_plan)
            assert not find("storageReviewedCheck").property("enabled")
            assert not find("storageCleanupButton").property("enabled")

            find("storageTopicInput").setProperty("text", "创新与实验限制")
            storage_click("storagePrepareButton")
            assert find("storagePrepareDialog").property("visible")
            prepare_text = find("storagePrepareText").property("text")
            assert "模型费用" in prepare_text and "不会立即删除" in prepare_text and "不是筛选条件" in prepare_text
            find("storagePrepareDialog").reject()
            QTest.qWait(150)
            assert not storage_posts()
            storage_click("storagePrepareButton")
            # Accept the captured topic, not a later edit of the input behind the modal.
            find("storageTopicInput").setProperty("text", "不应偷换的主题")
            click("storagePrepareConfirmButton")
            wait(lambda: not desktop.bridge.state["busy"], "prepare submission pending")
            assert storage_posts() == [("/v1/storage/prepare", {"confirm": True, "topic": "创新与实验限制"})]
            assert desktop.bridge.storage["busy"]
            assert not find("storagePrepareButton").property("enabled")
            assert not find("storageCleanupButton").property("enabled")
            plan_a = Fixture.plan("a" * 32)
            finish_storage("retention_prepare", plan_a)
            assert not find("storageReviewedCheck").property("checked")
            assert not find("storageCleanupButton").property("enabled")
            before = len(storage_posts())
            desktop.bridge.cleanupStorage("a" * 32, desktop.bridge.storage["revision"], True)
            assert len(storage_posts()) == before, "bridge must independently require review"
            storage_click("storageReviewedCheck")
            assert find("storageReviewedCheck").property("checked")
            assert find("storageCleanupButton").property("enabled")
            revision = desktop.bridge.storage["revision"]
            refresh_storage(plan_a)
            assert desktop.bridge.storage["revision"] == revision
            assert find("storageReviewedCheck").property("checked"), "unchanged refresh should preserve explicit review"
            storage_click("storageCleanupButton")
            cleanup_text = find("storageCleanupText").property("text")
            assert "2 项" in cleanup_text and "3072 字节" in cleanup_text and "不可撤销" in cleanup_text
            assert "不进入垃圾桶" in cleanup_text and "不保留永久备份" in cleanup_text
            assert find("storageCleanupDialog").property("planId") == "a" * 32
            find("storageCleanupDialog").reject()
            QTest.qWait(150)
            assert len(storage_posts()) == before

            storage_click("storageCleanupButton")
            plan_b = Fixture.plan("b" * 32)
            refresh_storage(plan_b)
            assert not find("storageReviewedCheck").property("checked")
            assert not find("storageCleanupButton").property("enabled")
            assert not find("storageCleanupConfirmButton").property("enabled")
            assert find("storageCleanupDialog").property("planId") == "a" * 32
            assert "a" * 32 in find("storageCleanupText").property("text")
            # Even A -> B -> A cannot resurrect an already-invalidated confirmation.
            refresh_storage(plan_a)
            desktop.bridge.setStorageReviewed(True)
            assert not find("storageCleanupConfirmButton").property("enabled")
            desktop.bridge.cleanupStorage("a" * 32, revision, True)
            find("storageCleanupDialog").accept()
            QTest.qWait(150)
            assert len(storage_posts()) == before
            refresh_storage(plan_b)
            storage_click("storageReviewedCheck")
            storage_click("storageCleanupButton")
            changed_b = Fixture.plan("b" * 32)
            changed_b["candidates"][0]["size_bytes"] = 4096
            changed_b["reclaimable_bytes"] = 5120
            refresh_storage(changed_b)
            assert not find("storageReviewedCheck").property("checked")
            assert not find("storageCleanupConfirmButton").property("enabled")
            assert find("storageCleanupDialog").property("reclaimableBytes") == 3072
            assert "3072 字节" in find("storageCleanupText").property("text")
            find("storageCleanupDialog").accept()
            QTest.qWait(150)
            assert len(storage_posts()) == before
            storage_click("storageReviewedCheck")
            storage_click("storageCleanupButton")
            confirmed_plan = find("storageCleanupDialog").property("planId")
            confirmed_revision = find("storageCleanupDialog").property("revision")
            assert "5120 字节" in find("storageCleanupText").property("text")
            click("storageCleanupConfirmButton")
            wait(lambda: not desktop.bridge.state["busy"], "cleanup submission pending")
            assert storage_posts()[-1] == ("/v1/storage/cleanup", {"confirm": True, "reviewed": True, "plan_id": confirmed_plan})
            assert confirmed_plan == "b" * 32
            assert len(storage_posts()) == before + 1
            assert not find("storageReviewedCheck").property("checked")
            assert not find("storageCleanupButton").property("enabled")
            desktop.bridge.cleanupStorage(confirmed_plan, confirmed_revision, True)
            assert len(storage_posts()) == before + 1
            finish_storage("retention_cleanup", dict(plan_b, plan_id=None, candidates=[], reclaimable_bytes=0))
            assert not find("storageCleanupButton").property("enabled")

            refresh_storage(Fixture.plan("c" * 32))
            storage_click("storageReviewedCheck")
            storage_click("storageCleanupButton")
            Fixture.storage_code = 409
            click("storageCleanupConfirmButton")
            wait(lambda: not desktop.bridge.state["busy"], "validation rejection pending")
            assert "HTTP 409：fixture 计划校验失败：原件已变化，拒绝删除" in desktop.bridge.state["notice"]
            assert not find("storageReviewedCheck").property("checked")
            assert not find("storageCleanupButton").property("enabled")
            Fixture.storage_code = 200
            find("storageTopicInput").setProperty("text", "  ")
            storage_click("storagePrepareButton")
            assert find("storagePrepareDialog").property("topic") == "知识库整理"
            click("storagePrepareConfirmButton")
            wait(lambda: not desktop.bridge.state["busy"], "default prepare pending")
            assert storage_posts()[-1] == ("/v1/storage/prepare", {"confirm": True, "topic": "知识库整理"})
            finish_storage("retention_prepare", Fixture.plan(None), "fixture 提取不全：原件保留")
            assert desktop.bridge.state["notice"] == "fixture 提取不全：原件保留"
            assert not find("storageCleanupButton").property("enabled")

            refresh_storage(Fixture.plan("d" * 32))
            storage_click("storageReviewedCheck")
            storage_click("storageCleanupButton")
            before = len(storage_posts())
            Fixture.fail_status = True
            poll_platforms()
            assert not desktop.bridge.state["connected"]
            assert not find("storageReviewedCheck").property("checked")
            assert not find("storageCleanupConfirmButton").property("enabled")
            assert not find("storageCleanupButton").property("enabled")
            assert not find("storagePrepareButton").property("enabled")
            assert not find("storagePreviewButton").property("enabled")
            find("storageCleanupDialog").accept()
            QTest.qWait(150)
            assert len(storage_posts()) == before
            Fixture.fail_status = False
            desktop.bridge.connectBackend("fixture", "/fixture/project")
            wait(lambda: desktop.bridge.state["connected"] and not desktop.bridge.state["busy"], "retention reconnect failed")
            desktop.bridge.poll_timer.stop()
            assert not find("storageReviewedCheck").property("checked")
            assert not find("storageCleanupButton").property("enabled")
            assert len(storage_posts()) == before
            desktop.bridge.clearNotice()
            shot("tasks")
            click("navPlatforms")
            assert desktop.main_window.property("pageIndex") == 3
            assert find("bilibiliDryRun").property("checked")
            assert find("platformStatus_qq").property("text") == "已停止"
            assert not find("platformStop_qq").property("enabled")
            before = len(platform_posts())
            click("platformStart_qq")
            assert find("platformConfirmDialog").property("visible")
            assert "真实回复" in find("platformConfirmText").property("text")
            assert "退出桌宠不终止平台" in find("platformConfirmText").property("text")
            assert len(platform_posts()) == before
            find("platformConfirmDialog").reject()
            QTest.qWait(150)
            assert len(platform_posts()) == before
            Fixture.platform_gate.clear()
            click("platformStart_qq")
            find("platformConfirmDialog").accept()
            wait(lambda: len(platform_posts()) == before + 1, "QQ start not received")
            assert "platform:qq" in desktop.bridge.state["busy"]
            assert not find("platformStart_qq").property("enabled")
            assert not find("platformStop_qq").property("enabled")
            assert find("platformStart_bilibili").property("enabled")
            item = find("platformStart_qq")
            point = item.mapToScene(QPointF(item.width() / 2, item.height() / 2)).toPoint()
            QTest.mouseDClick(desktop.main_window, Qt.LeftButton, Qt.NoModifier, point)
            desktop.bridge.startPlatform("qq", True)
            desktop.bridge.stopPlatform("qq")
            Fixture.platform_gate.set()
            wait(lambda: not desktop.bridge.state["busy"], "QQ start still busy")
            assert len(platform_posts()) == before + 1
            assert find("platformStatus_qq").property("text") == "启动中"
            assert "1111" in find("platformPids_qq").property("text")
            assert find("platformMessage_qq").property("text") == "离线启动已受理"
            assert not find("platformStart_qq").property("enabled")
            publish_platform("qq", "running")
            assert find("platformStatus_qq").property("text") == "运行中"
            before = len(platform_posts())
            click("platformStart_bilibili")
            assert find("platformConfirmDialog").property("dryRun") is True
            assert "本次为预演" in find("platformConfirmText").property("text")
            find("platformConfirmDialog").reject()
            QTest.qWait(150)
            assert len(platform_posts()) == before
            click("platformStart_bilibili")
            find("platformConfirmDialog").accept()
            wait(lambda: not desktop.bridge.state["busy"], "Bilibili start still busy")
            assert platform_posts()[-1] == ("/v1/platforms/bilibili/start", {"confirm": True, "dry_run": True})
            assert find("platformStatus_qq").property("text") == "运行中"
            publish_platform("bilibili", "running")
            before = len(platform_posts())
            click("platformStop_bilibili")
            assert "后端已验证的本平台进程" in find("platformConfirmText").property("text")
            find("platformConfirmDialog").reject()
            QTest.qWait(150)
            assert len(platform_posts()) == before
            Fixture.platform_gate.clear()
            click("platformStop_bilibili")
            find("platformConfirmDialog").accept()
            wait(lambda: len(platform_posts()) == before + 1, "Bilibili stop not received")
            assert not find("platformStop_bilibili").property("enabled")
            desktop.bridge.stopPlatform("bilibili")
            desktop.bridge.startPlatform("bilibili", False)
            Fixture.platform_gate.set()
            wait(lambda: not desktop.bridge.state["busy"], "Bilibili stop still busy")
            assert len(platform_posts()) == before + 1
            assert platform_posts()[-1] == ("/v1/platforms/bilibili/stop", {"confirm": True})
            assert find("platformStatus_bilibili").property("text") == "已停止"
            assert find("platformStatus_qq").property("text") == "运行中"
            click("bilibiliDryRun")
            assert not find("bilibiliDryRun").property("checked")
            click("platformStart_bilibili")
            assert find("platformConfirmDialog").property("dryRun") is False
            assert "公开发评论、动态、专栏" in find("platformConfirmText").property("text")
            assert "消耗额度" in find("platformConfirmText").property("text")
            find("platformConfirmDialog").accept()
            wait(lambda: not desktop.bridge.state["busy"], "live fixture start still busy")
            assert platform_posts()[-1] == ("/v1/platforms/bilibili/start", {"confirm": True, "dry_run": False})
            publish_platform("bilibili", "running")
            assert not find("bilibiliDryRun").property("checked")
            shot("platforms")
            publish_platform("bilibili", "auth_required", auth_event="not-qq")
            assert open_url.call_count == 0
            publish_platform("bilibili", "running")
            publish_platform("qq", "auth_required")
            assert open_url.call_count == 0
            publish_platform("qq", "auth_required", auth_event="fault-1", url="https://example.com/?token=do-not-use")
            assert open_url.call_count == 1
            poll_platforms()
            assert open_url.call_count == 1
            publish_platform("qq", "running")
            publish_platform("qq", "auth_required", auth_event="fault-1")
            assert open_url.call_count == 1
            open_url.return_value = False
            publish_platform("qq", "auth_required", auth_event="fault-2")
            assert open_url.call_count == 2
            assert "无法打开 NapCat 管理页" in desktop.bridge.state["notice"]
            poll_platforms()
            assert open_url.call_count == 2
            open_url.return_value = True
            click("napCatButton")
            assert open_url.call_count == 3
            open_url.side_effect = OSError("fixture open failure")
            publish_platform("qq", "auth_required", auth_event="fault-3")
            assert open_url.call_count == 4
            poll_platforms()
            assert open_url.call_count == 4
            open_url.side_effect = None
            publish_platform("qq", "auth_required", auth_event="fault-4")
            assert open_url.call_count == 5
            assert all(call.args[0].toString() == "http://127.0.0.1:6099/webui" for call in open_url.call_args_list)
            desktop.bridge.clearNotice()
            for state, label in (("connection_error", "连接异常"), ("failed", "启动失败"), ("stopping", "停止中"),
                                 ("conflict", "实例冲突"), ("auth_required", "需要认证")):
                publish_platform("qq", state)
                assert find("platformStatus_qq").property("text") == label
            publish_platform("qq", "running")
            click("platformStop_qq")
            find("platformConfirmDialog").accept()
            wait(lambda: not desktop.bridge.state["busy"], "QQ stop still busy")
            assert platform_posts()[-1] == ("/v1/platforms/qq/stop", {"confirm": True})
            assert find("platformStatus_qq").property("text") == "已停止"
            assert find("platformStatus_bilibili").property("text") == "运行中"
            Fixture.platform_code = 404
            click("platformStart_qq")
            find("platformConfirmDialog").accept()
            wait(lambda: not desktop.bridge.state["busy"], "old API action still busy")
            assert "需要更新 WSL 后端" in desktop.bridge.state["notice"]
            assert find("platformStatus_qq").property("text") == "未获取"
            assert find("platformStatus_bilibili").property("text") == "运行中"
            poll_platforms()
            assert desktop.bridge.state["connected"]
            assert "需要更新 WSL 后端" in desktop.bridge.state["notice"]
            for platform_id in ("qq", "bilibili"):
                assert find("platformStatus_" + platform_id).property("text") == "未获取"
                assert not find("platformStart_" + platform_id).property("enabled")
                assert not find("platformStop_" + platform_id).property("enabled")
            Fixture.platform_code = 200
            Fixture.platforms[0].pop("state")
            Fixture.platforms[0].update(can_start=True, can_stop=True)
            poll_platforms()
            assert find("platformStatus_qq").property("text") == "未获取"
            assert not find("platformStart_qq").property("enabled")
            assert not find("platformStop_qq").property("enabled")
            publish_platform("qq", "stopped")
            desktop.bridge.clearNotice()
            desktop.bridge.poll_timer.start()
            desktop.main_window.resize(640, 500)
            shot("compact-platforms")
            click("navChat")
            shot("compact")
            desktop.main_window.setPosition(-20000, -20000)
            desktop.clamp(desktop.main_window)
            assert desktop.main_window.x() >= app.primaryScreen().availableGeometry().left()
            desktop.bridge.setOption("petVisible", False)
            wait(lambda: not desktop.pet_window.isVisible(), "pet hide failed")
            desktop.bridge.setOption("petVisible", True)
            wait(lambda: desktop.pet_window.isVisible(), "pet show failed")
            desktop.pet_window.grabWindow().save(str(args.screenshots / "pet.png"))
            desktop.hide_workbench()
            assert not desktop.main_window.isVisible()
            desktop.show_workbench()
            assert desktop.main_window.isVisible()
            wait(lambda: not desktop.bridge.state["busy"], "connection check busy")
            Fixture.fail_status = True
            desktop.bridge.refresh()
            wait(lambda: desktop.bridge.state["phase"] == "error", "disconnect not shown")
            assert not find("sendButton").property("enabled")
            assert all(not item["state"] and not item["can_start"] and not item["can_stop"] for item in desktop.bridge.platforms)
            Fixture.fail_status = False
            wait(lambda: not desktop.bridge.state["busy"], "reconnect busy")
            desktop.main_window.resize(1060, 780)
            desktop.clamp(desktop.main_window)
            QTest.qWait(200)
            click("navSettings")
            assert desktop.main_window.property("pageIndex") == 4
            Fixture.platforms[0].update(state="auth_required", auth_event="fault-connect", can_start=False, can_stop=True)
            click("connectButton")
            wait(lambda: desktop.bridge.state["connected"], "reconnect failed")
            assert open_url.call_count == 6
            wait(lambda: not desktop.bridge.state["busy"], "auth reconnect busy")
            click("connectButton")
            wait(lambda: desktop.bridge.state["connected"], "second reconnect failed")
            assert open_url.call_count == 6
            assert not desktop.qml_errors, "\n".join(desktop.qml_errors)
            settings = (root / "settings.json").read_text("utf-8")
            assert "fixture-token" not in settings
            print(json.dumps({"ui": "passed", "checks": ["native rendering", "navigation", "chat", "citations",
                  "failed chat and retry", "lost response deduplication", "search", "empty results", "pin", "file import", "task confirmation",
                  "legacy and null-plan preview", "prepare cancellation and cost confirmation", "explicit review and empty-plan guards",
                  "cleanup cancellation and exact plan payload", "immutable dialog snapshot and plan revision reset", "retention task refresh",
                  "retention errors and disconnect guards", "five pages", "platform start and stop confirmation", "platform cancellation", "platform busy deduplication",
                  "dry run default and live warning", "platform states and missing state", "old backend update warning",
                  "auth event deduplication and fixed URL", "browser failure and manual retry", "compact window", "screen boundary",
                  "pet visibility", "tray restore", "disconnect and reconnect", "no QML warnings"]}))
        finally:
            before_exit = len(platform_posts())
            before_storage_exit = len(storage_posts())
            Fixture.platform_gate.set()
            desktop.quit()
            wait(lambda: not desktop.bridge.thread.isRunning(), "Qt worker did not stop", 20)
            desktop.dispose()
            server.shutdown()
            server.server_close()
            thread.join()
            assert len(platform_posts()) == before_exit, "exit must not stop platforms"
            assert len(storage_posts()) == before_storage_exit, "exit must not prepare or delete files"


if __name__ == "__main__":
    main()
