import multiprocessing
import sqlite3
import unittest
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from sprite.mind.catalog import CHUNKER_VERSION, Catalog, metadata, source_ids, split_sections
from sprite.mind.knowledge import Knowledge, archive_reports


def _process_catalog(root, db_path):
    catalog = Catalog(Path(root), Path(db_path))
    rows = catalog.documents(limit=100)
    for row in rows:
        catalog.set_pinned(row["id"], True)
    return catalog.stats(), sorted(row["id"] for row in rows)


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "reports"
        self.root.mkdir()
        self.db_path = Path(self.tmp.name) / "index.sqlite3"
        self.catalog = Catalog(self.root, self.db_path)

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def test_schema_wal_default_and_explicit_paths(self):
        self.write("note.md", "# Test\nCUDA")
        self.catalog.refresh()
        expected = {"doc_id", "source_id", "kind", "relative_path", "title", "content_hash", "mtime_ns", "size_bytes", "archived", "pinned", "last_accessed"}
        with closing(sqlite3.connect(self.db_path)) as conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(documents)")}
            self.assertTrue(expected <= columns)
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            self.assertIn("fts5", conn.execute("SELECT sql FROM sqlite_master WHERE name='chunks_fts'").fetchone()[0])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM chunks_fts WHERE chunks_fts MATCH ?", ('"cuda"',)).fetchone()[0], 1)
        self.assertEqual(Knowledge(self.root).catalog.db_path, self.root.parent / "knowledge.sqlite3")
        self.assertEqual(Knowledge(self.root, db_path=self.db_path).stats()["documents"], 1)

    def test_public_metadata_and_stats(self):
        self.write("note.md", "# 普通笔记\nCUDA")
        paper = self.write("archive/2026-10-30_paper_2610.40305v2.md", "> 论文：2610.40305v2\n## 基本信息\n- **标题**：Rimuru: Elastic Memory\n## 摘要\nvLLM CUDA")
        rows = self.catalog.documents()
        self.assertEqual(len(rows), 2)
        expected = {"id", "title", "kind", "path", "source_id", "archived", "pinned", "size_bytes", "updated_at"}
        self.assertTrue(all(expected <= set(row) for row in rows))
        doc = next(row for row in rows if row["kind"] == "paper")
        self.assertEqual(doc["title"], "Rimuru: Elastic Memory")
        self.assertEqual(doc["source_id"], "arxiv:2610.40305v2")
        self.assertEqual(doc["size_bytes"], len(paper.read_bytes()))
        self.assertEqual(doc["updated_at"], paper.stat().st_mtime_ns / 1_000_000_000)
        self.assertTrue(doc["archived"])
        self.assertFalse(doc["pinned"])
        stats = self.catalog.stats()
        self.assertEqual(stats["documents"], 2)
        self.assertEqual(stats["archived_documents"], 1)
        self.assertEqual(stats["paper_documents"], 1)
        self.assertGreaterEqual(stats["chunks"], 2)
        self.assertTrue(self.catalog.set_pinned(doc["id"], True))
        self.assertEqual(self.catalog.documents()[0]["id"], doc["id"])
        self.assertIsNotNone(self.catalog.document(doc["id"])["last_accessed"])
        self.assertIsNone(self.catalog.document("missing"))
        self.assertFalse(self.catalog.set_pinned("missing", True))
        self.assertEqual(self.catalog.documents(limit=0), [])
        self.assertEqual(len(self.catalog.documents(limit=1)), 1)
        self.assertEqual(self.catalog.documents("Rimuru", 1)[0]["id"], doc["id"])

    def test_move_identity_and_pin_persist_after_restart(self):
        original = self.write("note.md", "# Unique note\nMovingtoken")
        doc = self.catalog.documents()[0]
        self.catalog.set_pinned(doc["id"], True)
        target = self.root / "archive" / "nested" / "renamed.md"
        target.parent.mkdir(parents=True)
        original.rename(target)
        reopened = Catalog(self.root, self.db_path)
        moved = reopened.document(doc["id"])
        self.assertEqual(moved["path"], "archive/nested/renamed.md")
        self.assertTrue(moved["pinned"])
        self.assertEqual(moved["source_id"], doc["source_id"])
        self.assertEqual(reopened.stats()["documents"], 1)

    def test_copy_delete_migration_and_same_basename_are_unambiguous(self):
        first = self.write("one/note.md", "# First\nfirstneedle")
        self.write("two/note.md", "# Second\nsecondneedle")
        a = self.catalog.documents("firstneedle")[0]
        b = self.catalog.documents("secondneedle")[0]
        self.catalog.set_pinned(a["id"], True)
        self.write("archive/one/note.md", first.read_text())
        first.unlink()
        self.assertEqual(self.catalog.document(a["id"])["path"], "archive/one/note.md")
        self.assertTrue(self.catalog.document(a["id"])["pinned"])
        self.assertEqual(self.catalog.document(b["id"])["path"], "two/note.md")
        self.assertFalse(self.catalog.document(b["id"])["pinned"])

    def test_same_source_cross_day_copies_keep_distinct_files_and_ids(self):
        first = self.write("2026-10-29_paper_2610.40305v2.md", "# Rimuru\noriginalneedle")
        a = self.catalog.documents()[0]
        self.catalog.set_pinned(a["id"], True)
        second = self.write("2026-10-30_paper_2610.40305v2.md", "# Rimuru\nnewanalysisneedle")
        third = self.write("2026-10-31_paper_2610.40305v2.md", first.read_text())
        rows = self.catalog.documents()
        self.assertEqual(len(rows), 3)
        self.assertEqual(len({row["id"] for row in rows}), 3)
        self.assertEqual({row["source_id"] for row in rows}, {"arxiv:2610.40305v2"})
        archive_reports(self.root, [first.name, second.name, third.name])
        reopened = Catalog(self.root, self.db_path)
        self.assertEqual({row["id"] for row in reopened.documents()}, {row["id"] for row in rows})
        self.assertTrue(reopened.document(a["id"])["pinned"])
        self.assertEqual(len(list((self.root / "archive").glob("*.md"))), 3)
        self.assertIn("newanalysisneedle", (self.root / "archive" / second.name).read_text())

    def test_versions_and_legacy_arxiv_identifiers(self):
        self.write("archive/paper_2610.40305v1.md", "# One\nVersionone")
        self.write("paper_2610.40305v2.md", "# Two\nVersiontwo")
        self.write("archive/paper_hep-th_9901001v3.md", "> 论文：Legacy physics\nLegacytoken")
        self.assertEqual({row["source_id"] for row in self.catalog.documents()}, {"arxiv:2610.40305v1", "arxiv:2610.40305v2", "arxiv:hep-th/9901001v3"})
        for stem in ["2610.40305v1", "2610.40305v2.pdf", "hep-th_9901001v3", "https://arxiv.org/abs/hep-th/9901001v3"]:
            self.assertTrue(self.catalog.has_paper(stem), stem)
        self.assertFalse(self.catalog.has_paper("2610.40305v3"))
        self.assertFalse(self.catalog.has_paper("2610.40305"))
        self.assertEqual(self.catalog.ranked_chunks("2610.40305v2")[0]["source_id"], "arxiv:2610.40305v2")
        self.assertEqual(source_ids("arXiv:2610.40305v1, 2610.40305v2"), ["arxiv:2610.40305v1", "arxiv:2610.40305v2"])

    def test_replacing_version_with_identical_content_does_not_inherit_pin(self):
        first = self.write("paper_2610.40305v1.md", "# Same content\nCUDA")
        before = self.catalog.documents()[0]
        self.catalog.set_pinned(before["id"], True)
        first.unlink()
        self.write("paper_2610.40305v2.md", "# Same content\nCUDA")
        after = self.catalog.documents()[0]
        self.assertEqual(after["source_id"], "arxiv:2610.40305v2")
        self.assertNotEqual(before["id"], after["id"])
        self.assertFalse(after["pinned"])
        self.assertIsNone(self.catalog.document(before["id"]))

    def test_archive_into_historically_used_path_keeps_incoming_identity(self):
        old = self.write("archive/note.md", "# Old\noldarchivedword")
        old_id = self.catalog.documents()[0]["id"]
        old.unlink()
        self.catalog.refresh()
        self.write("note.md", "# Incoming\nincomingword")
        incoming = self.catalog.documents()[0]
        self.catalog.set_pinned(incoming["id"], True)
        archive_reports(self.root, ["note.md"])
        moved = self.catalog.document(incoming["id"])
        self.assertEqual(moved["path"], "archive/note.md")
        self.assertTrue(moved["pinned"])
        self.assertIsNone(self.catalog.document(old_id))
        self.assertEqual(self.catalog.stats()["documents"], 1)

    def test_renaming_source_filename_does_not_lose_source_id(self):
        path = self.write("paper_2610.40305v2.md", "# Memory Research\nCUDA")
        before = self.catalog.documents()[0]
        path.rename(self.root / "renamed.md")
        after = self.catalog.document(before["id"])
        self.assertEqual(after["source_id"], before["source_id"])
        self.assertEqual(after["kind"], "paper")
        self.assertTrue(self.catalog.has_paper("2610.40305v2"))

    def test_empty_document_has_searchable_metadata(self):
        self.write("paper_2610.12345v1.md", "")
        rows = self.catalog.documents("2610.12345v1")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source_id"], "arxiv:2610.12345v1")

    def test_named_paper_dedup_and_titles(self):
        self.write("archive/2026-10-30_paper_MemoryServing.md", "> 论文：Memory Serving\nAbstract:\nCUDA memory")
        self.assertTrue(self.catalog.has_paper("MemoryServing"))
        self.assertTrue(self.catalog.has_paper("MemoryServing.pdf"))
        self.assertFalse(self.catalog.has_paper("Other"))
        cases = [
            ("paper_2610.12345.md", '> 论文：2610.12345\n- **Title**: Better Serving', "Better Serving"),
            ("paper_2610.12345.md", '# 论文解析：Unified Memory', "Unified Memory"),
            ("note.md", '---\ntitle: "Front Matter Title"\n---\n## 摘要\nText', "Front Matter Title"),
            ("note.md", '> 快筛摘要：这是一份摘要内容。', "这是一份摘要内容。"),
            ("note.md", '> https://arxiv.org/abs/2610.12345v2\n# Useful Paper', "Useful Paper"),
        ]
        for name, text, title in cases:
            self.assertEqual(metadata(name, text)["title"], title)
        self.assertEqual(metadata("note.md", cases[-1][1])["source_id"], "arxiv:2610.12345v2")

    def test_content_update_keeps_id_pin_but_replaces_index(self):
        path = self.write("paper_2610.40305.md", "# Old Title\noldword")
        old = self.catalog.documents()[0]
        self.catalog.set_pinned(old["id"], True)
        path.write_text("# New Title\nnewword", encoding="utf-8")
        new = self.catalog.document(old["id"])
        self.assertEqual(new["title"], "New Title")
        self.assertTrue(new["pinned"])
        self.assertNotEqual(old["content_hash"], new["content_hash"])
        self.assertFalse(self.catalog.ranked_chunks("oldword"))
        self.assertEqual(self.catalog.ranked_chunks("newword")[0]["doc_id"], old["id"])

    def test_chunker_upgrade_resplits_unchanged_files_once_and_keeps_identity(self):
        path = self.write("note.md", "# Note\n\n<!-- stalechunkneedle -->\n\nCUDA " + "body content " * 20)
        content = path.read_bytes()
        doc = self.catalog.documents()[0]
        self.catalog.set_pinned(doc["id"], True)
        with closing(sqlite3.connect(self.db_path)) as conn:
            # 模拟旧分块规则留下的索引：注释被当成正文，且记录的是旧版本号
            with conn:
                conn.execute("UPDATE catalog_meta SET value='1' WHERE key='chunker_version'")
                conn.execute("UPDATE chunks SET text = text || ' stalechunkneedle', tokens = tokens || ' stalechunkneedle'")
        reopened = Catalog(self.root, self.db_path)
        with patch("sprite.mind.catalog.split_sections", wraps=split_sections) as split:
            self.assertFalse(reopened.ranked_chunks("stalechunkneedle"))   # 文件没变，索引也按新规则重建
            self.assertTrue(reopened.ranked_chunks("body content"))
            self.assertEqual(split.call_count, 1)
            split.reset_mock()
            reopened.refresh()
            reopened.ranked_chunks("body content")
            self.assertEqual(split.call_count, 0)                          # 只重建这一次
        after = reopened.document(doc["id"])
        self.assertEqual((after["path"], after["pinned"]), ("note.md", True))
        with closing(sqlite3.connect(self.db_path)) as conn:
            stored = conn.execute("SELECT value FROM catalog_meta WHERE key='chunker_version'").fetchone()[0]
        self.assertEqual(stored, CHUNKER_VERSION)
        self.assertEqual(path.read_bytes(), content)                       # 只重建索引，不改报告文件

    def test_touch_only_does_not_reindex(self):
        path = self.write("note.md", "# Note\nCUDA")
        self.catalog.refresh()
        with patch("sprite.mind.catalog.split_sections", side_effect=AssertionError("same content reindexed")):
            path.touch()
            self.catalog.refresh()
        self.assertTrue(self.catalog.ranked_chunks("CUDA"))

    def test_fts_rebuild_preserves_ledger_and_original_files(self):
        path = self.write("paper_2610.40305.md", "# Rimuru\nCUDA reconstruction")
        content = path.read_bytes()
        doc = self.catalog.documents()[0]
        self.catalog.set_pinned(doc["id"], True)
        self.catalog.rebuild_index()
        self.assertEqual(self.catalog.ranked_chunks("reconstruction")[0]["doc_id"], doc["id"])
        self.assertTrue(self.catalog.document(doc["id"])["pinned"])
        self.assertEqual(path.read_bytes(), content)
        separate = Catalog(self.root, Path(self.tmp.name) / "fresh.sqlite3")
        self.assertTrue(separate.ranked_chunks("reconstruction"))
        self.assertEqual(path.read_bytes(), content)

    def test_deleted_document_is_tombstoned_and_reappearance_restores_pin(self):
        path = self.write("note.md", "# Note\nreappearword")
        doc = self.catalog.documents()[0]
        self.catalog.set_pinned(doc["id"], True)
        original = path.read_bytes()
        path.unlink()
        self.assertEqual(self.catalog.stats()["documents"], 0)
        self.assertEqual(self.catalog.stats()["chunks"], 0)
        self.assertFalse(self.catalog.ranked_chunks("reappearword"))
        with closing(sqlite3.connect(self.db_path)) as conn:
            self.assertEqual(conn.execute("SELECT present, pinned FROM documents WHERE doc_id=?", (doc["id"],)).fetchone(), (0, 1))
        path.write_bytes(original)
        self.assertTrue(self.catalog.document(doc["id"])["pinned"])
        self.assertTrue(self.catalog.ranked_chunks("reappearword"))

    def test_reading_documents_never_modifies_markdown(self):
        path = self.write("note.md", "\ufeff# Unicode\r\nCUDA 中文内容。\r\n")
        before = path.read_bytes()
        before_stat = path.stat()
        self.catalog.documents()
        self.catalog.ranked_chunks("CUDA")
        self.catalog.stats()
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(path.stat().st_mtime_ns, before_stat.st_mtime_ns)

    def test_one_database_cannot_silently_replace_another_report_directory(self):
        other = Path(self.tmp.name) / "other"
        other.mkdir()
        with self.assertRaises(ValueError):
            Catalog(other, self.db_path)

    def test_thread_safety_shared_instance_and_independent_connections(self):
        for i in range(12):
            self.write(f"note_{i}.md", f"# Title {i}\nCUDA concurrent{i}")

        def work(i):
            catalog = self.catalog if i % 2 else Catalog(self.root, self.db_path)
            docs = catalog.documents()
            for doc in docs:
                catalog.set_pinned(doc["id"], True)
            self.assertTrue(catalog.ranked_chunks("CUDA"))
            return catalog.stats()["documents"], {doc["id"] for doc in docs}

        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(work, range(16)))
        self.assertTrue(all(count == 12 and ids == results[0][1] for count, ids in results))
        self.assertEqual(self.catalog.stats()["pinned_documents"], 12)
        with closing(sqlite3.connect(self.db_path)) as conn:
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_multiprocess_initialization_and_refresh(self):
        for i in range(15):
            self.write(f"paper_2610.{10000 + i}.md", f"# Paper {i}\nCUDA process{i}")
        fresh_db = Path(self.tmp.name) / "multiprocess.sqlite3"
        with ProcessPoolExecutor(max_workers=4, mp_context=multiprocessing.get_context("spawn")) as executor:
            futures = [executor.submit(_process_catalog, str(self.root), str(fresh_db)) for _ in range(4)]
            results = [future.result(timeout=45) for future in futures]
        self.assertTrue(all(stats["documents"] == 15 for stats, _ in results))
        self.assertTrue(all(ids == results[0][1] for _, ids in results))
        reopened = Catalog(self.root, fresh_db)
        self.assertEqual(reopened.stats()["pinned_documents"], 15)
        self.assertEqual(reopened.stats()["paper_documents"], 15)
        with closing(sqlite3.connect(fresh_db)) as conn:
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            conn.execute("INSERT INTO chunks_fts(chunks_fts, rank) VALUES ('integrity-check', 1)")


if __name__ == "__main__":
    unittest.main()
