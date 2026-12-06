"""本地 Markdown 台账与可重建的 SQLite FTS5 索引。"""

import hashlib
import re
import sqlite3
import threading
import time
import unicodedata
import uuid
from contextlib import contextmanager
from pathlib import Path, PurePosixPath


_CJK = re.compile(r"([\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0003134f]+)")
_WORD = re.compile(r"[^\W_]+(?:[./_+-][^\W_]+)*", re.UNICODE)
_BV = re.compile(r"(?<![a-z0-9])(BV[a-z0-9]{10})(?![a-z0-9])", re.I)
_ARXIV = re.compile(r"(?<![a-z0-9])(\d{4}\.\d{4,5}(?:v\d+)?)(?![a-z0-9])", re.I)
_OLD_ARXIV = re.compile(r"(?<![a-z0-9])([a-z]+(?:[.-][a-z]+)*[/_]\d{7}(?:v\d+)?)(?![a-z0-9])", re.I)
# 不是正文的结构行：单行 HTML 注释（详细稿的哈希清单）与空锚点
_NON_CONTENT = re.compile(r'<!--.*-->|<a (?:id|name)="[^"]*"></a>')
MIN_SECTION_CHARS = 60     # 少于这么多正文字符的节不单独成块
CHUNKER_VERSION = "2"      # 分块规则版本：改动 split_sections 后递增，已有台账下次刷新时整库重新分块


def tokens(text: str) -> list[str]:
    """英文/数字保留词与复合词；中文用重叠双字词，不依赖分词模型。"""
    result = []
    for part in _CJK.split(unicodedata.normalize("NFKC", text).casefold()):
        if not part:
            continue
        if _CJK.fullmatch(part):
            result.extend(part[i:i + 2] for i in range(max(1, len(part) - 1)))
        else:
            for match in _WORD.finditer(part):
                word = match.group()
                result.append(word)
                pieces = re.split(r"[./_+-]", word)
                if len(pieces) > 1:
                    result.extend(pieces)
    return result


def source_ids(text: str) -> list[str]:
    found = [(m.start(), "bilibili:" + m.group(1).casefold()) for m in _BV.finditer(text)]
    found += [(m.start(), "arxiv:" + m.group(1).casefold()) for m in _ARXIV.finditer(text)]
    found += [(m.start(), "arxiv:" + m.group(1).replace("_", "/").casefold())
              for m in _OLD_ARXIV.finditer(text)]
    return list(dict.fromkeys(value for _, value in sorted(found)))


def _clean_title(value: str) -> str:
    return re.sub(r"[*`#]", "", value).strip(" \t\"'《》")


def metadata(relative_path: str, raw: str) -> dict:
    name = PurePosixPath(relative_path).name
    lines = raw.lstrip("\ufeff").splitlines()
    ids = source_ids(name)
    if not ids:
        # Only source headers, not incidental references in the body, define identity.
        headers = "\n".join(line for line in lines[:30] if re.match(
            r"^\s*(?:>\s*|[-*]\s*)?(?:文件|来源|原文|arxiv|source|url|https?://)", line, re.I))
        ids = source_ids(headers)
    source_id = ids[0] if ids else ""
    if name.startswith("distill_"):
        kind, source_id = "summary", ""
    elif "paper_" in name or source_id.startswith("arxiv:") or re.search(r"^>\s*论文[：:]", raw, re.M):
        kind = "paper"
    elif source_id.startswith("bilibili:") or re.search(r"^>\s*《", raw, re.M):
        kind = "video"
    else:
        kind = "report"

    title = ""
    for line in lines[:100]:
        clean = re.sub(r"[*`#]", "", line).strip().lstrip(">- ").strip()
        match = re.match(r"(?:论文标题|文章标题|标题|paper\s+title|title)\s*[：:]\s*(.+)", clean, re.I)
        if match:
            title = _clean_title(match.group(1))
            break
    if not title:
        match = re.search(r"^>\s*《(.+?)》", raw, re.M)
        if match:
            title = match.group(1)
    if not title:
        for line in lines[:60]:
            match = re.match(r"(?:>\s*论文[：:]\s*|#\s+)(.+)", line)
            if not match:
                continue
            candidate = re.sub(r"^(?:论文解析|论文解读|paper analysis)\s*[：:]\s*", "", match.group(1), flags=re.I)
            candidate = _clean_title(candidate)
            if not re.fullmatch(r"\d{4}\.\d{4,5}(?:v\d+)?(?:\.pdf)?", candidate, re.I) and candidate.casefold() not in {"摘要", "abstract", "论文解析", "论文基本信息"}:
                title = candidate
                break
    if not title:
        for line in lines[:30]:
            match = re.match(r"^>\s*(?:快筛摘要|摘要|abstract)\s*[：:]\s*(.+)", line, re.I)
            if match:
                title = _clean_title(match.group(1))[:120]
                break
    return {"source_id": source_id, "kind": kind, "title": title or PurePosixPath(name).stem}


