import argparse
import contextlib
import datetime
import fcntl
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from sprite.document_workflow import read_original_sources, sha256_file, SourceChangedError
from sprite.retention import Retention, RetentionError, maintenance_lock
from sprite.desktop import DesktopService, ApiError


class FakeLLM:
    def __init__(self):
        self.calls = []

    def chat(self, messages, **kwargs):
        self.calls.append((messages, kwargs))
        return "# 专题知识体系\n## 创新与术语\n保留定量结果和来源间差异。"


class RetentionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.reports = self.root / "data/reports"
        self.absorbed = self.root / "data/papers/absorbed"
        (self.reports / "archive").mkdir(parents=True)
        self.absorbed.mkdir(parents=True)
        self.cfg = {"watch": {"report_dir": "data/reports"}, "ingest": {"papers_dir": "data/papers"}}
        self.manager = Retention(self.root, self.cfg)
        self.llm = FakeLLM()
        self.flags = []
        self.dossier_calls = []
        self.fake = patch("sprite.paper_dossier.build_dossier", side_effect=self.dossier)
        self.fake.start()
        self.addCleanup(self.fake.stop)
        self.network = patch("socket.socket.connect", side_effect=AssertionError("network forbidden"))
        self.network.start()
        self.addCleanup(self.network.stop)

    def dossier(self, pdf, report_dir, llm):
        self.dossier_calls.append(pdf)
        digest = sha256_file(pdf)
        report = report_dir / f"paper_{pdf.stem}_{digest}_dossier.md"
        text = f"# {pdf.stem}详细知识\n> 文件：{pdf.name}\n## 创新术语公式实验\nUniqueDossierTerm"
        report.write_text(text, encoding="utf-8")
        manifest = report.with_suffix(".dossier.json")
        record = {"version": 1, "kind": "paper_dossier", "pdf_sha256": digest, "report_sha256": sha256_file(report),
                  "blockers": self.flags, "warnings": [], "segments": [{"id": "p1", "page": 1, "part": 1}]}
        manifest.write_text(json.dumps(record), encoding="utf-8")
        return {**record, "path": str(report), "manifest": str(manifest), "reused": False}

    def note(self, name="2026-10-30_test.md", content="# CUDA\nFACT_BEFORE\nFormula: E=mc²\n术语 Kernel\n实验 91.27%\nFACT_TAIL"):
        path = self.reports / "archive" / name
        path.write_bytes(content.encode("utf-8"))
        return path

    def pdf(self, name="2610.35303.pdf"):
        path = self.absorbed / name
        path.write_bytes(b"%PDF-test-not-real")
        return path

    def test_old_daily_does_not_allow_deletion_or_call_model(self):
        self.pdf()
        self.note()
        (self.reports / "distill_2026-10-30_daily.md").write_text("old summary")
        result = self.manager.preview()
        self.assertIsNone(result["plan_id"])
        self.assertEqual(result["candidates"], [])
        self.assertEqual(self.llm.calls, [])
        self.assertEqual(self.dossier_calls, [])

    def test_prepare_retains_sources_cleanup_frees_files_but_keeps_knowledge(self):
        pdf, note = self.pdf(), self.note()
        before = note.read_bytes()
        result = self.manager.prepare(self.llm)
        self.assertTrue(pdf.exists() and note.exists())
        self.assertEqual(len(result["candidates"]), 2)
        self.assertEqual(len(result["retained_outputs"]), 2)
        logical = read_original_sources(self.reports, "2026-10-30")
        self.assertEqual(len(logical), 1)
        self.assertEqual(logical[0].text.encode("utf-8"), before)
        done = self.manager.cleanup(result["plan_id"])
        self.assertEqual(done["deleted_count"], 2)
        self.assertFalse(pdf.exists() or note.exists())
        logical = read_original_sources(self.reports, "2026-10-30")
        self.assertEqual(logical[0].text.encode("utf-8"), before)
        self.assertTrue(self.manager.kb.search("FACT_TAIL"))
        self.assertTrue(self.manager.kb.search("UniqueDossierTerm"))
        self.assertEqual(list(self.manager.directory.glob("pending-*")), [])
        self.assertTrue(self.manager.cleanup(result["plan_id"])["already_completed"])
        self.assertEqual(self.manager.preview()["reclaimable_bytes"], 0)

    def test_daily_after_cleanup_keeps_old_sources_when_new_note_arrives(self):
        import main
        day = str(datetime.date.today())
        old = self.note(f"{day}_old.md", "FACT_OLD_IN_ARCHIVE")
        result = self.manager.prepare(self.llm)
        self.manager.cleanup(result["plan_id"])
        self.assertFalse(old.exists())
        (self.reports / f"{day}_new.md").write_text("FACT_NEW_TODAY")
        cfg = {**self.cfg, "llm": {"base_url": "invalid://fixture", "api_key": "fake", "model": "fake", "temperature": 0}}
        with patch.object(main, "ROOT", self.root), patch.object(main, "load_config", return_value=cfg), \
             patch.object(main, "LLM", return_value=self.llm), patch.object(main, "usage_summary", return_value="offline"), \
             patch("sprite.obsidian_sync.sync_to_obsidian", return_value=None), contextlib.redirect_stdout(io.StringIO()):
            main.cmd_daily_digest(argparse.Namespace(date=day, prune=False))
        prompt = self.llm.calls[-1][0][-1]["content"]
        self.assertIn("FACT_OLD_IN_ARCHIVE", prompt)
        self.assertIn("FACT_NEW_TODAY", prompt)

    def test_changed_source_prevents_all_deletion(self):
        pdf, note = self.pdf(), self.note()
        result = self.manager.prepare(self.llm)
        note.write_text("changed")
        with self.assertRaises(RetentionError):
            self.manager.cleanup(result["plan_id"])
        self.assertTrue(pdf.exists() and note.exists())

    def test_changed_output_prevents_all_deletion(self):
        pdf, note = self.pdf(), self.note()
        result = self.manager.prepare(self.llm)
        (self.root / result["retained_outputs"][-1]).write_text("tampered output")
        with self.assertRaises(RetentionError):
            self.manager.cleanup(result["plan_id"])
        self.assertTrue(pdf.exists() and note.exists())
        with self.assertRaises(SourceChangedError):
            read_original_sources(self.reports)

    def test_collection_keeps_exact_crlf_and_tail_content(self):
        content = "# 原文\r\n\r\n" + "公式和术语abc\r\n" * 3000 + "FINAL_PAGE_RESULT"
        note = self.note(content=content)
        before = note.read_bytes()
        result = self.manager.prepare(self.llm)
        self.manager.cleanup(result["plan_id"])
        retained = read_original_sources(self.reports, "2026-10-30")
        self.assertEqual(retained[0].text.encode("utf-8"), before)

    def test_extraction_flags_protect_pdf_while_archived_note_can_be_consolidated(self):
        self.flags = ["图表未能完整提取"]
        pdf = self.pdf()
        note = self.note()
        result = self.manager.prepare(self.llm)
        self.assertEqual([x["kind"] for x in result["candidates"]], ["note"])
        self.assertTrue(any("图表" in x["reason"] for x in result["protected"]))
        self.manager.cleanup(result["plan_id"])
        self.assertTrue(pdf.exists())
        self.assertFalse(note.exists())

    def test_failed_dossier_preserves_pdf(self):
        pdf = self.pdf()
        with patch("sprite.paper_dossier.build_dossier", side_effect=RuntimeError("failed")):
            result = self.manager.prepare(self.llm)
        self.assertEqual(result["candidates"], [])
        self.assertTrue(pdf.exists())
        self.assertTrue(result["protected"])

    def test_pinned_source_before_or_after_prepare_blocks_removal(self):
        note = self.note()
        doc = self.manager.kb.documents()[0]
        self.manager.kb.set_pinned(doc["id"], True)
        result = self.manager.prepare(self.llm)
        self.assertEqual(result["candidates"], [])
        self.manager.kb.set_pinned(doc["id"], False)
        result = self.manager.prepare(self.llm)
        self.manager.kb.set_pinned(doc["id"], True)
        with self.assertRaises(RetentionError):
            self.manager.cleanup(result["plan_id"])
        self.assertTrue(note.exists())

    def test_pinned_dossier_protects_pdf(self):
        pdf = self.pdf()
        result = self.manager.prepare(self.llm)
        doc = next(d for d in self.manager.kb.documents() if d["path"].endswith("_dossier.md"))
        self.manager.kb.set_pinned(doc["id"], True)
        with self.assertRaises(RetentionError):
            self.manager.cleanup(result["plan_id"])
        self.assertTrue(pdf.exists())

    def test_model_failure_does_not_create_deletion_plan(self):
        note = self.note()
        with patch.object(self.llm, "chat", side_effect=RuntimeError("truncated")):
            with self.assertRaises(RuntimeError):
                self.manager.prepare(self.llm)
        self.assertTrue(note.exists())
        self.assertFalse((self.manager.directory / "latest.json").exists())

    def test_repeated_prepare_reuses_collection_and_retained_sources_are_not_duplicated(self):
        self.note()
        first = self.manager.prepare(self.llm)
        self.assertEqual(len(self.llm.calls), 1)
        second = self.manager.prepare(self.llm)
        self.assertEqual(len(self.llm.calls), 1)
        self.assertEqual(first["retained_outputs"], second["retained_outputs"])
        self.assertEqual(len(read_original_sources(self.reports, "2026-10-30")), 1)

    def test_outside_paths_and_symlink_are_not_deleted(self):
        outside = self.root / "outside.md"
        outside.write_text("sensitive")
        (self.reports / "archive/link.md").symlink_to(outside)
        result = self.manager.prepare(self.llm)
        self.assertEqual(result["candidates"], [])
        self.assertTrue(outside.exists())
        with self.assertRaises(RetentionError):
            self.manager.cleanup("../outside")
        alternate = Retention(self.root, {"watch": {"report_dir": str(self.root.parent)}} , self.manager.kb)
        with self.assertRaises(RetentionError):
            alternate.preview()

    def test_plan_cannot_add_source_without_retained_evidence(self):
        self.note()
        result = self.manager.prepare(self.llm)
        extra = self.note("2026-10-30_extra.md", "not retained")
        plan_path = self.manager.directory / f"{result['plan_id']}.json"
        plan = json.loads(plan_path.read_text())
        plan["candidates"].append({**self.manager._snapshot(extra), "kind": "note", "reason": "invalid"})
        plan_path.write_text(json.dumps(plan))
        with self.assertRaises(RetentionError):
            self.manager.cleanup(result["plan_id"])
        self.assertTrue(extra.exists())

    def test_unknown_candidate_kind_is_never_deletable(self):
        note = self.note()
        result = self.manager.prepare(self.llm)
        path = self.manager.directory / f"{result['plan_id']}.json"
        plan = json.loads(path.read_text())
        plan["candidates"][0]["kind"] = "other"
        path.write_text(json.dumps(plan))
        with self.assertRaises(RetentionError):
            self.manager.cleanup(result["plan_id"])
        self.assertTrue(note.exists())

    def test_pinned_custom_filename_or_hash_protects_pdf(self):
        pdf = self.pdf("my-method.pdf")
        note = self.note(content="# Custom paper\n> 文件：my-method.pdf\nvaluable")
        doc = self.manager.kb.documents()[0]
        self.manager.kb.set_pinned(doc["id"], True)
        result = self.manager.prepare(self.llm)
        self.assertEqual(result["candidates"], [])
        self.assertEqual(self.dossier_calls, [])
        self.assertTrue(pdf.exists() and note.exists())

    def test_missing_or_emptied_collection_manifest_blocks_future_daily(self):
        self.note()
        result = self.manager.prepare(self.llm)
        self.manager.cleanup(result["plan_id"])
        sidecar = next(self.reports.glob("*.collection.json"))
        original = sidecar.read_bytes()
        sidecar.unlink()
        with self.assertRaises(SourceChangedError):
            read_original_sources(self.reports, "2026-10-30")
        metadata = json.loads(original)
        metadata["sources"] = []
        sidecar.write_text(json.dumps(metadata))
        with self.assertRaises(SourceChangedError):
            read_original_sources(self.reports)

    def test_orphan_collection_is_preserved_and_safe_recovery_can_be_reused(self):
        note = self.note()
        first = self.manager.prepare(self.llm)
        report = self.root / first["retained_outputs"][0]
        before = report.read_bytes()
        report.with_suffix(".collection.json").unlink()
        recovered = self.manager.prepare(self.llm)
        self.assertNotEqual(first["retained_outputs"], recovered["retained_outputs"])
        self.assertEqual(report.read_bytes(), before)
        self.assertTrue(note.exists())
        again = self.manager.prepare(self.llm)
        self.assertEqual(again["retained_outputs"], recovered["retained_outputs"])
        self.assertEqual(len(self.llm.calls), 2)

    def test_directory_sync_failure_prevents_deletion(self):
        note = self.note()
        result = self.manager.prepare(self.llm)
        with patch("sprite.retention.sync_directory", side_effect=OSError("disk flush failed")):
            with self.assertRaises(OSError):
                self.manager.cleanup(result["plan_id"])
        self.assertTrue(note.exists())

    def test_archiving_dossier_keeps_its_manifest_pair_together(self):
        from sprite.mind.knowledge import archive_reports
        self.pdf()
        result = self.manager.prepare(self.llm)
        path = next(self.root / p for p in result["retained_outputs"] if p.endswith("_dossier.md"))
        moved = archive_reports(self.reports, [path.name])
        self.assertEqual(moved, [])
        self.assertTrue(path.exists() and path.with_suffix(".dossier.json").exists())

    def test_unlink_failure_can_resume_without_loss_or_duplicate_count(self):
        self.note()
        result = self.manager.prepare(self.llm)
        unlink = Path.unlink
        def fail_pending(path, *args, **kwargs):
            if path.name.startswith("pending-"):
                raise OSError("simulated")
            return unlink(path, *args, **kwargs)
        with patch.object(Path, "unlink", fail_pending):
            with self.assertRaises(OSError):
                self.manager.cleanup(result["plan_id"])
        self.assertTrue(list(self.manager.directory.glob("pending-*")))
        done = self.manager.cleanup(result["plan_id"])
        self.assertEqual(done["deleted_count"], 1)
        self.assertEqual(done["released_bytes"], result["reclaimable_bytes"])

    def test_knowledge_writer_lock_blocks_prepare_and_cleanup(self):
        self.note()
        result = self.manager.prepare(self.llm)
        with maintenance_lock(self.root):
            with self.assertRaises(RetentionError):
                self.manager.prepare(self.llm)
            with self.assertRaises(RetentionError):
                self.manager.cleanup(result["plan_id"])


