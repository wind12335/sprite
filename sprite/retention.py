import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import uuid
from contextlib import contextmanager

from .document_workflow import atomic_write_text, bounded_summary, sha256_file, sync_directory
from .mind.catalog import source_ids
from .mind.knowledge import Knowledge


class RetentionError(RuntimeError):
    pass


class RetentionCancelled(Exception):
    """用户取消了整理。已生成的详细稿保留；未进入清理阶段，没有任何文件被删除。"""


@contextmanager
def maintenance_lock(root):
    path = Path(root) / "data/knowledge.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RetentionError("知识库写任务正在运行，请完成后再整理或清理。") from None
        yield


def _hash(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _save(path, value):
    atomic_write_text(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


class Retention:
    def __init__(self, root, cfg, kb=None):
        self.root = Path(root).resolve()
        self.reports = self.root / cfg.get("watch", {}).get("report_dir", "data/reports")
        self.papers = self.root / cfg.get("ingest", {}).get("papers_dir", "data/papers")
        self.directory = self.root / "data/retention"
        self.kb = kb or Knowledge(self.reports)

    def _safe(self, path):
        path = Path(path)
        path = path if path.is_absolute() else self.root / path
        try:
            relative = path.relative_to(self.root / "data")
        except ValueError:
            raise RetentionError("清理仅支持项目 data 目录内的资料。") from None
        if ".." in relative.parts or not relative.parts:
            raise RetentionError("清理路径无效。")
        if any((self.root / "data" / Path(*relative.parts[:i])).is_symlink() for i in range(len(relative.parts) + 1)):
            raise RetentionError("资料路径不能包含符号链接。")
        if not path.resolve().is_relative_to(self.root / "data"):
            raise RetentionError("资料路径越出项目 data 目录。")
        return path

    def _snapshot(self, path):
        path = self._safe(path)
        before = path.stat()
        if not path.is_file():
            raise RetentionError("资料不是普通文件。")
        digest = sha256_file(path)
        after = path.stat()
        identity = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
        if identity(before) != identity(after):
            raise RetentionError("读取时文件发生变化，请重新生成整理计划。")
        return {"path": path.relative_to(self.root).as_posix(), "sha256": digest, "size_bytes": after.st_size}

    def _pinned_pdf_sources(self, pinned):
        hashes, names = set(), set()
        for document in pinned:
            text = self._safe(self.reports / document["path"]).read_bytes().decode("utf-8")
            names.update(re.findall(r"^>\s*文件[：:]\s*(.+?)\s*$", text, re.M))
            for match in re.finditer(r"<!-- sprite-paper-source: (\{[^\n]*\}) -->", text):
                try:
                    source = json.loads(match[1])
                    if isinstance(source, dict) and isinstance(source.get("sha256"), str):
                        hashes.add(source["sha256"])
                except ValueError:
                    pass
        return hashes, names

    def _scan(self):
        self._safe(self.reports)
        self._safe(self.papers)
        self._safe(self.directory)
        pinned = [d for d in self.kb.documents(limit=100000) if d.get("pinned")]
        pinned_paths = {d["path"] for d in pinned}
        pinned_ids = {d["source_id"] for d in pinned}
        pinned_hashes, pinned_names = self._pinned_pdf_sources(pinned)
        pdfs, notes, protected = [], [], []
        for folder, suffix, target in ((self.papers / "absorbed", ".pdf", pdfs), (self.reports / "archive", ".md", notes)):
            self._safe(folder)
            for path in sorted(folder.rglob("*")):
                if not path.is_file() or path.suffix.lower() != suffix:
                    continue
                try:
                    self._safe(path)
                except RetentionError:
                    protected.append({"name": str(path.relative_to(self.root)), "reason": "符号链接或目录逃逸，保留。"})
                    continue
                relative = path.relative_to(self.reports).as_posix() if suffix == ".md" else ""
                pdf_pinned = suffix == ".pdf" and (pinned_ids.intersection(source_ids(path.stem))
                    or path.name in pinned_names or pinned_hashes and sha256_file(path) in pinned_hashes)
                if relative in pinned_paths or pdf_pinned:
                    protected.append({"name": path.relative_to(self.root).as_posix(), "reason": "收藏资料，保留。"})
                elif suffix == ".md" and (path.name.startswith("distill_") or path.name.endswith("_dossier.md")):
                    protected.append({"name": path.relative_to(self.root).as_posix(), "reason": "综述或详细知识稿，保留。"})
                else:
                    target.append(path)
        if len(pdfs) > 200 or len(notes) > 2000:
            raise RetentionError("单次整理超过200篇PDF或2000份笔记，请先缩小资料范围。")
        return pdfs, notes, protected

    def _plan(self, plan_id):
        if not isinstance(plan_id, str) or not re.fullmatch(r"[0-9a-f]{32}", plan_id):
            raise RetentionError("整理计划编号无效。")
        plan = _read_json(self._safe(self.directory / f"{plan_id}.json"))
        if plan.get("id") != plan_id or plan.get("version") != 1:
            raise RetentionError("整理计划无效。")
        items = plan.get("candidates")
        if not isinstance(items, list) or any(not isinstance(c, dict) or c.get("kind") not in ("pdf", "note") for c in items):
            raise RetentionError("整理计划的资料类型无效。")
        if len({c["path"] for c in items}) != len(items):
            raise RetentionError("整理计划包含重复目标。")
        return plan

    def _view(self, plan):
        completed = plan.get("deleted", [])
        candidates = [{**c, "name": c["path"]} for c in plan["candidates"] if c["path"] not in completed]
        return {"plan_id": plan["id"], "candidates": candidates, "protected": plan["protected"],
                "retained_outputs": [o["path"] for o in plan["outputs"] if o["path"].endswith(".md")],
                "reclaimable_bytes": sum(c["size_bytes"] for c in candidates), "automatic_deletion": False,
                "notes": ["先生成详细知识稿与专题综述，再核对并确认删除；删除不可撤销。",
                          "归档笔记全文保存在合并文档附录中；日报不是删除依据。",
                          "PDF提炼仍有信息损失，机械校验不能证明公式、图表和语义完整。"],
                "status": plan["status"], "warnings": plan.get("warnings", [])}

    def preview(self):
        self._safe(self.reports)
        self._safe(self.papers)
        self._safe(self.directory)
        latest = self.directory / "latest.json"
        if latest.exists():
            try:
                plan = self._plan(_read_json(latest)["id"])
                return self._view(plan)
            except (OSError, ValueError, KeyError) as error:
                raise RetentionError("整理计划损坏，请重新生成，不能按旧预览删除。") from error
        pdfs, notes, protected = self._scan()
        return {"plan_id": None, "candidates": [], "protected": protected,
                "retained_outputs": [], "reclaimable_bytes": 0, "automatic_deletion": False,
                "notes": [f"待整理：{len(pdfs)}篇已归档PDF、{len(notes)}份归档笔记。先生成详细知识稿及综述，不直接删除。",
                          "旧日报或短摘要不能作为PDF删除依据。"], "warnings": []}

    def prepare(self, llm, topic="知识库整理", progress=None, cancel=None):
        """progress(text) 回报进度；cancel() 返回 True 时在安全点中断（篇与篇之间）。"""
        from .paper_dossier import DossierCancelled, build_dossier

        def report(text):
            if progress:
                progress(text)

        def checkpoint():
            if cancel and cancel():
                raise RetentionCancelled()

        with maintenance_lock(self.root):
            pdfs, notes, protected = self._scan()
            sources, candidates, outputs, warnings = [], [], {}, []
            pdf_results = []
            total = len(pdfs)
            report(f"待整理 {total} 篇PDF、{len(notes)} 份归档笔记；逐篇生成详细稿（每篇约数分钟）")
            for index, pdf in enumerate(pdfs, 1):
                checkpoint()
                name = Path(pdf).name
                report(f"详细稿 {index}/{total}：{name[:48]}")
                original = self._snapshot(pdf)
                try:
                    try:
                        if cancel or progress:
                            dossier = build_dossier(pdf, self.reports, llm,
                                                    cancel=cancel, progress=progress)
                        else:
                            # 无人监听时走原签名：兼容只接受位置参数的旧调用方与测试桩
                            dossier = build_dossier(pdf, self.reports, llm)
                    except DossierCancelled:
                        raise RetentionCancelled() from None
                    output = self._snapshot(Path(dossier["path"]))
                    manifest = self._snapshot(Path(dossier["manifest"]))
                    if dossier["pdf_sha256"] != original["sha256"] or dossier["report_sha256"] != output["sha256"]:
                        raise RetentionError("详细知识稿与来源哈希不一致。")
                    outputs[output["path"]] = output
                    outputs[manifest["path"]] = manifest
                    text = self._safe(output["path"]).read_bytes().decode("utf-8")
                    sources.append((Path(output["path"]).name, text))
                    issues = list(dossier.get("blockers", []))
                    warnings.extend(f"{pdf.name}：{warning}" for warning in dossier.get("warnings", []))
                    if issues:
                        protected.append({"name": original["path"], "reason": "；".join(issues)})
                    else:
                        pdf_results.append({**original, "kind": "pdf", "reason": "逐段详细稿及专题综述已保存；需核对后确认删除原PDF。"})
                except (OSError, ValueError, RuntimeError) as error:
                    protected.append({"name": original["path"], "reason": f"详细稿生成或校验失败（{type(error).__name__}），原PDF保留。"})
            note_sources = []
            for path in notes:
                original = self._snapshot(path)
                text = path.read_bytes().decode("utf-8")
                if _hash(text) != original["sha256"]:
                    raise RetentionError("归档笔记在读取时发生变化。")
                relative = path.relative_to(self.reports).as_posix()
                sources.append((relative, text))
                note_sources.append((original, relative, text))
            if not sources:
                plan = {"version": 1, "id": uuid.uuid4().hex, "status": "ready", "topic": topic,
                        "created_at": dt.datetime.now(dt.timezone.utc).isoformat(), "candidates": [], "outputs": [],
                        "protected": protected, "warnings": ["没有可合并的资料；原文件均保留。"], "deleted": []}
                return self._publish_plan(plan)
            fingerprint = _hash(json.dumps({"recipe": 1, "topic": topic, "sources": [(n, _hash(t)) for n, t in sources]}, ensure_ascii=False))
            collection = self.reports / f"distill_collection_{fingerprint}.md"
            alternatives = [collection, *sorted(self.reports.glob(f"distill_collection_{fingerprint}_recovery_*.md"))]
            collection = next((p for p in alternatives if p.with_suffix(".collection.json").exists()), collection)
            sidecar = collection.with_suffix(".collection.json")
            if collection.exists() and not sidecar.exists():
                collection = self.reports / f"distill_collection_{fingerprint}_recovery_{uuid.uuid4().hex[:12]}.md"
                sidecar = collection.with_suffix(".collection.json")
            if collection.exists() or sidecar.exists():
                try:
                    known = _read_json(sidecar)
                    if known["output_sha256"] != sha256_file(collection) or known["fingerprint"] != fingerprint:
                        raise ValueError()
                except (OSError, ValueError, KeyError):
                    raise RetentionError("已有合并文档被修改或不完整，不覆盖它；请先检查该文档。") from None
            else:
                synthesis = bounded_summary(llm, sources,
                    f"围绕主题“{topic}”撰写详细专题综述。区分每篇论文和笔记的证据，梳理研究问题、创新点及其推导、"
                    "术语中英及定义、公式和变量、算法步骤、实验条件与具体数字、消融对比、适用范围和局限。"
                    "明确来源冲突与未覆盖部分，不为了短而省去关键知识，不编造公式和实验结果。", max_tokens=8000, retries=0)
                text = f"# {topic}：专题综述与知识档案\n\n{synthesis}\n\n"
                text += "## 保留的逐篇详细知识稿\n\n" + "\n".join(f"- `{Path(o['path']).relative_to(self.reports.relative_to(self.root))}`" for o in outputs.values() if o["path"].endswith(".md")) + "\n\n"
                text += "## 原始归档笔记全文（保真附录）\n\n"
                retained = []
                for original, relative, source_text in note_sources:
                    text += f"\n### 来源：{relative}\n\n"
                    start = len(text)
                    text += source_text
                    retained.append({"path": relative, "sha256": original["sha256"], "start": start, "end": len(text)})
                    text += "\n\n"
                metadata = {"version": 1, "kind": "retention_collection", "fingerprint": fingerprint,
                            "output_sha256": _hash(text), "sources": retained,
                            "dossiers": [o for o in outputs.values() if o["path"].endswith(".md")]}
                atomic_write_text(collection, text)
                try:
                    _save(sidecar, metadata)
                except OSError:
                    if sha256_file(collection) == metadata["output_sha256"]:
                        collection.unlink()
                    raise
            outputs[str(collection.relative_to(self.root))] = self._snapshot(collection)
            outputs[str(sidecar.relative_to(self.root))] = self._snapshot(sidecar)
            for candidate in pdf_results:
                if self._snapshot(candidate["path"])["sha256"] != candidate["sha256"]:
                    raise RetentionError("生成综述期间原PDF发生变化，禁止删除。")
                candidates.append(candidate)
            for original, _, _ in note_sources:
                if self._snapshot(original["path"])["sha256"] != original["sha256"]:
                    raise RetentionError("生成综述期间原笔记发生变化，禁止删除。")
                candidates.append({**original, "kind": "note", "reason": "综述已生成，笔记原文完整保留在合并文档附录。"})
            self._verify_collection(sidecar)
            plan = {"version": 1, "id": uuid.uuid4().hex, "status": "ready", "topic": topic,
                    "created_at": dt.datetime.now(dt.timezone.utc).isoformat(), "candidates": candidates,
                    "outputs": list(outputs.values()), "protected": protected, "warnings": warnings, "deleted": []}
            self.kb.maybe_refresh()
            return self._publish_plan(plan)

    def _publish_plan(self, plan):
        _save(self._safe(self.directory / f"{plan['id']}.json"), plan)
        _save(self.directory / "latest.json", {"id": plan["id"]})
        return self._view(plan)

    def _verify_collection(self, sidecar):
        metadata = _read_json(self._safe(sidecar))
        output = Path(sidecar).with_suffix(".md")
        output = output.with_name(output.name.replace(".collection.md", ".md"))
        text = self._safe(output).read_bytes().decode("utf-8")
        if metadata.get("kind") != "retention_collection" or _hash(text) != metadata.get("output_sha256"):
            raise RetentionError("合并文档校验失败。")
        for source in metadata["sources"]:
            if type(source.get("start")) is not int or type(source.get("end")) is not int or not 0 <= source["start"] <= source["end"] <= len(text):
                raise RetentionError("合并文档的原文定位无效。")
            if _hash(text[source["start"]:source["end"]]) != source["sha256"]:
                raise RetentionError("原文附录校验失败，不允许删除。")
        return metadata

    def _evidence(self, plan):
        retained_notes, dossiers, included_dossiers = set(), {}, set()
        outputs = {o["path"]: o for o in plan["outputs"]}
        for output in outputs.values():
            path = self._safe(output["path"])
            if not path.is_relative_to(self.reports) or path.suffix not in (".md", ".json") or self._snapshot(path)["sha256"] != output["sha256"]:
                raise RetentionError("保留文档已变化或丢失，请重新生成计划。")
            if path.name.endswith(".collection.json"):
                metadata = self._verify_collection(path)
                for source in metadata["sources"]:
                    retained = self._safe(self.reports / source["path"])
                    retained_notes.add((retained.relative_to(self.root).as_posix(), source["sha256"]))
                included_dossiers.update((d["path"], d["sha256"]) for d in metadata.get("dossiers", []))
            elif path.name.endswith(".dossier.json"):
                metadata = _read_json(path)
                report = path.with_name(path.name.removesuffix(".dossier.json") + ".md")
                name = report.relative_to(self.root).as_posix()
                if metadata.get("kind") != "paper_dossier" or metadata.get("version") != 1 or metadata.get("blockers"):
                    continue
                if name in outputs and outputs[name]["sha256"] == metadata.get("report_sha256"):
                    dossiers[metadata["pdf_sha256"]] = (name, metadata["report_sha256"])
        for item in plan["candidates"]:
            if item["kind"] == "note" and (item["path"], item["sha256"]) not in retained_notes:
                raise RetentionError("待删笔记未完整保留在档案中。")
            if item["kind"] == "pdf" and dossiers.get(item["sha256"]) not in included_dossiers:
                raise RetentionError("待删PDF缺少合格详细稿或专题综述。")

    def cleanup(self, plan_id):
        with maintenance_lock(self.root):
            plan = self._plan(plan_id)
            if plan["status"] == "completed":
                return {"deleted_count": len(plan["deleted"]), "released_bytes": plan.get("released_bytes", 0), "already_completed": True}
            if plan["status"] not in ("ready", "deleting"):
                raise RetentionError("整理计划尚未准备完成。")
            pdfs, notes, _ = self._scan()
            allowed = {str(p.relative_to(self.root)) for p in pdfs + notes}
            pinned_documents = [d for d in self.kb.documents(limit=100000) if d.get("pinned")]
            pinned = {d["path"] for d in pinned_documents}
            pinned_hashes, pinned_names = self._pinned_pdf_sources(pinned_documents)
            if any(c["kind"] == "pdf" and (c["sha256"] in pinned_hashes or Path(c["path"]).name in pinned_names)
                   or c["kind"] == "note" and Path(c["path"]).relative_to(self.reports.relative_to(self.root)).as_posix() in pinned
                   for c in plan["candidates"] if c["path"] not in plan["deleted"]):
                raise RetentionError("资料已收藏，原文件保留。")
            self._evidence(plan)
            for i, item in enumerate(plan["candidates"]):
                if item["path"] in plan["deleted"]:
                    continue
                path = self._safe(item["path"])
                permitted_root = self.papers / "absorbed" if item["kind"] == "pdf" else self.reports / "archive"
                if not path.is_relative_to(permitted_root) or path.suffix.lower() != (".pdf" if item["kind"] == "pdf" else ".md"):
                    raise RetentionError("删除目标不在允许的资料目录。")
                staged = self._safe(self.directory / f"pending-{plan_id}-{i}")
                existing = staged if staged.exists() else path
                if not existing.exists():
                    if plan["status"] == "deleting" and item["path"] in plan.get("started", []):
                        continue
                    raise RetentionError("来源已丢失，请重新生成整理计划。")
                if path.exists() and item["path"] not in allowed:
                    raise RetentionError("来源已收藏或不再允许清理，请重新生成计划。")
                if existing == staged and plan["status"] != "deleting":
                    raise RetentionError("存在意外的暂存文件，已停止清理。")
                if self._snapshot(existing)["sha256"] != item["sha256"]:
                    raise RetentionError("来源内容已变化，禁止按旧计划删除。")
            if any(Path(o["path"]).relative_to(self.reports.relative_to(self.root)).as_posix() in pinned for o in plan["outputs"] if o["path"].endswith("_dossier.md")):
                raise RetentionError("详细知识稿已收藏，原PDF保留。")
            for output in plan["outputs"]:
                path = self._safe(output["path"])
                with path.open("rb") as stream:
                    os.fsync(stream.fileno())
                sync_directory(path.parent)
            plan["status"] = "deleting"
            _save(self.directory / f"{plan_id}.json", plan)
            for i, item in enumerate(plan["candidates"]):
                if item["path"] in plan["deleted"]:
                    continue
                path = self._safe(item["path"])
                staged = self._safe(self.directory / f"pending-{plan_id}-{i}")
                if not staged.exists() and path.exists():
                    if self._snapshot(path)["sha256"] != item["sha256"]:
                        raise RetentionError("删除前来源发生变化，剩余文件保留。")
                    if item["path"] not in plan.setdefault("started", []):
                        plan["started"].append(item["path"])
                        _save(self.directory / f"{plan_id}.json", plan)
                    os.rename(path, staged)
                    sync_directory(path.parent)
                    sync_directory(staged.parent)
                if staged.exists():
                    if sha256_file(staged) != item["sha256"]:
                        if not path.exists():
                            os.rename(staged, path)
                        raise RetentionError("暂存校验失败，文件未删除。")
                    staged.unlink()
                    sync_directory(staged.parent)
                plan["deleted"].append(item["path"])
                plan["released_bytes"] = plan.get("released_bytes", 0) + item["size_bytes"]
                _save(self.directory / f"{plan_id}.json", plan)
            plan["status"] = "completed"
            _save(self.directory / f"{plan_id}.json", plan)
            self.kb.maybe_refresh()
            return {"deleted_count": len(plan["deleted"]), "released_bytes": plan.get("released_bytes", 0),
                    "retained_outputs": self._view(plan)["retained_outputs"], "already_completed": False}
