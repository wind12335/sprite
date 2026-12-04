"""本地报告检索、无损归档与评论去重；无需外部服务。"""

import hashlib
import json
import os
from pathlib import Path

from ..config import DATA_DIR
from .catalog import Catalog, relative_name, split_sections, tokens

HIST_FILE = DATA_DIR / "comment_history.json"
_tokens = tokens


class Knowledge:
    def __init__(self, report_dir: Path, db_path: Path | None = None):
        self.report_dir = Path(report_dir)
        self.catalog = Catalog(self.report_dir, db_path=db_path)

    _split_sections = staticmethod(split_sections)

    def _refresh(self) -> None:
        self.catalog.refresh()

    def maybe_refresh(self):
        self._refresh()

    def search(self, query: str, k: int = 3, exclude_file: str | None = None) -> list[dict]:
        if k <= 0:
            return []
        rows = self.catalog.ranked_chunks(query, exclude_file)
        first, rest, seen = [], [], set()
        for row in rows:
            # Identical cross-day copies of one source should not crowd out other sources.
            key = (row["source_id"], row["content_hash"])
            if key not in seen:
                seen.add(key)
                first.append(row)
            else:
                rest.append(row)
        selected = (first + rest)[:k]
        if selected:
            self.catalog.touch(row["doc_id"] for row in selected)
        return [{"file": row["relative_path"], "video": row["title"], "section": row["section"],
                 "text": row["text"], "score": round(row["score"], 8),
                 "document_id": row["doc_id"], "title": row["title"],
                 "source_id": row["source_id"], "archived": bool(row["archived"])} for row in selected]

    def matched_files(self, query: str) -> list[tuple[float, str]]:
        scores = {}
        for row in self.catalog.ranked_chunks(query):
            if row["kind"] == "summary" or Path(row["relative_path"]).name.startswith("distill_"):
                continue
            path = row["relative_path"]
            scores[path] = scores.get(path, 0.0) + row["score"]
        return sorted(((score, path) for path, score in scores.items()), reverse=True)

    def size(self) -> int:
        return self.catalog.stats()["chunks"]

    def documents(self, query: str = "", limit: int = 100) -> list[dict]:
        return self.catalog.documents(query, limit)

    def stats(self) -> dict:
        return self.catalog.stats()

    def set_pinned(self, document_id: str, pinned: bool) -> bool:
        return self.catalog.set_pinned(document_id, pinned)

    def document(self, document_id: str) -> dict | None:
        return self.catalog.document(document_id)

    def has_paper(self, stem: str) -> bool:
        return self.catalog.has_paper(stem)


def _safe_report_path(root: Path, name: str) -> Path:
    relative = relative_name(name)
    path = root / relative
    if not path.resolve().is_relative_to(root):
        raise ValueError("报告路径不能逃逸 report_dir")
    parts = Path(relative).parts
    if any((root / Path(*parts[:i])).is_symlink() for i in range(1, len(parts) + 1)):
        raise ValueError("归档路径不能包含符号链接")
    return path


def archive_reports(report_dir: Path, files: list[str]) -> list[str]:
    """返回 archive/ 内相对路径；不覆盖任何目标，已归档文件原样返回。"""
    root = Path(report_dir).resolve()
    # Validate the entire request before moving anything.
    sources = [_safe_report_path(root, name) for name in files]
    archive = _safe_report_path(root, "archive")
    moved = []
    for src in sources:
        if not src.is_file() or src.with_suffix(".dossier.json").is_file():
            continue
        relative = src.relative_to(root)
        if relative.parts[0] == "archive":
            moved.append(relative.as_posix())
            continue
        destination = _safe_report_path(root, (Path("archive") / relative).as_posix())
        destination.parent.mkdir(parents=True, exist_ok=True)
        digest = None
        attempt = 0
        while True:
            try:
                # link is atomic and fails if the target exists, unlike POSIX rename.
                os.link(src, destination, follow_symlinks=False)
                break
            except FileExistsError:
                if digest is None:
                    digest = hashlib.sha256(src.read_bytes()).hexdigest()[:12]
                attempt += 1
                suffix = "" if attempt == 1 else f"-{attempt}"
                destination = archive / relative.parent / f"{src.stem}-{digest}{suffix}{src.suffix}"
                _safe_report_path(root, destination.relative_to(root).as_posix())
        # Do not unlink a replacement concurrently written at the old path.
        try:
            if src.samefile(destination):
                src.unlink()
        except FileNotFoundError:
            pass
        moved.append(destination.relative_to(root).as_posix())
    return moved


class CommentHistory:
    """已发评论历史：检索相似旧评论，防止观点/句式重复。"""

    def __init__(self, path: Path = HIST_FILE):
        self.path = path
        self._items: list[dict] = []
        self._load()

    def _load(self) -> None:
        if self.path.exists():
            try:
                self._items = json.loads(self.path.read_text(encoding="utf-8"))
            except Exception:
                self._items = []

    def add(
        self,
        video_title: str,
        bvid: str,
        text: str,
        aid: int | None = None,
        rpid: int | None = None,
    ) -> None:
        self._items.append(
            {
                "video": video_title[:60],
                "bvid": bvid,
                "aid": aid,
                "rpid": rpid,
                "text": text,
                "tokens": _tokens(text)[:60],
                "ts": __import__("time").time(),
            }
        )
        self.save()

    def save(self) -> None:
        self._items = self._items[-200:]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self._items, ensure_ascii=False, indent=2), encoding="utf-8")

    def similar(self, query: str, k: int = 3) -> list[str]:
        q = set(_tokens(query))
        if not q or not self._items:
            return []
        scored = []
        for it in self._items:
            # Old histories used a different tokenizer; retokenize on read, not on disk.
            its = set(_tokens(it["text"]))
            overlap = len(q & its)
            if overlap:
                scored.append((overlap, it))
        scored.sort(key=lambda x: -x[0])
        return [f"《{it['video']}》下: {it['text']}" for _, it in scored[:k]]