def _windows(body: str, maximum: int = 1200, minimum: int = 800, overlap: int = 100):
    start = 0
    while start < len(body):
        end = min(start + maximum, len(body))
        if end < len(body):
            window = body[start:end]
            for pattern in (r"\n\s*\n", r"[。！？!?；;](?:[”’\"']|$)?|\.(?=\s)", r"\n", r"\s+"):
                boundaries = [m.end() for m in re.finditer(pattern, window) if m.end() >= minimum]
                if boundaries:
                    end = start + boundaries[-1]
                    break
        chunk = body[start:end].strip()
        if chunk:
            yield chunk
        if end == len(body):
            break
        # Prefer a sentence/word boundary for the small overlap.
        low = max(start + 1, end - overlap)
        match = re.search(r"\s+|[。！？!?；;]", body[low:end - 30])
        start = low + match.end() if match else low


def _merge_thin(sections: list[tuple[str, str, int]]) -> list[tuple[str, str]]:
    """把几乎没有正文的节并入相邻节。

    只有标题、只有文件名或近乎空白的页笔记若单独成块，又短又没有信息，却会凭标题词
    排在真正有内容的块前面（BM25 偏爱短块）。并入下一节；文档末尾的并入上一节。
    """
    merged: list[list] = []
    pending: list[str] = []
    for title, body, size in sections:
        if size < MIN_SECTION_CHARS:
            pending.append(body)
        else:
            merged.append([title, "".join(pending) + body])
            pending = []
    if pending:
        if merged:
            merged[-1][1] += "".join(pending)
        elif "".join(pending).strip():
            # 整篇都不足一个块：合成一块，内容不能丢
            merged.append([sections[0][0], "".join(pending)])
    return [(title, body) for title, body in merged]


def split_sections(raw: str) -> list[tuple[str, str]]:
    """按标题切节，把几乎没有正文的节并入相邻节，再按窗口切块。

    索引只收录正文：HTML 注释（详细稿里的哈希清单）与空锚点不进入分块，
    代码围栏内的同类文本仍算正文。
    """
    sections: list[tuple[str, str, int]] = []
    title, lines, size, fence = "开头", [], 0, ""
    raw_lines = raw.strip().splitlines(keepends=True)
    for i, line in enumerate(raw_lines):
        stripped = line.strip()
        marker = re.match(r"^(`{3,}|~{3,})", stripped)
        if marker:
            if not fence:
                fence = marker.group(1)[0]
            elif marker.group(1)[0] == fence:
                fence = ""
            lines.append(line)
            size += len("".join(stripped.split()))
            continue
        if not fence and _NON_CONTENT.fullmatch(stripped):
            continue
        heading = None
        if not fence:
            match = re.match(r"^#{1,6}\s+(.+?)\s*#*\s*$", stripped)
            bold = re.fullmatch(r"\*\*(.{1,100}?)\*\*[:：]?", stripped)
            if match or bold:
                heading = (match or bold).group(1)
            elif re.fullmatch(r"(?:摘要|abstract|结论|conclusion)\s*[:：]?", stripped, re.I):
                heading = stripped.rstrip(":：")
            elif stripped and i + 1 < len(raw_lines) and re.fullmatch(r"\s*(?:={3,}|-{3,})\s*", raw_lines[i + 1]):
                heading = stripped
        if heading:
            if lines:
                sections.append((title, "".join(lines), size))
            title, lines, size = _clean_title(heading), [], 0
            lines.append(line)
            continue
        lines.append(line)
        size += len("".join(stripped.split()))
    if lines:
        sections.append((title, "".join(lines), size))
    return [(section, chunk) for section, body in _merge_thin(sections) for chunk in _windows(body)]


