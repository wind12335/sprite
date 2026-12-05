"""Offline workflow regressions: every writable path lives in TemporaryDirectory."""

import argparse
import contextlib
import datetime
import io
import json
import re
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch

import main
from sprite import document_workflow as workflow
from sprite.mind import Knowledge, archive_reports


class FakeLLM:
    def __init__(self):
        self.calls = []
        self.effect = None

    def chat(self, messages, **kwargs):
        self.calls.append((messages, kwargs))
        if self.effect:
            self.effect()
        if messages[0].get("role") == "system" and "你是论文总结员" in messages[0]["content"]:
            # 论文全文总结调用：返回满足 1200～2000 字符预算的合成正文
            return "# Fake paper summary\n\n" + "合成的论文全文总结，仅用于离线测试。" * 70
        text = messages[-1]["content"]
        facts = list(dict.fromkeys(re.findall(r"FACT_[A-Z0-9_]+", text)))
        names = list(dict.fromkeys(re.findall(r"【文件：([^】]+)】", text)))
        return "# Fake summary\n" + "\n".join(facts + names)

    @property
    def prompts(self):
        return [messages[-1]["content"] for messages, _ in self.calls]


CALLS_PER_ONE_PAGE_PAPER = 2   # 1 次逐页证据笔记 + 1 次全文总结（单页PDF）


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.reports = self.root / "data/reports"
        self.papers = self.root / "data/papers"
        self.reports.mkdir(parents=True)
        self.papers.mkdir(parents=True)
        self.today = str(datetime.date.today())
        self.output = self.reports / f"distill_{self.today}_daily.md"
        self.llm = FakeLLM()
        self.cfg = {
            "llm": {"base_url": "invalid://offline", "api_key": "", "model": "fake",
                    "temperature": 0},
            "watch": {"report_dir": "data/reports", "keywords": ["CUDA"]},
            "ingest": {"papers_dir": "data/papers", "hf_blog": False},
        }
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(main, "ROOT", self.root))
        self.stack.enter_context(patch.object(main, "load_config", return_value=self.cfg))
        self.stack.enter_context(patch.object(main, "LLM", return_value=self.llm))
        self.stack.enter_context(patch.object(main, "usage_summary", return_value="offline"))
        self.sync = self.stack.enter_context(patch("sprite.obsidian_sync.sync_to_obsidian", return_value=None))
        self.stack.enter_context(patch("socket.socket.connect", side_effect=AssertionError("network forbidden")))
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        # Only tests explicitly simulating pdftotext may call subprocess.run.
        self.process = self.stack.enter_context(patch("subprocess.run", side_effect=AssertionError("process forbidden")))

    def write(self, name, text):
        path = self.reports / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def pdf(self, name="same.pdf", content=b"%PDF-fake-A"):
        path = self.papers / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def extracted(self, text="FACT_PAPER", code=0):
        # Dossiers use three read-only Poppler commands and structured per-page notes.
        if text:
            text += "\n" + "Synthetic readable paper evidence. " * 3
        def run(command, **kwargs):
            outputs = {"pdfinfo": "Pages: 1\n", "pdftotext": text,
                       "pdfimages": "page num type width height\n--------------------------\n"}
            return subprocess.CompletedProcess(command, code if command[0] == "pdftotext" else 0,
                                               outputs[command[0]], "simulated error")
        self.process.side_effect = run
        def chat(messages, **kwargs):
            answer = FakeLLM.chat(self.llm, messages, **kwargs)
            if "你是论文总结员" in messages[0]["content"]:
                return answer                      # 全文总结调用返回 markdown 本体，不包 JSON
            return json.dumps({"markdown": answer, "unresolved": []})
        self.llm.chat = chat

    def daily(self, prune=False):
        main.cmd_daily_digest(argparse.Namespace(date=self.today, prune=prune))

    def manifest(self):
        return json.loads(workflow.source_manifest(self.output).read_text(encoding="utf-8"))

    def test_archived_a_then_new_b_includes_both_and_skips_same_inputs(self):
        a = self.write(f"{self.today}_A.md", "# CUDA\nFACT_A")
        self.daily(prune=True)
        self.assertFalse(a.exists())
        self.assertTrue((self.reports / "archive" / a.name).exists())
        self.assertEqual(len(self.llm.calls), 1)
        b = self.write(f"{self.today}_B.md", "# CUDA\nFACT_B")
        self.daily(prune=True)
        self.assertEqual(len(self.llm.calls), 2)
        text = self.output.read_text(encoding="utf-8")
        self.assertIn("FACT_A", text)
        self.assertIn("FACT_B", text)
        for name in (a.name, b.name):
            self.assertIn(name, text)
        entries = self.manifest()["sources"]
        self.assertEqual({s["path"] for s in entries}, {f"archive/{a.name}", f"archive/{b.name}"})
        for entry in entries:
            self.assertEqual(entry["sha256"], workflow.sha256_file(self.reports / entry["path"]))
        self.daily(prune=True)
        self.assertEqual(len(self.llm.calls), 2)
        self.assertTrue(Knowledge(self.reports).search("FACT_A"))

    def test_recursive_archive_and_date_prefix_and_summary_exclusion(self):
        self.write(f"archive/2026/deep/{self.today}A.md", "FACT_DEEP")
        self.write(f"archive/distill_{self.today}_daily.md", "FACT_EXCLUDED")
        self.write("1999-01-01_other.md", "FACT_OTHER")
        self.daily()
        text = self.output.read_text(encoding="utf-8")
        self.assertIn("FACT_DEEP", text)
        self.assertNotIn("FACT_EXCLUDED", text)
        self.assertNotIn("FACT_OTHER", text)

    def test_long_tail_is_mapped_and_prompts_are_bounded(self):
        text = ("正文1234567890\n" * 14000) + "FACT_FINAL_TAIL"
        self.write(f"{self.today}_long.md", text)
        self.daily()
        self.assertGreater(len(self.llm.calls), 5)
        self.assertTrue(all(len(p) < workflow.BATCH_CHARS + 1200 for p in self.llm.prompts))
        self.assertTrue(any("FACT_FINAL_TAIL" in p for p in self.llm.prompts[:-1]))
        self.assertIn("FACT_FINAL_TAIL", self.output.read_text(encoding="utf-8"))
        self.assertEqual((self.reports / f"{self.today}_long.md").read_text(encoding="utf-8"), text)
        # Packing itself must preserve every character, including whitespace.
        raw = " \n" + "xyz" * 17000 + "\n END "
        batches = workflow._batches([("source.md", raw)])
        restored = "".join(batch.replace("\n\n【文件：source.md】\n", "") for batch in batches)
        self.assertEqual(restored, raw)
        self.assertTrue(all(len(batch) <= workflow.BATCH_CHARS for batch in batches))

    def test_multilevel_reduce_keeps_tail(self):
        class Reducer(FakeLLM):
            def chat(self, messages, **kwargs):
                answer = super().chat(messages, **kwargs)
                return answer + "\n" + "summary evidence " * 220
        model = Reducer()
        result = workflow.bounded_summary(model, [("long.md", "a" * 160000 + "FACT_TAIL")], "Summarize")
        self.assertIn("FACT_TAIL", result)
        self.assertTrue(any("中间摘要 2." in p for p in model.prompts))

    def test_noncompressing_model_fails_without_truncating(self):
        model = Mock()
        model.chat.return_value = "x" * 20000
        with self.assertRaisesRegex(RuntimeError, "未压缩"):
            workflow.bounded_summary(model, [("long.md", "x" * 30000)], "summarize")

    def test_source_change_during_generation_preserves_previous_pair(self):
        a = self.write(f"{self.today}_A.md", "FACT_A")
        self.daily()
        previous = self.output.read_bytes(), workflow.source_manifest(self.output).read_bytes()
        self.write(f"{self.today}_B.md", "FACT_B")
        self.llm.effect = lambda: a.write_text("FACT_CHANGED", encoding="utf-8")
        with self.assertRaises(workflow.SourceChangedError):
            self.daily(prune=True)
        self.assertEqual(previous, (self.output.read_bytes(), workflow.source_manifest(self.output).read_bytes()))
        self.assertTrue(a.exists())

    def test_new_source_during_generation_aborts(self):
        self.write(f"{self.today}_A.md", "FACT_A")
        self.llm.effect = lambda: self.write(f"{self.today}_B.md", "FACT_B")
        with self.assertRaises(workflow.SourceChangedError):
            self.daily()
        self.assertFalse(self.output.exists())

    def test_source_change_before_model_prevents_request(self):
        a = workflow.Source("a.md", "a" * 64, "FACT_A")
        b = workflow.Source("a.md", "b" * 64, "FACT_B")
        with self.assertRaises(workflow.SourceChangedError):
            workflow.generate_summary(self.reports, self.output, Mock(side_effect=[[a], [b]]),
                                      self.llm, "summarize")
        self.assertFalse(self.llm.calls)

    def test_archive_move_during_generation_does_not_lose_source(self):
        a = self.write(f"{self.today}_A.md", "FACT_A")
        self.llm.effect = lambda: archive_reports(self.reports, [a.name])
        self.daily()
        self.assertIn("FACT_A", self.output.read_text(encoding="utf-8"))
        self.assertEqual(self.manifest()["sources"][0]["path"], f"archive/{a.name}")
        self.llm.effect = None
        self.daily()
        self.assertEqual(len(self.llm.calls), 1)

    def test_archive_collision_keeps_all_inputs(self):
        name = f"{self.today}_same.md"
        self.write("archive/" + name, "FACT_A")
        self.write(name, "FACT_B")
        self.daily(prune=True)
        self.assertEqual(len(workflow.original_reports(self.reports)), 2)
        self.daily()
        self.assertEqual(len(self.llm.calls), 1)
        self.assertEqual({p.read_text(encoding="utf-8") for p in workflow.original_reports(self.reports)},
                         {"FACT_A", "FACT_B"})

    def test_output_hash_mismatch_and_corrupt_manifest_do_not_skip(self):
        self.write(f"{self.today}_A.md", "FACT_A")
        self.daily()
        self.output.write_text("interrupted write", encoding="utf-8")
        self.daily()
        self.assertEqual(len(self.llm.calls), 2)
        workflow.source_manifest(self.output).write_text("{", encoding="utf-8")
        self.daily()
        self.assertEqual(len(self.llm.calls), 3)

    def test_manifest_replace_failure_rolls_back_and_cleans_temporaries(self):
        self.write(f"{self.today}_A.md", "FACT_A")
        self.daily()
        previous = self.output.read_bytes(), workflow.source_manifest(self.output).read_bytes()
        self.write(f"{self.today}_B.md", "FACT_B")
        replace = workflow.os.replace
        def fail_manifest(src, dst):
            if Path(dst) == workflow.source_manifest(self.output):
                raise OSError("simulated sidecar failure")
            return replace(src, dst)
        with patch.object(workflow.os, "replace", side_effect=fail_manifest):
            with self.assertRaises(OSError):
                self.daily()
        self.assertEqual(previous, (self.output.read_bytes(), workflow.source_manifest(self.output).read_bytes()))
        self.assertFalse(list(self.reports.glob(".*.tmp")))

    def test_undigested_dates_finds_archives_and_updated_inputs(self):
        self.write(f"archive/nested/{self.today}_A.md", "FACT_A")
        self.assertIn((self.today, 1), main._undigested_dates(self.reports))
        self.daily()
        self.assertNotIn((self.today, 1), main._undigested_dates(self.reports))
        self.write(f"{self.today}_B.md", "FACT_B")
        self.assertIn((self.today, 2), main._undigested_dates(self.reports))

    def test_distill_uses_archives_and_same_bounded_cached_workflow(self):
        a = self.write(f"{self.today}_A.md", "# CUDA\nFACT_A\n" + "CUDA details " * 2500 + "FACT_TAIL")
        self.write(f"archive/deep/{self.today}_B.md", "# CUDA\nFACT_B")
        args = argparse.Namespace(topic="CUDA", max_files=10, prune=True)
        main.cmd_distill(args)
        output = self.reports / f"distill_{self.today}_CUDA.md"
        self.assertIn("FACT_TAIL", output.read_text(encoding="utf-8"))
        self.assertFalse(a.exists())
        self.assertTrue(workflow.source_manifest(output).exists())
        count = len(self.llm.calls)
        main.cmd_distill(args)
        self.assertEqual(len(self.llm.calls), count)
        self.assertTrue(Knowledge(self.reports).search("FACT_B"))

    def test_same_pdf_name_different_content_is_not_skipped_or_overwritten(self):
        first = self.pdf(content=b"%PDF-first")
        self.extracted("FACT_FIRST")
        main.cmd_paper(argparse.Namespace(files=[str(first)]))
        first_note = workflow.original_reports(self.reports)[0]
        (self.reports / "archive").mkdir(exist_ok=True)
        first_note.rename(self.reports / "archive" / first_note.name)
        first_note.with_suffix(".dossier.json").rename(
            (self.reports / "archive" / first_note.name).with_suffix(".dossier.json"))
        second = self.pdf(content=b"%PDF-second")
        self.extracted("FACT_SECOND")
        main.cmd_paper(argparse.Namespace(files=[str(second)]))
        self.assertEqual(len(self.llm.calls), 2 * CALLS_PER_ONE_PAGE_PAPER)
        self.assertEqual(len(workflow.original_reports(self.reports)), 2)
        originals = list((self.papers / "absorbed").glob("*.pdf"))
        self.assertEqual({p.read_bytes() for p in originals}, {b"%PDF-first", b"%PDF-second"})
        for note in workflow.original_reports(self.reports):
            self.assertIn("sprite-paper-source:", note.read_text(encoding="utf-8"))
        renamed = self.pdf("renamed.pdf", b"%PDF-first")
        main.cmd_paper(argparse.Namespace(files=[str(renamed)]))
        self.assertEqual(len(self.llm.calls), 2 * CALLS_PER_ONE_PAGE_PAPER)   # 改名同内容：复用，不再调用模型
        self.assertEqual(self.process.call_count, 6)
        self.assertFalse(renamed.exists())
        self.assertEqual(self.sync.call_count, 3)  # Reuse still repairs/retries sync.

    def test_paper_old_hash_marked_summary_does_not_block_dossier_upgrade(self):
        pdf = self.pdf()
        old = self.write(f"{self.today}_paper_same.md",
                         workflow.paper_source_marker(pdf, workflow.sha256_file(pdf)) + "\nFACT_OLD")
        before = old.read_bytes()
        self.extracted()
        main.cmd_paper(argparse.Namespace(files=[str(pdf)]))
        self.assertEqual(len(self.llm.calls), CALLS_PER_ONE_PAGE_PAPER)
        self.assertEqual(old.read_bytes(), before)
        self.assertEqual(len(list(self.reports.glob("*.dossier.json"))), 1)

    def test_paper_legacy_note_and_retained_pdf_still_require_dossier_upgrade(self):
        old = self.write(f"archive/{self.today}_paper_same.md", "> 论文：old\n> 文件：same.pdf\nFACT_OLD")
        before = old.read_bytes()
        self.pdf("absorbed/same.pdf")
        pdf = self.pdf()
        self.extracted()
        main.cmd_paper(argparse.Namespace(files=[str(pdf)]))
        self.assertEqual(len(self.llm.calls), CALLS_PER_ONE_PAGE_PAPER)
        self.assertEqual(old.read_bytes(), before)
        again = self.pdf()
        main.cmd_paper(argparse.Namespace(files=[str(again)]))
        # 同内容再来：复用已校验的详细稿，模型调用数不增加（证据与总结都不重跑）
        self.assertEqual(len(self.llm.calls), CALLS_PER_ONE_PAGE_PAPER)
        different = self.pdf(content=b"%PDF-different")
        main.cmd_paper(argparse.Namespace(files=[str(different)]))
        self.assertEqual(len(self.llm.calls), 2 * CALLS_PER_ONE_PAGE_PAPER)

    def test_shelve_preserves_every_copy_and_external_originals(self):
        for _ in range(3):
            pdf = self.pdf()
            dest = main._shelve_pdf(pdf, self.papers)
            self.assertTrue(dest.exists())
        self.assertEqual(len(list((self.papers / "absorbed").glob("*.pdf"))), 3)
        self.assertEqual(main._shelve_pdf(dest, self.papers), dest)
        outside = self.root / "external.pdf"
        outside.write_bytes(b"%PDF-external")
        self.assertEqual(main._shelve_pdf(outside, self.papers), outside)
        self.assertTrue(outside.exists())

    def test_pdf_return_code_even_with_stdout_is_failure(self):
        pdf = self.pdf()
        self.extracted("partial extracted text", code=7)
        with self.assertRaises(SystemExit) as caught:
            main.cmd_paper(argparse.Namespace(files=[str(pdf)]))
        self.assertEqual(caught.exception.code, 1)
        self.assertTrue(pdf.exists())
        self.assertFalse(self.llm.calls)
        self.assertFalse(workflow.original_reports(self.reports))
        self.sync.assert_not_called()

    def test_missing_empty_timeout_and_model_errors_are_nonzero(self):
        pdf = self.pdf()
        cases = ["missing", "empty", "timeout", "model", "blank_model"]
        for case in cases:
            with self.subTest(case=case):
                self.extracted("" if case == "empty" else "FACT_PAPER")
                self.llm.effect = None
                if case == "timeout":
                    self.process.side_effect = subprocess.TimeoutExpired("pdftotext", 60)
                if case == "model":
                    self.llm.effect = Mock(side_effect=RuntimeError("fake model failure"))
                if case == "blank_model":
                    model_patch = patch.object(self.llm, "chat", return_value=" ")
                else:
                    model_patch = contextlib.nullcontext()
                path = self.papers / "missing.pdf" if case == "missing" else pdf
                with model_patch, self.assertRaises(SystemExit) as caught:
                    main.cmd_paper(argparse.Namespace(files=[str(path)]))
                self.assertEqual(caught.exception.code, 1)
                self.assertTrue(pdf.exists())
                self.assertFalse(workflow.original_reports(self.reports))

    def test_pdf_change_during_model_is_not_committed(self):
        pdf = self.pdf()
        self.extracted()
        self.llm.effect = lambda: pdf.write_bytes(b"%PDF-changed")
        with self.assertRaises(SystemExit):
            main.cmd_paper(argparse.Namespace(files=[str(pdf)]))
        self.assertTrue(pdf.exists())
        self.assertFalse(workflow.original_reports(self.reports))

    def test_paper_atomic_save_failure_keeps_pending_original(self):
        pdf = self.pdf()
        self.extracted()
        with patch("sprite.paper_dossier._stage", side_effect=OSError("disk failure")):
            with self.assertRaises(SystemExit):
                main.cmd_paper(argparse.Namespace(files=[str(pdf)]))
        self.assertTrue(pdf.exists())
        self.sync.assert_not_called()

    def test_paper_list_continues_after_error_and_retains_blocked_pdf(self):
        blocked = self.pdf("blocked.pdf")
        good = self.pdf("good.pdf", b"%PDF-good")
        self.extracted()
        run = self.process.side_effect
        def images(command, **kwargs):
            if command[0] == "pdfimages" and str(blocked) in command:
                return subprocess.CompletedProcess(command, 0, "page num type\n1 0 image 100 100\n", "")
            return run(command, **kwargs)
        self.process.side_effect = images
        with self.assertRaises(SystemExit) as caught:
            main.cmd_paper(argparse.Namespace(files=[str(self.papers / "missing.pdf"), str(blocked), str(good)]))
        self.assertEqual(caught.exception.code, 1)
        self.assertTrue(blocked.exists())
        self.assertFalse(good.exists())           # 成功且无阻断 → 已归档离开待处理目录
        self.assertEqual(len(self.llm.calls), 2 * CALLS_PER_ONE_PAGE_PAPER)
        self.assertEqual(self.sync.call_count, 2)
        self.assertEqual((self.papers / "absorbed/good.pdf").read_bytes(), b"%PDF-good")

    def ingest_fakes(self):
        self.stack.enter_context(patch("sprite.flow.ingest.fetch_arxiv", return_value=[]))
        self.stack.enter_context(patch("sprite.flow.ingest.fetch_hf_daily", return_value=[]))
        self.stack.enter_context(patch("sprite.flow.ingest.fetch_hf_blog", return_value=[]))
        return self.stack.enter_context(patch("sprite.flow.ingest.download_pdfs", return_value=[]))

    def test_ingest_retains_all_seen_ids_and_absorbs_old_pending(self):
        seen_file = self.root / "data/ingest_seen.json"
        seen = [f"{i:05d}" for i in range(3005)]
        seen_file.write_text(json.dumps(seen), encoding="utf-8")
        pdf = self.pdf("nested/retry.PDF")
        absorbed = self.pdf("absorbed/already.pdf")
        self.ingest_fakes()
        with patch.object(main, "cmd_paper") as paper, patch.object(main, "acquire_lock") as lock:
            main.cmd_ingest(argparse.Namespace(absorb=True))
        self.assertEqual(json.loads(seen_file.read_text(encoding="utf-8")), seen)
        paper.assert_called_once()
        self.assertEqual(paper.call_args.args[0].files, [str(pdf)])
        self.assertNotIn(str(absorbed), paper.call_args.args[0].files)
        lock.assert_not_called()

    def test_ingest_atomic_seen_failure_preserves_history(self):
        seen_file = self.root / "data/ingest_seen.json"
        seen_file.write_text('["000-old"]', encoding="utf-8")
        download = self.ingest_fakes()
        def fetched(items, papers_dir, seen, maximum):
            seen.add("zzz-new")
            return []
        download.side_effect = fetched
        with patch.object(workflow.os, "replace", side_effect=OSError("disk error")):
            with self.assertRaises(OSError):
                main.cmd_ingest(argparse.Namespace(absorb=False))
        self.assertEqual(seen_file.read_text(encoding="utf-8"), '["000-old"]')
        self.assertFalse(list(seen_file.parent.glob(".*.tmp")))

    def test_ingest_bad_seen_is_not_silently_reset(self):
        seen_file = self.root / "data/ingest_seen.json"
        seen_file.write_text("broken", encoding="utf-8")
        self.ingest_fakes()
        with self.assertRaises(ValueError):
            main.cmd_ingest(argparse.Namespace(absorb=True))
        self.assertEqual(seen_file.read_text(encoding="utf-8"), "broken")

    def test_ingest_absorb_propagates_pending_pdf_failure(self):
        self.pdf()
        self.ingest_fakes()
        self.extracted(code=1)
        with self.assertRaises(SystemExit) as caught:
            main.cmd_ingest(argparse.Namespace(absorb=True))
        self.assertEqual(caught.exception.code, 1)

    def test_ingest_changed_news_preserves_previous_original(self):
        self.cfg["ingest"]["hf_blog"] = True
        self.ingest_fakes()
        posts = [{"title": "first", "link": "https://invalid.example/first"}]
        with patch("sprite.flow.ingest.fetch_hf_blog", return_value=posts):
            main.cmd_ingest(argparse.Namespace(absorb=False))
        first = workflow.original_reports(self.reports)[0]
        before = first.read_bytes()
        posts = [{"title": "second", "link": "https://invalid.example/second"}]
        with patch("sprite.flow.ingest.fetch_hf_blog", return_value=posts):
            main.cmd_ingest(argparse.Namespace(absorb=False))
            main.cmd_ingest(argparse.Namespace(absorb=False))
        self.assertEqual(first.read_bytes(), before)
        self.assertEqual(len(workflow.original_reports(self.reports)), 2)

    def test_cli_paper_failure_exits_nonzero(self):
        pdf = self.pdf()
        self.extracted(code=1)
        with patch.object(main, "acquire_lock") as lock, \
             patch.object(main, "install_timestamped_print"), \
             patch("sys.argv", ["main.py", "paper", str(pdf)]), \
             self.assertRaises(SystemExit) as caught:
            main.main()
        self.assertEqual(caught.exception.code, 1)
        lock.assert_called_once_with("knowledge")

    def test_qq_auto_token_is_not_logged_even_as_prefix(self):
        token = "SYNTHETIC_NAPCAT_TOKEN_DO_NOT_LOG"
        self.cfg.update({"qq": {"ws_url": "ws://user:URL_SECRET@invalid.example/?token=QUERY_SECRET"}, "llm_screen": {},
                         "persona": {}, "housekeep": {}})
        client = Mock(run=AsyncMock())
        output = io.StringIO()
        with patch.object(main, "_read_napcat_ws_token", return_value=token), \
             patch("sprite.qq.OneBotClient", return_value=client), \
             patch("sprite.qq.QqAgent"), \
             patch("sprite.housekeep.maybe_daily_housekeep"), \
             contextlib.redirect_stdout(output):
            main.asyncio.run(main.cmd_qq(argparse.Namespace()))
        self.assertNotIn(token, output.getvalue())
        self.assertNotIn(token[:6], output.getvalue())
        self.assertNotIn("URL_SECRET", output.getvalue())
        self.assertNotIn("QUERY_SECRET", output.getvalue())
        client.run.assert_awaited_once()

    def test_dispatch_uses_shared_knowledge_lock_and_independent_qq_lock(self):
        cases = [("paper", []), ("ingest", []), ("daily-digest", []), ("distill", ["CUDA"]), ("qq", [])]
        for command, arguments in cases:
            with self.subTest(command=command):
                with patch.object(main, "cmd_" + command.replace("-", "_")), \
                     patch.object(main, "acquire_lock") as lock, \
                     patch.object(main, "report_state"), \
                     patch.object(main, "finish_platform"), \
                     patch.object(main, "install_timestamped_print"), \
                     patch("sys.argv", ["main.py", command] + arguments):
                    main.main()
                lock.assert_called_once_with("qq" if command == "qq" else "knowledge")


if __name__ == "__main__":
    unittest.main()