class RetentionApiTests(unittest.TestCase):
    def test_confirmation_and_plan_id_are_required_before_queueing(self):
        with tempfile.TemporaryDirectory() as directory:
            service = DesktopService(directory, {"watch": {}, "llm": {}})
            try:
                with patch.object(service, "submit", return_value={"id": "fake"}) as submit:
                    for body in ({}, {"confirm": True}, {"confirm": True, "reviewed": False, "plan_id": "a" * 32},
                                 {"confirm": True, "reviewed": True, "plan_id": "../anything"}):
                        with self.assertRaises(ApiError):
                            service.route("POST", "/v1/storage/cleanup", {}, body)
                    submit.assert_not_called()
                    service.route("POST", "/v1/storage/cleanup", {}, {"confirm": True, "reviewed": True, "plan_id": "a" * 32})
                    self.assertEqual(submit.call_args.args, ("retention_cleanup", {"plan_id": "a" * 32}))
                    with self.assertRaises(ApiError):
                        service.route("POST", "/v1/storage/prepare", {}, {"topic": "test"})
                    service.route("POST", "/v1/storage/prepare", {}, {"confirm": True, "topic": "  CUDA  "})
                    self.assertEqual(submit.call_args.args, ("retention_prepare", {"topic": "CUDA"}))
            finally:
                service.close()


if __name__ == "__main__":
    unittest.main()