def relative_name(value: str) -> str:
    value = str(value).replace("\\", "/")
    path = PurePosixPath(value)
    if (not value or "\x00" in value or path.is_absolute() or re.match(r"^[a-z]:", value, re.I)
            or ".." in path.parts or not path.parts):
        raise ValueError("报告路径必须是 report_dir 内的相对路径")
    return path.as_posix()


class Catalog:
    def __init__(self, report_dir: Path, db_path: Path | None = None):
        self.report_dir = Path(report_dir).resolve()
        self.db_path = Path(db_path) if db_path is not None else self.report_dir.parent / "knowledge.sqlite3"
        self.db_path = self.db_path.resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._stamp = None
        with self._connection() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS catalog_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                INSERT OR IGNORE INTO catalog_meta VALUES ('revision', '0');
                CREATE TABLE IF NOT EXISTS documents (
                    doc_id TEXT PRIMARY KEY, source_id TEXT NOT NULL, kind TEXT NOT NULL,
                    relative_path TEXT NOT NULL, title TEXT NOT NULL, content_hash TEXT NOT NULL,
                    mtime_ns INTEGER NOT NULL, size_bytes INTEGER NOT NULL, ctime_ns INTEGER NOT NULL,
                    inode INTEGER NOT NULL, device INTEGER NOT NULL,
                    archived INTEGER NOT NULL DEFAULT 0, pinned INTEGER NOT NULL DEFAULT 0,
                    last_accessed REAL, present INTEGER NOT NULL DEFAULT 1
                );
                CREATE UNIQUE INDEX IF NOT EXISTS documents_active_path ON documents(relative_path) WHERE present=1;
                CREATE INDEX IF NOT EXISTS documents_source ON documents(source_id);
                CREATE INDEX IF NOT EXISTS documents_hash ON documents(content_hash);
                CREATE TABLE IF NOT EXISTS chunks (
                    id INTEGER PRIMARY KEY, doc_id TEXT NOT NULL REFERENCES documents(doc_id),
                    ordinal INTEGER NOT NULL, section TEXT NOT NULL, text TEXT NOT NULL,
                    title_tokens TEXT NOT NULL, tokens TEXT NOT NULL, UNIQUE(doc_id, ordinal)
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
                    title_tokens, tokens, content='chunks', content_rowid='id',
                    tokenize="unicode61 remove_diacritics 0 tokenchars '._-/+'"
                );
                CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN
                    INSERT INTO chunks_fts(rowid, title_tokens, tokens) VALUES (new.id, new.title_tokens, new.tokens);
                END;
                CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks BEGIN
                    INSERT INTO chunks_fts(chunks_fts, rowid, title_tokens, tokens)
                    VALUES ('delete', old.id, old.title_tokens, old.tokens);
                END;
                CREATE TRIGGER IF NOT EXISTS chunks_au AFTER UPDATE ON chunks BEGIN
                    INSERT INTO chunks_fts(chunks_fts, rowid, title_tokens, tokens)
                    VALUES ('delete', old.id, old.title_tokens, old.tokens);
                    INSERT INTO chunks_fts(rowid, title_tokens, tokens) VALUES (new.id, new.title_tokens, new.tokens);
                END;
                COMMIT;
            """)
            conn.execute("INSERT OR IGNORE INTO catalog_meta VALUES ('report_dir', ?)", (str(self.report_dir),))
            if conn.execute("SELECT value FROM catalog_meta WHERE key='report_dir'").fetchone()[0] != str(self.report_dir):
                raise ValueError("同一台账不能用于不同报告目录，请指定独立 db_path")

    @contextmanager
    def _connection(self):
        conn = sqlite3.connect(str(self.db_path), timeout=15, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            yield conn
        finally:
            conn.close()

    @staticmethod
    def _signature(stat):
        return (stat.st_mtime_ns, stat.st_size, stat.st_ctime_ns, stat.st_ino, stat.st_dev)

    def _scan(self):
        result = {}
        for path in sorted(self.report_dir.rglob("*.md")):
            try:
                relative = path.relative_to(self.report_dir)
                if any((self.report_dir / Path(*relative.parts[:i])).is_symlink()
                       for i in range(1, len(relative.parts) + 1)):
                    continue
                if path.is_file() and path.resolve().is_relative_to(self.report_dir):
                    result[relative.as_posix()] = self._signature(path.stat())
            except FileNotFoundError:
                continue
        return result

    def refresh(self):
        with self._lock:
            # Parsing is outside the write transaction. A revision check serializes publishers.
            for _ in range(5):
                stamp = self._scan()
                if stamp == self._stamp:
                    return
                with self._connection() as conn:
                    conn.execute("BEGIN")
                    revision = conn.execute("SELECT value FROM catalog_meta WHERE key='revision'").fetchone()[0]
                    stored = conn.execute("SELECT value FROM catalog_meta WHERE key='chunker_version'").fetchone()
                    old = [dict(row) for row in conn.execute("SELECT * FROM documents")]
                    conn.commit()
                # 旧分块规则留下的索引（或从未记录过版本）：文件没变也要整库重新分块一次
                resplit = stored is None or stored[0] != CHUNKER_VERSION
                by_path = {row["relative_path"]: row for row in old if row["present"]}
                used = {by_path[path]["doc_id"] for path in stamp if path in by_path}
                prepared, unstable = [], False
                for path, signature in stamp.items():
                    previous = by_path.get(path)
                    if (previous and not resplit
                            and tuple(previous[key] for key in ("mtime_ns", "size_bytes", "ctime_ns", "inode", "device")) == signature):
                        info = {key: previous[key] for key in ("source_id", "kind", "title", "content_hash")}
                        raw = None
                    else:
                        try:
                            file = self.report_dir / path
                            data = file.read_bytes()
                            if self._signature(file.stat()) != signature:
                                unstable = True
                                break
                        except FileNotFoundError:
                            unstable = True
                            break
                        raw = data.decode("utf-8-sig", errors="replace")
                        info = metadata(path, raw)
                        info["content_hash"] = hashlib.sha256(data).hexdigest()
                    prepared.append((path, signature, info, raw))
                if unstable:
                    continue
                changes, chunks = [], {}
                for path, signature, info, raw in prepared:
                    previous = by_path.get(path)
                    if not previous:
                        missing = [row for row in old if row["doc_id"] not in used
                                   and (not row["present"] or row["relative_path"] not in stamp)
                                   and (not info["source_id"] or row["source_id"].startswith("local:")
                                        or row["source_id"] == info["source_id"])]
                        same_hash = [row for row in missing if row["content_hash"] == info["content_hash"]]
                        same_inode = [row for row in missing if row["present"] and (row["inode"], row["device"]) == signature[3:]
                                      and (row in same_hash or row["source_id"] == info["source_id"]
                                           or PurePosixPath(row["relative_path"]).name == PurePosixPath(path).name)]
                        candidates = same_inode or same_hash
                        if not candidates:
                            same_source = [row for row in missing if info["source_id"] and row["source_id"] == info["source_id"]]
                            same_name = [row for row in missing if row["present"] and PurePosixPath(row["relative_path"]).name == PurePosixPath(path).name]
                            source_count = sum(p not in by_path and data["source_id"] == info["source_id"] for p, _, data, _ in prepared)
                            name_count = sum(p not in by_path and PurePosixPath(p).name == PurePosixPath(path).name for p, _, _, _ in prepared)
                            # Ambiguous copies stay separate rather than stealing a pin/identity.
                            if len(same_source) == 1 and source_count == 1:
                                candidates = same_source
                            elif len(same_name) == 1 and name_count == 1:
                                candidates = same_name
                        if candidates:
                            previous = min(candidates, key=lambda row: (
                                row["content_hash"] != info["content_hash"], not row["present"],
                                row["source_id"] != info["source_id"],
                                row["relative_path"] != path,
                                PurePosixPath(row["relative_path"]).name != PurePosixPath(path).name,
                                row["doc_id"]))
                    if previous:
                        doc_id = previous["doc_id"]
                    else:
                        seed = (info["source_id"] or PurePosixPath(path).name) + ":" + info["content_hash"]
                        doc_id = uuid.uuid5(uuid.NAMESPACE_URL, "sprite:" + seed).hex
                        occupied = {row["doc_id"] for row in old} | used
                        while doc_id in occupied:
                            doc_id = uuid.uuid5(uuid.NAMESPACE_URL, doc_id + ":" + path).hex
                    used.add(doc_id)
                    if not info["source_id"]:
                        info["source_id"] = previous["source_id"] if previous else "local:" + doc_id
                        if previous and info["kind"] == "report":
                            info["kind"] = previous["kind"]
                    row = dict(info, doc_id=doc_id, relative_path=path, mtime_ns=signature[0], size_bytes=signature[1],
                               ctime_ns=signature[2], inode=signature[3], device=signature[4], archived=int(path.startswith("archive/")), present=1)
                    if not previous or any(previous[key] != value for key, value in row.items()):
                        changes.append(row)
                    if not previous or resplit or previous["content_hash"] != info["content_hash"] or previous["title"] != info["title"] or previous["source_id"] != info["source_id"]:
                        if raw is None:
                            raw = (self.report_dir / path).read_text(encoding="utf-8-sig", errors="replace")
                        chunks[doc_id] = [(i, section, text, " ".join(tokens(info["title"] + " " + info["source_id"] + " " + section)), " ".join(tokens(text)))
                                          for i, (section, text) in enumerate(split_sections(raw) or [(info["title"], "")])]
                removed = [row["doc_id"] for row in old if row["present"] and row["doc_id"] not in used]
                if stamp != self._scan():
                    continue
                with self._connection() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    if revision != conn.execute("SELECT value FROM catalog_meta WHERE key='revision'").fetchone()[0]:
                        conn.rollback()
                        continue
                    conn.executemany("UPDATE documents SET present=0 WHERE doc_id=?", [(doc_id,) for doc_id in removed])
                    for row in changes:
                        keys = list(row)
                        columns = ",".join(keys)
                        updates = ",".join(f"{key}=excluded.{key}" for key in keys if key != "doc_id")
                        conn.execute(f"INSERT INTO documents ({columns}) VALUES ({','.join('?' for _ in keys)}) ON CONFLICT(doc_id) DO UPDATE SET {updates}", tuple(row.values()))
                    for doc_id, values in chunks.items():
                        conn.execute("DELETE FROM chunks WHERE doc_id=?", (doc_id,))
                        conn.executemany("INSERT INTO chunks(doc_id, ordinal, section, text, title_tokens, tokens) VALUES (?, ?, ?, ?, ?, ?)",
                                         [(doc_id, *value) for value in values])
                    if changes or removed or resplit:
                        conn.execute("UPDATE catalog_meta SET value=CAST(value AS INTEGER)+1 WHERE key='revision'")
                    if resplit:
                        conn.execute("INSERT INTO catalog_meta(key, value) VALUES ('chunker_version', ?) "
                                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (CHUNKER_VERSION,))
                    conn.commit()
                self._stamp = stamp
                return
            # A later call retries a continuously changing directory without publishing stale data.

    @staticmethod
    def _document(row):
        result = dict(row)
        result.update(id=result["doc_id"], path=result["relative_path"],
                      updated_at=result["mtime_ns"] / 1_000_000_000,
                      archived=bool(result["archived"]), pinned=bool(result["pinned"]))
        return result

    @staticmethod
    def _match_query(query):
        terms = list(dict.fromkeys(tokens(query)))[:128]
        return " OR ".join('"' + term.replace('"', '""') + '"' for term in terms)

    def ranked_chunks(self, query: str, exclude_file: str | None = None) -> list[dict]:
        self.refresh()
        expression = self._match_query(query)
        if not expression:
            return []
        excluded = relative_name(exclude_file) if exclude_file else None
        exact_ids = source_ids(query)[:32]
        select = "c.id AS chunk_id, c.section, c.text, c.ordinal, d.*"
        with self._connection() as conn:
            rows = [dict(row) for row in conn.execute(
                f"SELECT {select}, -bm25(chunks_fts, 2.0, 1.0) AS score FROM chunks_fts "
                "JOIN chunks c ON c.id=chunks_fts.rowid JOIN documents d ON d.doc_id=c.doc_id "
                "WHERE chunks_fts MATCH ? AND d.present=1", (expression,))]
            if exact_ids:
                existing = {row["chunk_id"] for row in rows}
                exact = conn.execute(f"SELECT {select}, 0.0 AS score FROM chunks c JOIN documents d ON d.doc_id=c.doc_id "
                                     f"WHERE d.present=1 AND d.source_id IN ({','.join('?' for _ in exact_ids)})", exact_ids)
                rows.extend(dict(row) for row in exact if row["chunk_id"] not in existing)
        rows = [row for row in rows if row["relative_path"] != excluded]
        for row in rows:
            if row["source_id"] in exact_ids:
                row["score"] += 1_000_000
        return sorted(rows, key=lambda row: (-row["score"], row["relative_path"], row["ordinal"]))

    def touch(self, doc_ids):
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.executemany("UPDATE documents SET last_accessed=? WHERE doc_id=? AND present=1",
                             [(time.time(), doc_id) for doc_id in set(doc_ids)])
            conn.commit()

    def documents(self, query: str = "", limit: int = 100) -> list[dict]:
        if limit <= 0:
            return []
        self.refresh()
        if query.strip():
            rows = self.ranked_chunks(query)
            selected, seen = [], set()
            for row in rows:
                if row["doc_id"] not in seen:
                    seen.add(row["doc_id"])
                    selected.append(self._document(row))
                    if len(selected) >= limit:
                        break
            return selected
        with self._connection() as conn:
            return [self._document(row) for row in conn.execute(
                "SELECT * FROM documents WHERE present=1 ORDER BY pinned DESC, mtime_ns DESC, relative_path LIMIT ?", (limit,))]

    def stats(self) -> dict:
        self.refresh()
        with self._connection() as conn:
            row = conn.execute("SELECT COUNT(*) AS documents, COALESCE(SUM(archived),0) AS archived_documents, "
                               "COALESCE(SUM(kind='paper'),0) AS paper_documents, COALESCE(SUM(pinned),0) AS pinned_documents "
                               "FROM documents WHERE present=1").fetchone()
            result = dict(row)
            result["chunks"] = conn.execute("SELECT COUNT(*) FROM chunks c JOIN documents d ON d.doc_id=c.doc_id WHERE d.present=1").fetchone()[0]
            return result

    def set_pinned(self, document_id: str, pinned: bool) -> bool:
        self.refresh()
        with self._connection() as conn:
            return conn.execute("UPDATE documents SET pinned=? WHERE doc_id=? AND present=1", (int(bool(pinned)), document_id)).rowcount > 0

    def document(self, document_id: str) -> dict | None:
        self.refresh()
        with self._connection() as conn:
            row = conn.execute("SELECT * FROM documents WHERE doc_id=? AND present=1", (document_id,)).fetchone()
        if row is None:
            return None
        self.touch([document_id])
        result = self._document(row)
        result["last_accessed"] = time.time()
        return result

    def has_paper(self, stem: str) -> bool:
        self.refresh()
        ids = [value for value in source_ids(stem) if value.startswith("arxiv:")]
        with self._connection() as conn:
            if ids:
                return conn.execute(f"SELECT 1 FROM documents WHERE present=1 AND kind='paper' AND source_id IN ({','.join('?' for _ in ids)}) LIMIT 1", ids).fetchone() is not None
            name = PurePosixPath(str(stem).replace("\\", "/")).stem if str(stem).lower().endswith((".pdf", ".md")) else str(stem)
            return any(PurePosixPath(row[0]).stem.split("paper_", 1)[-1] == name
                       for row in conn.execute("SELECT relative_path FROM documents WHERE present=1 AND kind='paper'"))

    def rebuild_index(self):
        """只重建 FTS，保留台账中的 ID、置顶与原文。"""
        self.refresh()
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT INTO chunks_fts(chunks_fts) VALUES ('rebuild')")
            conn.commit()
