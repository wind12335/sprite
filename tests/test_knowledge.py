import json
import os
import sqlite3
import unittest
from pathlib import Path
from contextlib import closing
from tempfile import TemporaryDirectory
from unittest.mock import patch

from sprite.mind.knowledge import CommentHistory, Knowledge, _tokens, archive_reports


class KnowledgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "reports"
        self.root.mkdir()
        self.kb = Knowledge(self.root)
        self.network = patch("socket.socket.connect", side_effect=AssertionError("offline test"))
        self.network.start()
        self.addCleanup(self.network.stop)

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def test_english_numbers_versions_and_unicode(self):
        self.write("english.md", "# Serving\nvLLM uses CUDA 12.1 and KV Cache. ID 4096. Naïve café Ελληνικά.")
        for query in ["vLLM", "VLLM", "CUDA", "12.1", "KV Cache", "ID", "4096", "NAÏVE", "café", "ΕΛΛΗΝΙΚΆ"]:
            with self.subTest(query=query):
                self.assertEqual(self.kb.search(query)[0]["file"], "english.md")
        terms = _tokens("vLLM CUDA 12.1 KV Cache ID 4096")
        for term in ["vllm", "cuda", "12.1", "kv", "cache", "id", "4096"]:
            self.assertIn(term, terms)

    def test_mixed_chinese_english_without_spaces(self):
        self.write("mixed.md", "# 大模型推理\nvLLM优化CUDA性能，KV Cache缓存可降低显存使用。")
        for query in ["推理", "大模型", "vllm优化", "CUDA性能", "显存", "KV Cache缓存"]:
            with self.subTest(query=query):
                self.assertTrue(self.kb.search(query))

    def test_bvid_and_arxiv_exact_sources_win_over_body_mentions(self):
        bvid = "BV1VUHA6XEbZ"
        self.write(f"2026-10-24_{bvid}.md", "> 《Video title》\n\n## 摘要\nServing engine.")
        self.write("2026-10-30_paper_2610.40305v2.md", "> 论文：2610.40305v2\n\n- **标题**：Rimuru Memory\n\nAbstract\nExpert offloading.")
        self.write("mentions.md", "# References\n" + (f"{bvid} 2610.40305v2 " * 50))
        video = self.kb.search(bvid.lower(), k=1)[0]
        paper = self.kb.search("arXiv:2610.40305v2", k=1)[0]
        self.assertEqual(video["source_id"], "bilibili:" + bvid.lower())
        self.assertEqual(video["title"], "Video title")
        self.assertEqual(paper["source_id"], "arxiv:2610.40305v2")
        self.assertEqual(paper["title"], "Rimuru Memory")
        self.assertEqual(self.kb.stats()["paper_documents"], 1)

    def test_sections_keep_tail_and_full_context(self):
        body = "\n\n".join(f"Paragraph {i}: " + "推理计算需要优化，" * 70 + "." for i in range(9))
        text = "# Long paper\n\n## Method\n" + body + "\n\nUnicornTailMarker 最终尾部结论。"
        self.write("long.md", text)
        hit = self.kb.search("UnicornTailMarker", k=1)[0]
        self.assertIn("最终尾部结论", hit["text"])
        chunks = self.kb._split_sections(text)
        self.assertGreater(len(chunks), 5)
        self.assertTrue(all(len(chunk) <= 1200 for _, chunk in chunks))
        for i in range(9):
            self.assertTrue(any(f"Paragraph {i}:" in chunk for _, chunk in chunks))
        self.assertTrue(any(len(chunk) > 800 for _, chunk in chunks))
        # A match after character 600 is not truncated out of the returned text.
        self.write("context.md", "## Context\n" + "a sentence. " * 70 + "ContextNeedle end.")
        context = self.kb.search("ContextNeedle", k=1)[0]["text"]
        self.assertGreater(len(context), 600)
        self.assertIn("ContextNeedle", context)

    def test_heading_forms_and_code_fences(self):
        text = "Paper title\n===========\n\nAbstract:\nEnglish summary.\n\n### 深层标题\n细节。\n\n**结论**\n完整结论。\n```python\n# not a heading\nprint(1)\n```\nFinalTail."
        chunks = self.kb._split_sections(text)
        titles = [title for title, _ in chunks]
        self.assertIn("Paper title", titles)
        self.assertIn("Abstract", titles)
        self.assertIn("深层标题", titles)
        self.assertIn("结论", titles)
        self.assertNotIn("not a heading", titles)
        self.assertIn("FinalTail", chunks[-1][1])

    def test_archive_recall_and_relative_exclusion(self):
        self.write("root.md", "# Root\nCUDA kernel.")
        self.write("archive/root.md", "# Archive\nCUDA kernel and archivedneedle.")
        self.write("archive/deep/paper_2610.12345.md", "> 论文：Archived paper\nCUDA research.")
        hits = self.kb.search("CUDA", k=3)
        self.assertEqual(len({hit["document_id"] for hit in hits}), 3)
        self.assertTrue(self.kb.search("archivedneedle")[0]["archived"])
        filtered = self.kb.search("CUDA", k=10, exclude_file="archive\\root.md")
        self.assertNotIn("archive/root.md", [hit["file"] for hit in filtered])
        self.assertIn("root.md", [hit["file"] for hit in filtered])
        self.assertTrue(self.kb.has_paper("2610.12345"))

    def test_multi_document_results_before_extra_chunks(self):
        self.write("many.md", "\n".join(f"## Topic {i}\nvLLM CUDA benchmark " + "fast " * 40 for i in range(10)))
        self.write("other.md", "# Other\nvLLM CUDA benchmark.")
        self.write("third.md", "# Third\nCUDA benchmark.")
        first = self.kb.search("vLLM CUDA benchmark", k=3)
        self.assertEqual(len({hit["file"] for hit in first}), 3)
        self.assertEqual(len(self.kb.search("CUDA", k=5)), 5)
        self.assertEqual(self.kb.search("CUDA", k=0), [])
        self.assertEqual(self.kb.search("CUDA", k=-1), [])
        self.assertEqual(self.kb.search(""), [])

    def test_no_reparse_unchanged_and_incremental_update(self):
        file = self.write("editable.md", "# Note\noldneedle.")
        self.write("untouched.md", "# Stable\nstabletoken.")
        self.kb.size()
        with closing(sqlite3.connect(self.kb.catalog.db_path)) as conn:
            stable_before = conn.execute("SELECT c.id, c.tokens FROM chunks c JOIN documents d ON d.doc_id=c.doc_id WHERE d.relative_path='untouched.md'").fetchall()
        with patch("sprite.mind.catalog.split_sections", side_effect=AssertionError("unchanged file reparsed")):
            self.kb.maybe_refresh()
            self.assertTrue(self.kb.search("oldneedle"))
            self.assertTrue(Knowledge(self.root).search("stabletoken"))
        old_doc = self.kb.documents("oldneedle")[0]["id"]
        old_stat = file.stat()
        file.write_text("# Note\nnewneedle.", encoding="utf-8")
        os.utime(file, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
        self.kb.maybe_refresh()
        self.assertFalse(self.kb.search("oldneedle"))
        self.assertEqual(self.kb.search("newneedle")[0]["document_id"], old_doc)
        with closing(sqlite3.connect(self.kb.catalog.db_path)) as conn:
            stable_after = conn.execute("SELECT c.id, c.tokens FROM chunks c JOIN documents d ON d.doc_id=c.doc_id WHERE d.relative_path='untouched.md'").fetchall()
        self.assertEqual(stable_before, stable_after)

    def test_delete_stops_matching_but_does_not_remove_other_files(self):
        gone = self.write("gone.md", "# Gone\nvanishingtoken")
        keep = self.write("keep.md", "# Keep\nretainedtoken")
        document_id = self.kb.documents("vanishingtoken")[0]["id"]
        gone.unlink()
        self.kb.maybe_refresh()
        self.assertFalse(self.kb.search("vanishingtoken"))
        self.assertIsNone(self.kb.document(document_id))
        self.assertFalse(self.kb.set_pinned(document_id, True))
        self.assertTrue(keep.exists())
        self.assertEqual(self.kb.stats()["documents"], 1)

    def test_special_fts_input_is_safe(self):
        self.write("safe.md", "# Safe\nvLLM CUDA 12.1 KV Cache OR NEAR test.")
        for query in ['"', "(){}[]:*+-!", 'vLLM\" OR * NOT (', "CUDA'); DROP TABLE documents;--", 'NEAR(vLLM CUDA, 2)', "title:CUDA", "12.1", "\x00", "' OR 1=1 --"]:
            with self.subTest(query=query):
                self.assertIsInstance(self.kb.search(query), list)
                self.assertIsInstance(self.kb.documents(query), list)
        self.assertEqual(self.kb.stats()["documents"], 1)
        self.assertTrue(self.kb.search("vLLM"))

    def test_matched_files_includes_archive_but_not_summaries(self):
        self.write("archive/paper_2610.12345.md", "# Research\nCUDA")
        self.write("root.md", "# Note\nCUDA")
        self.write("distill_today.md", "# Summary\nCUDA")
        self.write("archive/distill_old.md", "# Old summary\nCUDA")
        matches = self.kb.matched_files("CUDA")
        self.assertEqual({path for _, path in matches}, {"root.md", "archive/paper_2610.12345.md"})
        self.assertTrue(all(score > 0 for score, _ in matches))

    def test_archive_preserves_identity_pin_and_bytes(self):
        file = self.write("report.md", "# Pinned\nCUDA archive marker.\n")
        original = file.read_bytes()
        document_id = self.kb.documents()[0]["id"]
        self.assertTrue(self.kb.set_pinned(document_id, True))
        paths = archive_reports(self.root, ["report.md"])
        self.assertEqual(paths, ["archive/report.md"])
        self.assertEqual((self.root / paths[0]).read_bytes(), original)
        self.assertFalse(file.exists())
        self.assertEqual(archive_reports(self.root, paths), paths)
        doc = self.kb.document(document_id)
        self.assertEqual(doc["path"], paths[0])
        self.assertTrue(doc["pinned"])
        self.assertTrue(doc["archived"])
        self.assertEqual(Knowledge(self.root).search("CUDA")[0]["document_id"], document_id)

    def test_archive_conflict_never_overwrites_even_identical_content(self):
        source = self.write("note.md", "# New\nnewneedle")
        existing = self.write("archive/note.md", "# Old\noldneedle")
        doc = self.kb.documents("newneedle")[0]
        self.kb.set_pinned(doc["id"], True)
        moved = archive_reports(self.root, ["note.md"])
        self.assertNotEqual(moved[0], "archive/note.md")
        self.assertEqual(existing.read_text(), "# Old\noldneedle")
        self.assertEqual((self.root / moved[0]).read_text(), "# New\nnewneedle")
        self.assertFalse(source.exists())
        self.assertEqual(self.kb.document(doc["id"])["path"], moved[0])
        self.assertTrue(self.kb.document(doc["id"])["pinned"])
        self.write("note.md", "# New\nnewneedle")
        second = archive_reports(self.root, ["note.md"])
        self.assertNotEqual(second[0], moved[0])
        self.assertEqual(len(list((self.root / "archive").glob("*.md"))), 3)

    def test_archive_nested_missing_and_path_escape(self):
        self.write("nested/note.md", "nested content")
        self.assertEqual(archive_reports(self.root, ["nested/note.md", "missing.md"]), ["archive/nested/note.md"])
        safe = self.write("safe.md", "safe content")
        outside = Path(self.tmp.name) / "outside.md"
        outside.write_text("private", encoding="utf-8")
        for name in ["../outside.md", str(outside), "archive/../../outside.md", "C:\\outside.md", "\\\\server\\share.md", ".", ""]:
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    archive_reports(self.root, ["safe.md", name])
                self.assertTrue(safe.exists())
        (self.root / "link.md").symlink_to(outside)
        with self.assertRaises(ValueError):
            archive_reports(self.root, ["link.md"])
        self.assertEqual(outside.read_text(), "private")
        self.assertFalse(self.kb.search("private"))

    def test_archive_rejects_symlink_destination(self):
        outside = Path(self.tmp.name) / "outside"
        outside.mkdir()
        (self.root / "archive").symlink_to(outside, target_is_directory=True)
        source = self.write("note.md", "content")
        with self.assertRaises(ValueError):
            archive_reports(self.root, ["note.md"])
        self.assertTrue(source.exists())
        self.assertEqual(list(outside.iterdir()), [])

    def test_comment_history_api_and_legacy_tokens(self):
        path = Path(self.tmp.name) / "history.json"
        path.write_text(json.dumps([{"video": "Legacy", "text": "vLLM CUDA缓存", "tokens": ["缓存"]}]), encoding="utf-8")
        history = CommentHistory(path)
        self.assertTrue(history.similar("vLLM"))
        history.add("Video", "BV1VUHA6XEbZ", "KV Cache 显存优化", aid=1, rpid=2)
        loaded = CommentHistory(path)
        self.assertTrue(loaded.similar("kv cache"))
        saved = json.loads(path.read_text())
        self.assertEqual(saved[-1]["aid"], 1)
        self.assertEqual(saved[-1]["rpid"], 2)


if __name__ == "__main__":
    unittest.main()
