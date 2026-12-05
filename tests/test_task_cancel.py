"""任务取消与进度回报：取消是协作式的，只在安全点生效，绝不产生半成品或误删。"""
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path

from sprite.desktop import ApiError, DesktopService, TaskCancelled
from sprite.paper_dossier import DossierCancelled, build_dossier
from sprite.retention import RetentionCancelled


class _Service(DesktopService):
    """用假 LLM/命令运行器隔离外部依赖。"""

    def __init__(self, root, llm=None, runner=None):
        self._fake_llm, self._fake_runner = llm, runner
        super().__init__(root=root, cfg={"watch": {"report_dir": "data/reports"},
                                         "ingest": {"papers_dir": "data/papers"}}, llm_factory=None)

    def _make_llm(self):
        if self._fake_llm is None:
            raise ApiError("no llm")
        return self._fake_llm

    def _run_command(self, argv, task_id=None):
        if self._fake_runner is None:
            raise RuntimeError("no runner")
        return self._fake_runner(argv, task_id)


class SlowLlm:
    """每次调用耗时 delay 秒；记录调用次数，便于断言取消后不再调用。"""

    def __init__(self, delay=0.0, answer=None):
        self.delay, self.calls, self.lock = delay, 0, threading.Lock()
        self.answer = answer or json.dumps({"markdown": "## 笔记\n内容", "unresolved": []})

    def chat(self, messages, max_tokens=400, retries=2):
        with self.lock:
            self.calls += 1
        time.sleep(self.delay)
        if messages and messages[0].get("role") == "system" and "你是论文总结员" in messages[0]["content"]:
            return "# 总结\n\n" + "这是合成的全文总结内容，仅用于离线测试。" * 60   # 满足总结字数预算
        return self.answer


