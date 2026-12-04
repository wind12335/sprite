import base64
import datetime as dt
import http.client
import json
import os
import tempfile
import threading
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from sprite.desktop import ApiError, DesktopServer, DesktopService, _atomic_bytes, read_connection


class FakeLLM:
    def __init__(self):
        self.calls = []

    def chat(self, messages, **kwargs):
        self.calls.append(messages)
        return "这是基于检索证据的回答 [1]。"


class DesktopApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.reports = self.root / "data/reports"
        (self.reports / "archive").mkdir(parents=True)
        (self.reports / "archive/2026-01-01_paper_2610.35303.md").write_text(
            "# CUDA 与 vLLM\n\n完整的 KV Cache 推理知识。", encoding="utf-8")
        self.cfg = {"persona": {"name": "测试桌宠"}, "llm": {"api_key": "test-secret"},
                    "watch": {"report_dir": "data/reports"}, "housekeep": {}}
        self.llm = FakeLLM()
        self.commands = []
        self.service = DesktopService(self.root, self.cfg, lambda: self.llm, self.run_command)
        self.server = DesktopServer(self.service, "test-token", port=0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.service.close()
        self.temp.cleanup()

    def run_command(self, argv):
        self.commands.append(argv)
        return {"output": "completed"}

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        merged = {"Authorization": "Bearer test-token", "Content-Type": "application/json"}
        merged.update(headers or {})
        if method == "POST" and path == "/v1/chat" and isinstance(body, dict):
            body = {"request_id": uuid.uuid4().hex, **body}
        raw = json.dumps(body).encode() if body is not None else None
        conn.request(method, path, raw, merged)
        response = conn.getresponse()
        result = (response.status, json.loads(response.read()))
        conn.close()
        return result

    def finished(self, task):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            current = self.service.task(task["id"])
            if current["status"] in ("succeeded", "failed"):
                return current
            self.service.stopping.wait(0.01)
        self.fail("test task did not complete")

    def test_auth_host_origin_and_no_secrets(self):
        code, body = self.request("GET", "/v1/status")
        self.assertEqual(code, 200)
        self.assertEqual(body["knowledge"]["archived_documents"], 1)
        self.assertNotIn("test-secret", json.dumps(body))
        self.assertEqual(self.request("GET", "/v1/status", headers={"Authorization": ""})[0], 401)
        self.assertEqual(self.request("GET", "/v1/status", headers={"Host": "evil.example"})[0], 403)
        self.assertEqual(self.request("GET", "/v1/status", headers={"Origin": "https://evil.example"})[0], 403)

    def test_search_documents_and_pin(self):
        code, data = self.request("GET", "/v1/search?q=CUDA")
        self.assertEqual(code, 200)
        self.assertEqual(len(data["hits"]), 1)
        doc_id = data["hits"][0]["document_id"]
        self.assertEqual(self.request("POST", f"/v1/documents/{doc_id}/pin", {"pinned": True})[0], 200)
        items = self.request("GET", "/v1/documents")[1]["items"]
        self.assertTrue(items[0]["pinned"])
        self.assertEqual(self.request("POST", f"/v1/documents/{doc_id}/pin", {"pinned": "false"})[0], 400)

    def test_chat_history_and_sources(self):
        task = self.request("POST", "/v1/chat", {"text": "CUDA", "session_id": "one"})[1]["task"]
        done = self.finished(task)
        self.assertEqual(done["status"], "succeeded")
        self.assertEqual(done["result"]["sources"][0]["file"], "archive/2026-01-01_paper_2610.35303.md")
        task = self.request("POST", "/v1/chat", {"text": "再解释", "session_id": "one"})[1]["task"]
        self.finished(task)
        self.assertTrue(any(m["role"] == "assistant" for m in self.llm.calls[-1]))
        task = self.request("POST", "/v1/chat", {"text": "CUDA", "session_id": "two"})[1]["task"]
        self.finished(task)
        self.assertFalse(any(m["role"] == "assistant" for m in self.llm.calls[-1]))

    def test_failed_chat_is_not_success_and_secret_is_redacted(self):
        def fail():
            raise RuntimeError("request failed test-secret")
        self.service.llm_factory = fail
        task = self.request("POST", "/v1/chat", {"text": "CUDA"})[1]["task"]
        done = self.finished(task)
        self.assertEqual(done["status"], "failed")
        self.assertIsNone(done["result"])
        self.assertNotIn("test-secret", done["error"])
        with self.service._db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM desktop_messages").fetchone()[0], 0)

    def test_chat_replay_is_atomic_and_rejects_changed_payload(self):
        body = {"text": "CUDA", "request_id": uuid.uuid4().hex}
        with ThreadPoolExecutor(max_workers=8) as pool:
            responses = list(pool.map(lambda _: self.request("POST", "/v1/chat", body), range(8)))
        self.assertTrue(all(code == 200 for code, _ in responses))
        self.assertEqual(len({response["task"]["id"] for _, response in responses}), 1)
        done = self.finished(responses[0][1]["task"])
        replay = self.request("POST", "/v1/chat", body)[1]["task"]
        self.assertEqual(replay, done)
        self.assertEqual(len(self.llm.calls), 1)
        self.assertEqual(self.request("POST", "/v1/chat", {**body, "text": "different"})[0], 409)

    def test_chat_replay_survives_restart_and_history_expiry(self):
        body = {"text": "CUDA", "request_id": uuid.uuid4().hex}
        done = self.finished(self.request("POST", "/v1/chat", body)[1]["task"])
        self.service.close()
        self.service = DesktopService(self.root, self.cfg, lambda: self.llm, self.run_command)
        self.server.service = self.service
        self.assertEqual(self.request("POST", "/v1/chat", body)[1]["task"], done)
        with self.service._db() as db:
            db.execute("DELETE FROM desktop_tasks WHERE id=?", (done["id"],))
        self.assertEqual(self.request("POST", "/v1/chat", body)[0], 410)
        self.assertEqual(len(self.llm.calls), 1)

    def test_chat_read_timeout_never_reposts_or_reexecutes_request(self):
        import requests
        from sprite.llm import LLM

        self.service.llm_factory = lambda: LLM("https://example.invalid/v1", "test-secret", "test-model")
        body = {"text": "CUDA", "request_id": uuid.uuid4().hex}
        with patch("sprite.llm.requests.post", side_effect=requests.ReadTimeout) as post:
            done = self.finished(self.request("POST", "/v1/chat", body)[1]["task"])
            self.assertEqual(done["status"], "failed")
            self.assertEqual(self.request("POST", "/v1/chat", body)[1]["task"], done)
            self.assertEqual(post.call_count, 1)

    def test_chat_requires_valid_request_id(self):
        for request_id in (None, "", "a" * 31, "G" * 32, []):
            self.assertEqual(self.request("POST", "/v1/chat", {"text": "CUDA", "request_id": request_id})[0], 400)
        with self.assertRaises(ApiError):
            self.service.route("POST", "/v1/chat", {}, {"text": "CUDA"})
        self.assertEqual(self.llm.calls, [])

    def test_import_text_deduplicates_by_content(self):
        content = base64.b64encode("测试 QuantumTensor 独有术语".encode()).decode()
        body = {"name": "我的笔记.txt", "content_base64": content}
        done = self.finished(self.request("POST", "/v1/import", body)[1]["task"])
        self.assertEqual(done["status"], "succeeded")
        body["name"] = "重命名.txt"
        done = self.finished(self.request("POST", "/v1/import", body)[1]["task"])
        self.assertTrue(done["result"]["duplicate"])
        hits = self.request("GET", "/v1/search?q=QuantumTensor")[1]["hits"]
        self.assertEqual(len(hits), 1)
        self.assertEqual(len(list(self.reports.glob("*import*.md"))), 1)
        self.assertEqual(self.commands, [])

    def test_import_validation(self):
        content = base64.b64encode(b"not a PDF").decode()
        for name in ("../secret.md", "D:\\secret.md", "a.exe", "a.pdf"):
            self.assertEqual(self.request("POST", "/v1/import", {"name": name, "content_base64": content})[0], 400)
        self.assertEqual(self.request("POST", "/v1/import", {"name": "a.txt", "content_base64": "%%%"})[0], 400)
        self.assertFalse((self.root / "secret.md").exists())

    def test_task_allowlist_and_safe_argv(self):
        for kind in ("shell", "qq", "watch", "social", "dynamic", "card"):
            self.assertEqual(self.request("POST", "/v1/tasks", {"kind": kind})[0], 400)
        self.assertEqual(self.request("POST", "/v1/tasks", {"kind": "digest", "date": "2099-01-01"})[0], 400)
        self.assertEqual(self.request("POST", "/v1/tasks", {"kind": "digest", "date": "; touch x"})[0], 400)
        task = self.request("POST", "/v1/tasks", {"kind": "digest", "date": "2026-01-01"})[1]["task"]
        self.assertEqual(self.finished(task)["status"], "succeeded")
        self.assertEqual(self.commands[0][-3:], ["daily-digest", "--date", "2026-01-01"])
        self.assertNotIn("--prune", self.commands[0])

    def test_storage_preview_preserves_and_protects(self):
        papers = self.root / "data/papers/absorbed"
        papers.mkdir(parents=True)
        public = papers / "2610.35303.pdf"
        private = papers / "my-private-paper.pdf"
        public.write_bytes(b"%PDF-test")
        private.write_bytes(b"%PDF-private")
        old = time.time() - 100 * 86400
        os.utime(public, (old, old))
        preview = self.request("GET", "/v1/storage/preview")[1]
        self.assertFalse(preview["automatic_deletion"])
        self.assertEqual(preview["candidates"], [])
        self.assertIsNone(preview["plan_id"])
        doc_id = self.service.kb.documents()[0]["id"]
        self.service.kb.set_pinned(doc_id, True)
        self.assertEqual(self.service.preview()["candidates"], [])
        self.assertEqual(public.read_bytes(), b"%PDF-test")
        self.assertEqual(private.read_bytes(), b"%PDF-private")

    def test_connection_discovery(self):
        record = self.root / "data/desktop-connection.json"
        data = {"url": f"http://127.0.0.1:{self.server.server_port}", "token": "test-token", "pid": os.getpid()}
        _atomic_bytes(record, json.dumps(data).encode())
        self.assertEqual(read_connection(self.root), data)
        self.assertEqual(record.stat().st_mode & 0o777, 0o600)
        data["url"] = "http://example.com"
        _atomic_bytes(record, json.dumps(data).encode())
        self.assertIsNone(read_connection(self.root))

    def test_validation_limits_and_unknown_routes(self):
        self.assertEqual(self.request("POST", "/v1/chat", {"text": " "})[0], 400)
        self.assertEqual(self.request("POST", "/v1/chat", {"text": "x", "session_id": "../x"})[0], 400)
        self.assertEqual(self.request("GET", "/v1/documents?limit=bad")[0], 400)
        self.assertEqual(self.request("GET", "/v1/execute")[0], 404)
        self.assertEqual(self.request("POST", "/v1/chat", ["wrong"])[0], 400)


if __name__ == "__main__":
    unittest.main()
