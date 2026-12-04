"""No Qt, WSL, platforms or model calls: only a temporary loopback HTTP fixture."""
import base64
import importlib.util
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "tools" / "desktop" / "client.py"
SPEC = importlib.util.spec_from_file_location("desktop_client", SOURCE)
client_module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(client_module)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        self.server.calls.append((self.command, self.path, self.headers.get("Authorization"), None))
        if self.path == "/v1/redirect":
            self.send_response(302)
            self.send_header("Location", "/v1/status")
            self.end_headers()
            return
        if self.path == "/v1/bad":
            self.respond({"error": "explicit failure"}, 400)
        elif self.path == "/v1/status":
            self.respond({"ready": True, "version": "0.2.0", "running_tasks": 0})
        elif self.path == "/v1/platforms":
            self.respond(self.server.platform_response, self.server.platform_code)
        elif self.path == "/v1/storage/preview":
            self.respond(self.server.storage_preview)
        elif self.path == "/v1/tasks":
            self.respond({"tasks": []})
        else:
            self.respond({"task": {"id": "tracked", "status": "running"}})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.append((self.command, self.path, self.headers.get("Authorization"), body))
        if self.path.startswith("/v1/platforms/"):
            if self.server.platform_mutate and self.server.platform_code == 200 and isinstance(self.server.platform_response.get("items"), list):
                platform_id, action = self.path.split("/")[-2:]
                for item in self.server.platform_response["items"]:
                    if item["id"] == platform_id:
                        item.update(state="starting" if action == "start" else "stopped",
                                    running=False, pids=[], can_start=action == "stop", can_stop=action == "start")
            self.respond(self.server.platform_response, self.server.platform_code)
        elif self.path in ("/v1/storage/prepare", "/v1/storage/cleanup"):
            self.respond(self.server.storage_response, self.server.storage_code)
        else:
            self.respond({"task": {"id": "test-task", "status": "queued"}})

    def respond(self, value, code=200):
        data = json.dumps(value).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class DesktopClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.server.calls = []
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.client = client_module.Client(self.directory.name)
        self.client.connection = client_module.validate_connection({
            "url": f"http://127.0.0.1:{self.server.server_port}", "token": "fixture-token"}, True)
        self.server.calls.clear()
        self.server.storage_code = 200
        self.server.storage_response = {"task": {"id": "retention-fixture", "status": "queued"}}
        self.server.storage_preview = {"usage": {"total_bytes": 8192}, "candidates": [], "reclaimable_bytes": 0,
                                       "automatic_deletion": False, "notes": ["离线只读 fixture"]}
        self.server.platform_code = 200
        self.server.platform_mutate = True
        self.server.platform_response = {"items": [
            {"id": platform_id, "state": "stopped", "running": False, "pids": [], "message": "fixture",
             "auth_event": "", "can_start": True, "can_stop": False} for platform_id in ("qq", "bilibili")]}

    def tearDown(self):
        self.client.close()
        self.directory.cleanup()

    def test_only_loopback_without_credentials_redirects_or_proxies(self):
        for url in ("http://example.com:47615", "http://localhost:47615", "https://127.0.0.1:47615",
                    "http://u:p@127.0.0.1:47615", "http://127.0.0.1:47615/path", "http://127.0.0.1:12"):
            with self.assertRaises(client_module.ClientError):
                client_module.validate_connection({"url": url, "token": "x"})
        with self.assertRaises(client_module.ClientError):
            self.client.request("redirect")
        self.assertEqual(len(self.server.calls), 1)

    def test_authenticated_chat_payload_does_not_leak_ui_context(self):
        payload = {"text": "你好", "session_id": "session", "request_id": "a" * 32, "index": 5}
        self.client.execute("chat", payload)
        self.client.execute("chat", payload)
        self.assertEqual(self.server.calls[-1], ("POST", "/v1/chat", "Bearer fixture-token",
                                               {"text": "你好", "session_id": "session", "request_id": "a" * 32}))
        self.assertEqual(self.server.calls[-1], self.server.calls[-2])
        with self.assertRaisesRegex(client_module.ClientError, "HTTP 400：explicit failure"):
            self.client.request("bad")
        self.assertNotIn("fixture-token", self.client.safe_error(Exception("fixture-token")))

    def test_import_transfers_content_not_local_path_and_enforces_limit(self):
        path = Path(self.directory.name) / "notes.MD"
        path.write_text("local knowledge", "utf-8")
        self.client.execute("import", {"path": str(path)})
        body = self.server.calls[-1][3]
        self.assertEqual(set(body), {"name", "content_base64"})
        self.assertEqual(body["name"], "notes.MD")
        self.assertEqual(base64.b64decode(body["content_base64"]), b"local knowledge")
        with patch.object(client_module, "MAX_IMPORT", 3), self.assertRaises(client_module.ClientError):
            self.client.execute("import", {"path": str(path)})
        for invalid in (Path(self.directory.name), Path(self.directory.name) / "program.exe"):
            with self.assertRaises(client_module.ClientError):
                self.client.execute("import", {"path": str(invalid)})

    def test_tracked_tasks_not_in_list_are_still_polled(self):
        result = self.client.execute("poll", {"tracking": ["tracked"]})
        self.assertEqual(result["tasks"][0]["id"], "tracked")
        self.assertIn("/v1/tasks/tracked", [call[1] for call in self.server.calls])
        self.assertEqual(result["platforms"]["items"][0]["state"], "stopped")

    def test_connect_and_poll_load_platforms_without_starting_processes(self):
        connection = Path(self.directory.name) / "connection.json"
        connection.write_text(json.dumps(self.client.connection), encoding="utf-8")
        self.client.test_connection = str(connection)
        with patch.object(client_module.subprocess, "Popen") as process, patch.object(client_module.subprocess, "run") as run:
            result = self.client.execute("connect", {"distro": "fixture", "projectRoot": "/fixture"})
            self.assertTrue(result["status"]["ready"])
            self.assertEqual([item["id"] for item in result["platforms"]["items"]], ["qq", "bilibili"])
            qq = self.server.platform_response["items"][0]
            qq.update(state="auth_required", running=True, pids=[1234], message="认证失败", auth_event="event-1")
            result = self.client.execute("poll", {})
            self.assertEqual(result["platforms"]["items"][0]["auth_event"], "event-1")
            self.assertEqual(result["platforms"]["items"][0]["pids"], [1234])
            process.assert_not_called()
            run.assert_not_called()
        self.assertTrue(all(call[0] == "GET" for call in self.server.calls))

    def test_platform_start_stop_payloads_are_confirmed_and_scoped(self):
        with patch.object(client_module.subprocess, "Popen") as process, patch.object(client_module.subprocess, "run") as run:
            result = self.client.execute("platform:bilibili", {"action": "start", "confirm": True, "pids": [1], "token": "ignore"})
            self.assertEqual(self.server.calls[-1], ("POST", "/v1/platforms/bilibili/start", "Bearer fixture-token",
                                                   {"confirm": True, "dry_run": True}))
            self.assertEqual(result["items"][1]["state"], "starting")
            self.assertFalse(result["items"][1]["running"])
            self.assertEqual(result["items"][0]["state"], "stopped")
            self.client.execute("platform:bilibili", {"action": "stop", "confirm": True, "dry_run": False, "pids": [1]})
            self.assertEqual(self.server.calls[-1][1:], ("/v1/platforms/bilibili/stop", "Bearer fixture-token", {"confirm": True}))
            self.client.execute("platform:bilibili", {"action": "start", "confirm": True, "dry_run": False})
            self.assertEqual(self.server.calls[-1][3], {"confirm": True, "dry_run": False})
            result = self.client.execute("platform:qq", {"action": "start", "confirm": True})
            self.assertEqual(self.server.calls[-1][1], "/v1/platforms/qq/start")
            result = self.client.execute("platform:qq", {"action": "stop", "confirm": True})
            self.assertEqual(result["items"][0]["state"], "stopped")
            self.assertEqual(result["items"][1]["state"], "starting")
            process.assert_not_called()
            run.assert_not_called()

    def test_platform_invalid_id_action_or_confirmation_never_sends_http(self):
        for platform_id in ("all", "QQ", "qq/stop", "../qq", "bilibili?token=x", ""):
            with self.assertRaises(client_module.ClientError):
                self.client.execute("platform:" + platform_id, {"action": "start", "confirm": True})
        for payload in ({"action": "start"}, {"action": "stop", "confirm": False}, {"action": "start", "confirm": 1},
                        {"action": "restart", "confirm": True}, {"action": "start", "confirm": True, "dry_run": "false"}):
            with self.assertRaises(client_module.ClientError):
                self.client.execute("platform:qq", payload)
        self.assertEqual(self.server.calls, [])

    def test_old_backend_reports_update_without_breaking_other_pages(self):
        self.server.platform_code = 404
        self.server.platform_response = {"error": "not found"}
        with patch.object(self.client, "connect", return_value={"ready": True}):
            for operation, data in (("connect", {"distro": "fixture", "projectRoot": "/fixture"}), ("poll", {})):
                result = self.client.execute(operation, data)
                self.assertTrue(result["status"]["ready"])
                self.assertIn("需要更新 WSL 后端", result["platforms"]["error"])
                self.assertTrue(all(not item["state"] and not item["can_start"] and not item["can_stop"]
                                    for item in result["platforms"]["items"]))
        for action in ("start", "stop"):
            with self.assertRaisesRegex(client_module.ClientError, "HTTP 404.*需要更新 WSL 后端"):
                self.client.execute("platform:qq", {"action": action, "confirm": True})
        self.server.platform_code = 503
        result = self.client.execute("poll", {})
        self.assertTrue(result["status"]["ready"])
        self.assertIn("HTTP 503", result["platforms"]["error"])

    def test_missing_platform_state_never_implies_success_or_enables_actions(self):
        self.server.platform_mutate = False
        for response in ({}, {"items": []}, {"items": None}, {"items": [
                {"id": "qq", "running": True, "pids": [999], "can_start": True, "can_stop": True},
                {"id": "bilibili", "state": "surprise", "can_start": True}]}):
            self.server.platform_response = response
            for operation, data in (("platforms", {}), ("platform:qq", {"action": "start", "confirm": True})):
                snapshot = self.client.execute(operation, data)
                for item in snapshot["items"]:
                    self.assertEqual(item["state"], "")
                    self.assertFalse(item["running"] or item["can_start"] or item["can_stop"])
                    self.assertEqual(item["pids"], [])
                    self.assertEqual(item["message"], "未获取平台状态")

    def test_platform_snapshot_filters_unknown_ids_and_invalid_fields(self):
        snapshot = client_module.platform_snapshot({"items": [None, {"id": "other", "state": "running"},
            {"id": "qq", "state": "running", "running": True, "pids": [123, True, -1, "4"], "can_start": "true",
             "can_stop": True, "auth_event": 5, "url": "https://example.com/?token=secret"}]})
        self.assertEqual([item["id"] for item in snapshot["items"]], ["qq", "bilibili"])
        self.assertEqual(snapshot["items"][0]["pids"], [123])
        self.assertFalse(snapshot["items"][0]["can_start"])
        self.assertTrue(snapshot["items"][0]["can_stop"])
        self.assertEqual(snapshot["items"][0]["auth_event"], "")
        self.assertNotIn("url", snapshot["items"][0])
        for state in client_module.PLATFORM_STATES:
            with self.subTest(state=state):
                self.server.platform_response = {"items": [{"id": "qq", "state": state, "message": state}]}
                self.assertEqual(self.client.execute("poll", {})["platforms"]["items"][0]["state"], state)

    def test_retention_prepare_requires_explicit_confirmation_and_text_topic(self):
        for payload in ({}, {"confirm": False}, {"confirm": 1}, {"confirm": "true"},
                        {"confirm": True, "topic": None}, {"confirm": True, "topic": ["archive"]}):
            with self.subTest(payload=payload), self.assertRaises(client_module.ClientError):
                self.client.execute("retention_prepare", payload)
        self.assertEqual(self.server.calls, [])
        for topic, expected in (("", "知识库整理"), ("  \n ", "知识库整理"), ("  创新与实验限制  ", "创新与实验限制")):
            result = self.client.execute("retention_prepare", {"confirm": True, "topic": topic,
                "files": ["arbitrary.pdf"], "path": "/arbitrary", "command": "not-executed", "plan_id": "ignored"})
            self.assertEqual(result, self.server.storage_response)
            self.assertEqual(self.server.calls[-1], ("POST", "/v1/storage/prepare", "Bearer fixture-token",
                                                    {"confirm": True, "topic": expected}))
        self.client.execute("retention_prepare", {"confirm": True})
        self.assertEqual(self.server.calls[-1][3], {"confirm": True, "topic": "知识库整理"})

    def test_retention_cleanup_requires_true_confirm_reviewed_and_valid_plan_id(self):
        valid = {"confirm": True, "reviewed": True, "plan_id": "0123456789abcdef" * 2}
        for key in ("confirm", "reviewed"):
            for value in (None, False, 0, 1, "true", [], {}):
                with self.subTest(key=key, value=value), self.assertRaises(client_module.ClientError):
                    self.client.execute("retention_cleanup", dict(valid, **{key: value}))
            missing = dict(valid)
            missing.pop(key)
            with self.assertRaises(client_module.ClientError):
                self.client.execute("retention_cleanup", missing)
        for plan_id in (None, "", 32, True, [], {}, "a" * 31, "a" * 33, "g" * 32, "A" * 32,
                        "../" + "a" * 29, "/" + "a" * 31, "a" * 32 + "\n", "a" * 32 + "?x=1",
                        "a" * 31 + "\x00", "а" * 32):
            with self.subTest(plan_id=plan_id), self.assertRaises(client_module.ClientError):
                self.client.execute("retention_cleanup", dict(valid, plan_id=plan_id))
        missing = dict(valid)
        missing.pop("plan_id")
        with self.assertRaises(client_module.ClientError):
            self.client.execute("retention_cleanup", missing)
        self.assertEqual(self.server.calls, [])

    def test_retention_cleanup_payload_allowlist_never_forwards_files_paths_or_commands(self):
        plan_id = "0123456789abcdef" * 2
        with patch.object(client_module.subprocess, "Popen") as process, patch.object(client_module.subprocess, "run") as run:
            result = self.client.execute("retention_cleanup", {"confirm": True, "reviewed": True, "plan_id": plan_id,
                "files": ["arbitrary.pdf"], "candidates": ["other.md"], "path": "/arbitrary", "command": "not-executed",
                "topic": "ignored", "revision": 2, "token": "ignored"})
            self.assertEqual(result, self.server.storage_response)
            self.assertEqual(self.server.calls, [("POST", "/v1/storage/cleanup", "Bearer fixture-token",
                                                  {"confirm": True, "reviewed": True, "plan_id": plan_id})])
            process.assert_not_called()
            run.assert_not_called()

    def test_retention_preview_preserves_legacy_and_new_plan_fields_without_deleting(self):
        legacy = self.client.execute("preview", {})
        self.assertNotIn("plan_id", legacy)
        for plan_id in (None, "a" * 32):
            snapshot = dict(self.server.storage_preview, plan_id=plan_id,
                candidates=[{"name": "papers/absorbed/a.pdf", "size_bytes": 2048, "kind": "pdf", "reason": "详细稿已覆盖"},
                            {"name": "archive/a.md", "size_bytes": 1024, "kind": "note", "reason": "全文已附录"}],
                protected=[{"name": "papers/absorbed/b.pdf", "reason": "提取不全"}],
                retained_outputs=["knowledge/papers/a.md", "knowledge/reviews/topic.md"], reclaimable_bytes=3072)
            self.server.storage_preview = snapshot
            self.assertEqual(self.client.execute("preview", {}), snapshot)
        self.assertTrue(all(call[:2] == ("GET", "/v1/storage/preview") for call in self.server.calls))

    def test_retention_reports_backend_validation_errors_without_retry(self):
        self.server.storage_code = 409
        self.server.storage_response = {"error": "计划校验失败：原件已变化，拒绝删除"}
        for operation, payload in (("retention_prepare", {"confirm": True, "topic": "知识库整理"}),
                                   ("retention_cleanup", {"confirm": True, "reviewed": True, "plan_id": "b" * 32})):
            with self.assertRaisesRegex(client_module.ClientError, "HTTP 409：计划校验失败：原件已变化，拒绝删除"):
                self.client.execute(operation, payload)
        self.assertEqual(len(self.server.calls), 2)
        self.client.connection = None
        with self.assertRaisesRegex(client_module.ClientError, "请先"):
            self.client.execute("retention_cleanup", {"confirm": True, "reviewed": True, "plan_id": "b" * 32})
        self.assertEqual(len(self.server.calls), 2)

    def test_unknown_storage_operations_cannot_select_an_endpoint(self):
        for operation in ("storage/cleanup", "retention_cleanup/../prepare", "retention_cleanup?path=x", "cleanup"):
            with self.assertRaisesRegex(client_module.ClientError, "未知操作"):
                self.client.execute(operation, {"confirm": True, "reviewed": True, "plan_id": "b" * 32})
        self.assertEqual(self.server.calls, [])

    def test_utf16_and_wsl_argv_no_shell(self):
        self.assertEqual(client_module.decode_wsl("Ubuntu-22.04\r\nDebian\r\n".encode("utf-16")), "Ubuntu-22.04\r\nDebian")
        argv = self.client._argv("My Distro", "/home/me/a project")
        self.assertEqual(argv, ["wsl.exe", "-d", "My Distro", "--cd", "/home/me/a project", "--", ".venv/bin/python", "-m", "sprite.desktop"])
        stdout = json.dumps({"url": client_module.BASE_URL, "token": "only-in-memory"}).encode()
        with patch.object(client_module.subprocess, "run", return_value=subprocess.CompletedProcess(argv, 0, stdout, b"")) as run:
            with patch.object(self.client, "request", return_value={"ready": True}) as request:
                self.client._probe(argv)
            self.assertNotIn("shell", run.call_args.kwargs)
            request.assert_called_once_with("status", timeout=3)

    def test_exit_never_terminates_service(self):
        with patch.object(client_module.subprocess, "Popen") as process:
            self.client.started_process = process.return_value
            self.client.close()
            process.return_value.terminate.assert_not_called()
            process.return_value.kill.assert_not_called()
        with self.assertRaises(client_module.ClientError):
            self.client.execute("poll", {})
        self.assertEqual(self.server.calls, [])


if __name__ == "__main__":
    unittest.main()