def _minimal_pdf(text="Abstract. We study kernels. " * 40) -> bytes:
    """手写一份合法的最小 PDF（无需第三方库），pdftotext 可提取其文本。"""
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for i, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += (f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n").encode()
    return bytes(out)


def _wait(service, task_id, terminal=("succeeded", "failed"), timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        task = service.task(task_id)
        if task["status"] in terminal:
            return task
        time.sleep(0.02)
    raise AssertionError(f"任务 {task_id} 未在 {timeout}s 内结束：{service.task(task_id)}")


class CancelTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._services = []
        (self.root / "data/reports").mkdir(parents=True)
        (self.root / "data/papers/absorbed").mkdir(parents=True)

    def tearDown(self):
        # 工作线程可能仍在写库：先等它结束并关闭服务，再删临时目录（否则 teardown 与线程竞争）
        for service in self._services:
            service.close()
        self._tmp.cleanup()

    def _service(self, **kw):
        service = _Service(self.root, **kw)
        self._services.append(service)
        return service

    # ── 接口语义 ─────────────────────────────────────────────
    def test_queued_task_cancel_marks_failed_without_running(self):
        service = self._service()
        ran = []
        service._fake_runner = lambda argv, task_id=None: ran.append(argv) or {"output": ""}
        # 占住唯一的工作线程，使第二个任务停留在 queued
        blocker = threading.Event()
        service._fake_llm = SlowLlm()
        original_chat = service._chat
        service._chat = lambda payload: (blocker.wait(5), original_chat(payload))[1]
        first = service.submit("chat", {"text": "hi", "session_id": "s"})
        second = service.submit("chat", {"text": "hi2", "session_id": "s"})
        time.sleep(0.05)
        result = service.request_cancel(second["id"])
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["progress"], "已取消")
        blocker.set()
        _wait(service, first["id"])
        self.assertEqual(service.task(second["id"])["status"], "failed")
        self.assertIn("已取消", service.task(second["id"])["error"])

    def test_cancel_unknown_or_terminal_task(self):
        service = self._service()
        with self.assertRaises(ApiError):
            service.request_cancel("0" * 32)
        task = service.submit("chat", {"text": "x", "session_id": "s"})
        service.request_cancel(task["id"])  # running → 标记
        _wait(service, task["id"], ("succeeded", "failed"))
        again = service.request_cancel(task["id"])  # 已终态：幂等返回，不报错
        self.assertIn(again["status"], ("succeeded", "failed"))

    def test_task_exposes_cancelable_and_flag(self):
        service = self._service(runner=lambda argv, task_id=None: {"output": ""})
        task = service.submit("digest", {"date": None})
        row = service.task(task["id"])
        self.assertTrue(row["cancelable"])
        self.assertFalse(row["cancel_requested"])

    def test_cancel_route(self):
        service = self._service(runner=lambda argv, task_id=None: {"output": ""})
        task = service.submit("digest", {"date": None})
        _wait(service, task["id"])
        out = service.route("POST", f"/v1/tasks/{task['id']}/cancel", {}, {})
        self.assertEqual(out["task"]["id"], task["id"])

    # ── retention：篇与篇之间 / 段与段之间的取消 ───────────────
    def test_retention_reports_progress_and_cancels_between_pdfs(self):
        absorbed = self.root / "data/papers/absorbed"
        reports = self.root / "data/reports"
        for i in range(2):
            # 内容必须不同：详细稿按 PDF 内容哈希寻址，相同字节会被视为同一篇并复用缓存
            (absorbed / f"p{i}.pdf").write_bytes(_minimal_pdf(f"Abstract paper {i}. " + "We study kernels. " * 40))
        # 先正常生成两份合法详细稿（带 sidecar），它们后续会被缓存复用
        for i in range(2):
            build_dossier(absorbed / f"p{i}.pdf", reports, SlowLlm())
        from sprite.retention import Retention
        retention = Retention(self.root, {"watch": {"report_dir": "data/reports"},
                                          "ingest": {"papers_dir": "data/papers"}})
        progress, checks = [], {"n": 0}

        def cancel():
            checks["n"] += 1
            return checks["n"] > 1  # 第一篇放行，第二篇前中断

        with self.assertRaises(RetentionCancelled):
            retention.prepare(SlowLlm(), progress=progress.append, cancel=cancel)
        self.assertTrue(any("待整理 2 篇" in p for p in progress), progress)
        self.assertTrue(any("详细稿 1/2" in p for p in progress), progress)
        # 取消后原件与已生成的详细稿都还在：取消不破坏任何东西
        self.assertEqual(len(list(absorbed.glob("*.pdf"))), 2)
        self.assertEqual(len(list(reports.glob("*_dossier.md"))), 2)
        self.assertEqual(list(reports.glob("distill_collection_*")), [])  # 未进入综述阶段

    def test_real_worker_thread_runs_retention_with_progress_and_cancel(self):
        """走真实 _work 线程 + 真实 prepare：覆盖 progress/cancel 回调与服务的接线。"""
        absorbed = self.root / "data/papers/absorbed"
        for i in range(3):
            (absorbed / f"p{i}.pdf").write_bytes(_minimal_pdf(f"Paper {i}. " + "Kernels. " * 40))
        service = self._service(llm=SlowLlm(delay=0.02))
        progress = []
        real_progress = service._progress
        service._progress = lambda text: (progress.append(text), real_progress(text))[1]
        task = service.submit("retention_prepare", {"topic": "t"})
        # 等到开始跑第一篇后再请求取消，确保走的是"running 中取消"而非"排队中取消"
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not any("详细稿" in p for p in progress):
            time.sleep(0.01)
        service.request_cancel(task["id"])
        done = _wait(service, task["id"])
        self.assertEqual(done["status"], "failed")
        self.assertEqual(done["progress"], "已取消")
        self.assertIn("用户取消", done["error"])
        self.assertTrue(any("待整理 3 篇" in p for p in progress), progress)
        self.assertEqual(len(list(absorbed.glob("*.pdf"))), 3)  # 原件一个没少
        service.close()

    def test_dossier_cancel_stops_before_publishing(self):
        pdf = self.root / "p.pdf"
        pdf.write_bytes(_minimal_pdf())
        llm = SlowLlm()
        with self.assertRaises(DossierCancelled):
            build_dossier(pdf, self.root / "data/reports", llm, cancel=lambda: True)
        self.assertEqual(llm.calls, 0)  # 取消先于任何模型调用
        self.assertEqual(list((self.root / "data/reports").glob("*dossier*")), [])

    def test_service_marks_cancelled_task_failed_with_clear_message(self):
        service = self._service()
        flag = {"on": False}
        service.cancel_requested = lambda task_id: flag["on"]
        service._fake_runner = lambda argv, task_id=None: (_ for _ in ()).throw(TaskCancelled())
        task = service.submit("digest", {"date": None})
        flag["on"] = True
        done = _wait(service, task["id"])
        self.assertEqual(done["progress"], "已取消")
        self.assertIn("用户取消", done["error"])


if __name__ == "__main__":
    unittest.main()
