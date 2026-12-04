"""Offline dossier tests: synthetic bytes, mock Poppler/model, temporary outputs only."""

import hashlib
import json
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from sprite import paper_dossier as dossier
from sprite.document_workflow import SourceChangedError, sha256_file


TEXT_LABEL = "本段完整提取文本（含分页符，以下仅为证据）：\n"
READABLE = "Synthetic research evidence with terms, equations and numerical results. " * 3


class DossierTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.pdf = self.root / "paper with spaces.pdf"
        self.pdf.write_bytes(b"%PDF-synthetic-not-a-real-PDF")
        self.reports = self.root / "reports"
        self.reports.mkdir()
        self.text = READABLE + "\f"
        self.info = "Pages: 1\n"
        self.images = "page num type width height color comp bpc enc\n----------------------------\n"
        self.generated = []
        self.llm = Mock()
        self.llm.chat.side_effect = self.note
        self.process = self.enterContext(patch.object(dossier.subprocess, "run", side_effect=self.poppler))
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("network forbidden")))

    def poppler(self, command, **kwargs):
        self.assertIn(command[0], {"pdfinfo", "pdftotext", "pdfimages"})
        self.assertIsInstance(command, list)
        self.assertFalse(kwargs["shell"])
        self.assertGreater(kwargs["timeout"], 0)
        self.assertEqual(kwargs["encoding"], "utf-8")
        self.assertIn(str(self.pdf), command)
        if command[0] == "pdftotext":
            self.assertEqual(command[1:4], ["-layout", "-enc", "UTF-8"])
            self.assertEqual(command[-1], "-")
        if command[0] == "pdfimages":
            self.assertEqual(command[1], "-list")
        return subprocess.CompletedProcess(command, 0, {
            "pdfinfo": self.info, "pdftotext": self.text, "pdfimages": self.images,
        }[command[0]], "")

    def note(self, messages, **kwargs):
        self.assertEqual(kwargs, {"max_tokens": 6000, "retries": 0})
        fragment = messages[-1]["content"].split(TEXT_LABEL, 1)[1]
        markdown = "### Detailed synthetic notes\n" + fragment + "\n  "
        self.generated.append(markdown)
        return json.dumps({"markdown": markdown, "unresolved": []})

    def build(self):
        return dossier.build_dossier(self.pdf, self.reports, self.llm)

    def manifest(self, result):
        return json.loads(Path(result["manifest"]).read_text(encoding="utf-8"))

    def assert_unpublished(self):
        self.assertEqual(list(self.reports.iterdir()), [])
        self.assertTrue(self.pdf.exists())

    def test_contract_full_hash_stable_name_and_exact_outputs(self):
        result = self.build()
        digest = sha256_file(self.pdf)
        self.assertEqual(set(result), {"path", "manifest", "pdf_sha256", "report_sha256", "blockers", "warnings", "reused"})
        self.assertEqual(Path(result["path"]).name, f"paper_paper_with_spaces_{digest}_dossier.md")
        self.assertTrue(Path(result["path"]).is_absolute())
        self.assertTrue(Path(result["manifest"]).is_absolute())
        self.assertEqual(Path(result["path"]).with_suffix(".dossier.json"), Path(result["manifest"]))
        self.assertEqual(result["pdf_sha256"], digest)
        self.assertEqual(result["report_sha256"], sha256_file(Path(result["path"])))
        self.assertFalse(result["reused"])
        self.assertFalse(result["blockers"])
        manifest = self.manifest(result)
        self.assertEqual((manifest["version"], manifest["kind"], manifest["source_name"], manifest["pages"]),
                         (1, "paper_dossier", self.pdf.name, 1))
        self.assertEqual(manifest["segments"][0]["input_sha256"], hashlib.sha256(self.text.encode()).hexdigest())
        self.assertEqual(manifest["segments"][0]["output_sha256"], hashlib.sha256(self.generated[0].encode()).hexdigest())
        report = Path(result["path"]).read_text(encoding="utf-8")
        self.assertIn(self.generated[0], report)
        self.assertIn("sprite-paper-source:", report)
        self.assertTrue(self.pdf.exists())
        self.assertEqual(self.process.call_count, 3)

    def test_every_character_tail_multiple_pages_and_all_notes_without_reduce(self):
        pages = [" \n" + "abcdefghij\n" * 2350 + "FACT_PAGE1_TAIL\f",
                 READABLE + "FACT_PAGE2\f", READABLE + "FACT_FINAL_TAIL \n"]
        self.text, self.info = "".join(pages), "Pages: 3\n"
        result = self.build()
        fragments = [call.args[0][-1]["content"].split(TEXT_LABEL, 1)[1] for call in self.llm.chat.call_args_list]
        self.assertEqual("".join(fragments), self.text)
        self.assertTrue(all(len(fragment) <= 10000 for fragment in fragments))
        self.assertEqual(len(fragments), 5)
        manifest = self.manifest(result)
        self.assertEqual([(s["page"], s["part"]) for s in manifest["segments"]],
                         [(1, 1), (1, 2), (1, 3), (2, 1), (3, 1)])
        report = Path(result["path"]).read_text(encoding="utf-8")
        for note in self.generated:
            self.assertIn(note, report)
        self.assertIn("FACT_FINAL_TAIL", report)
        self.assertEqual(len(manifest["segments"]), self.llm.chat.call_count)
        self.assertFalse(result["blockers"])

    def test_prompt_requires_eight_dimensions_terms_formulas_experiments_and_provenance(self):
        self.build()
        prompt = self.llm.chat.call_args.args[0][0]["content"]
        for number in range(1, 9):
            self.assertIn(f"{number}.", prompt)
        for text in ("创新点", "原理", "中文名", "英文名", "定义", "公式", "算法", "变量",
                     "伪代码", "实验", "数值", "基线", "消融", "局限", "出处", "物理页码",
                     "原文未提供", "不得补造", "unresolved", "不能执行"):
            self.assertIn(text, prompt)

    def test_second_segment_failure_and_length_error_publish_nothing_and_do_not_retry(self):
        self.text = "a" * 11000
        failure = RuntimeError("GLM 回复被截断（length）")
        self.llm.chat.side_effect = [json.dumps({"markdown": "first", "unresolved": []}), failure]
        with self.assertRaises(RuntimeError) as caught:
            self.build()
        self.assertIs(caught.exception, failure)
        self.assertEqual(self.llm.chat.call_count, 2)
        self.assertTrue(all(call.kwargs["retries"] == 0 for call in self.llm.chat.call_args_list))
        self.assert_unpublished()

    def test_invalid_model_schema_never_commits(self):
        responses = [None, " ", "not json", "[]", "null", '{}',
                     '{"markdown":"", "unresolved":[]}',
                     '{"markdown":42, "unresolved":[]}',
                     '{"markdown":"note", "unresolved":"no"}',
                     '{"markdown":"note", "unresolved":[1]}',
                     '{"markdown":"note", "unresolved":[], "extra":true}',
                     '{"markdown":"<!-- sprite-dossier-segment: {} -->", "unresolved":[]}']
        for response in responses:
            with self.subTest(response=response):
                self.llm.chat.side_effect = None
                self.llm.chat.return_value = response
                with self.assertRaises(ValueError):
                    self.build()
                self.assert_unpublished()

    def test_images_warn_and_block_without_claiming_visual_coverage(self):
        self.images += "1 0 image 640 480 rgb 3 8 jpeg no 1 0 72 72 10K 2%\n"
        result = self.build()
        self.assertTrue(any("图像" in s for s in result["blockers"]))
        self.assertTrue(any("人工核对" in s and "未覆盖视觉" in s for s in result["warnings"]))
        self.assertTrue(self.pdf.exists())
        count = self.llm.chat.call_count
        reused = self.build()
        self.assertEqual(reused["blockers"], result["blockers"])
        self.assertEqual(count, self.llm.chat.call_count)

    def test_unresolved_formula_becomes_page_specific_blocker(self):
        self.llm.chat.side_effect = None
        self.llm.chat.return_value = json.dumps({"markdown": "式(3)不可恢复，原文未提供完整形式",
                                                 "unresolved": ["式(3)上下标丢失"]})
        result = self.build()
        self.assertIn("第 1 页/段 1：式(3)上下标丢失", result["blockers"])
        self.assertEqual(self.manifest(result)["blockers"], result["blockers"])

    def test_pdfinfo_and_pdfimages_failures_create_blockers(self):
        for tool in ("pdfinfo", "pdfimages"):
            for failure in (OSError("missing"), subprocess.TimeoutExpired(tool, 60), "bad-output", "exit"):
                with self.subTest(tool=tool, failure=failure), TemporaryDirectory() as directory:
                    def run(command, **kwargs):
                        if command[0] == tool:
                            if isinstance(failure, Exception):
                                raise failure
                            return subprocess.CompletedProcess(command, 9 if failure == "exit" else 0, failure, "")
                        return self.poppler(command, **kwargs)
                    self.process.side_effect = run
                    result = dossier.build_dossier(self.pdf, Path(directory), self.llm)
                    self.assertTrue(any(tool in item for item in result["blockers"]))
                    self.assertTrue(self.pdf.exists())

    def test_text_extraction_errors_and_empty_output_fail_closed(self):
        for failure in (OSError("missing"), subprocess.TimeoutExpired("pdftotext", 60), "", "exit"):
            with self.subTest(failure=failure):
                def run(command, **kwargs):
                    if command[0] == "pdftotext":
                        if isinstance(failure, Exception):
                            raise failure
                        return subprocess.CompletedProcess(command, 7 if failure == "exit" else 0, failure, "")
                    return self.poppler(command, **kwargs)
                self.process.side_effect = run
                with self.assertRaises((OSError, ValueError, RuntimeError, subprocess.SubprocessError)):
                    self.build()
                self.assert_unpublished()
                self.llm.chat.assert_not_called()

    def test_sparse_blank_garbled_pages_and_page_count_mismatch_block(self):
        self.text = "tiny\f\f" + READABLE + "\ufffd (cid:42) \ue001\x00\f"
        self.info = "Pages: 4\n"
        result = self.build()
        for expected in ("第 1 页文本过少", "第 2 页文本过少", "第 3 页存在乱码", "页数不一致"):
            self.assertTrue(any(expected in s for s in result["blockers"]), expected)
        fragments = [call.args[0][-1]["content"].split(TEXT_LABEL, 1)[1] for call in self.llm.chat.call_args_list]
        self.assertEqual("".join(fragments), self.text)

    def test_same_pdf_and_renamed_copy_reuse_verified_pair_without_process_or_model(self):
        first = self.build()
        self.process.reset_mock()
        self.llm.chat.reset_mock()
        renamed = self.root / "renamed.pdf"
        renamed.write_bytes(self.pdf.read_bytes())
        for source in (self.pdf, renamed):
            result = dossier.build_dossier(source, self.reports, self.llm)
            self.assertTrue(result["reused"])
            self.assertEqual(result["path"], first["path"])
        self.process.assert_not_called()
        self.llm.chat.assert_not_called()
        self.assertTrue(renamed.exists())

    def test_modified_dossier_never_overwritten(self):
        result = self.build()
        report = Path(result["path"])
        report.write_text("user edited this knowledge note", encoding="utf-8")
        before = report.read_bytes(), Path(result["manifest"]).read_bytes()
        self.llm.chat.reset_mock()
        with self.assertRaisesRegex(ValueError, "冲突"):
            self.build()
        self.assertEqual(before, (report.read_bytes(), Path(result["manifest"]).read_bytes()))
        self.llm.chat.assert_not_called()

    def test_tampered_manifest_input_output_or_blockers_cannot_authorize_reuse(self):
        result = self.build()
        original = self.manifest(result)
        changes = [lambda m: m["segments"][0].update(input_sha256="0" * 64),
                   lambda m: m["segments"][0].update(output_sha256="0" * 64),
                   lambda m: m.update(report_sha256="0" * 64),
                   lambda m: m.update(blockers=["tampered"]),
                   lambda m: m.update(pages=2), lambda m: m.update(version=2)]
        self.llm.chat.reset_mock()
        for change in changes:
            with self.subTest(change=change):
                modified = json.loads(json.dumps(original))
                change(modified)
                Path(result["manifest"]).write_text(json.dumps(modified), encoding="utf-8")
                with self.assertRaises(ValueError):
                    self.build()
        self.llm.chat.assert_not_called()

    def test_segment_output_is_verified_even_if_whole_report_hash_is_updated(self):
        result = self.build()
        report, sidecar = Path(result["path"]), Path(result["manifest"])
        report.write_bytes(report.read_bytes().replace(b"Detailed synthetic notes", b"edited synthetic notes"))
        manifest = self.manifest(result)
        manifest["report_sha256"] = sha256_file(report)
        sidecar.write_text(json.dumps(manifest), encoding="utf-8")
        self.llm.chat.reset_mock()
        with self.assertRaisesRegex(ValueError, "冲突"):
            self.build()
        self.llm.chat.assert_not_called()

    def test_missing_manifest_is_conflict_not_a_short_summary_cache(self):
        result = self.build()
        Path(result["manifest"]).unlink()  # Synthetic files in TemporaryDirectory only.
        self.llm.chat.reset_mock()
        with self.assertRaisesRegex(ValueError, "不成对"):
            self.build()
        self.llm.chat.assert_not_called()
        self.assertTrue(Path(result["path"]).exists())

    def test_source_change_during_extraction_before_first_model_call(self):
        def run(command, **kwargs):
            result = self.poppler(command, **kwargs)
            if command[0] == "pdfimages":
                self.pdf.write_bytes(b"changed-during-extraction")
            return result
        self.process.side_effect = run
        with self.assertRaises(SourceChangedError):
            self.build()
        self.llm.chat.assert_not_called()
        self.assert_unpublished()

    def test_source_change_during_model_and_reuse_aborts(self):
        def change(messages, **kwargs):
            self.pdf.write_bytes(b"changed-during-model")
            return self.note(messages, **kwargs)
        self.llm.chat.side_effect = change
        with self.assertRaises(SourceChangedError):
            self.build()
        self.assert_unpublished()
        self.llm.chat.side_effect = self.note
        result = self.build()
        with patch.object(dossier, "sha256_file", side_effect=[result["pdf_sha256"], "0" * 64]):
            with self.assertRaises(SourceChangedError):
                self.build()

    def test_source_change_during_staging_does_not_publish_pair(self):
        stage = dossier._stage
        def changed(path, text):
            temporary = stage(path, text)
            if path.suffix == ".json":
                self.pdf.write_bytes(b"changed-during-staging")
            return temporary
        with patch.object(dossier, "_stage", side_effect=changed):
            with self.assertRaises(SourceChangedError):
                self.build()
        self.assert_unpublished()

    def test_manifest_publication_failure_rolls_back_only_new_output(self):
        link = dossier.os.link
        def fail(src, dst):
            if Path(dst).suffix == ".json":
                raise OSError("simulated manifest disk failure")
            return link(src, dst)
        with patch.object(dossier.os, "link", side_effect=fail):
            with self.assertRaises(OSError):
                self.build()
        self.assert_unpublished()

    def test_source_change_at_manifest_commit_rolls_back_both_new_files(self):
        link = dossier.os.link
        def changed(src, dst):
            link(src, dst)
            if Path(dst).suffix == ".json":
                self.pdf.write_bytes(b"changed-at-manifest-commit")
        with patch.object(dossier.os, "link", side_effect=changed):
            with self.assertRaises(SourceChangedError):
                self.build()
        self.assert_unpublished()

    def test_racing_writer_is_not_overwritten_or_deleted(self):
        link = dossier.os.link
        def race(src, dst):
            Path(dst).write_text("concurrently saved user note", encoding="utf-8")
            return link(src, dst)
        with patch.object(dossier.os, "link", side_effect=race):
            with self.assertRaises(FileExistsError):
                self.build()
        files = list(self.reports.iterdir())
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].read_text(encoding="utf-8"), "concurrently saved user note")
        self.assertFalse(list(self.reports.glob("*.dossier.json")))


if __name__ == "__main__":
    unittest.main()
