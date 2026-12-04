"""日志与运行时工具：时间戳日志、token 记账、进程锁。"""

import builtins
import datetime
import fcntl
import json
import os
import sys
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from .config import DATA_DIR

USAGE_FILE = DATA_DIR / "token_usage.json"
LOCK_FILE = DATA_DIR / "sprite.lock"

_orig_print = builtins.print


def install_timestamped_print() -> None:
    """给所有 print 加 [时间] 前缀（含第三方库输出）；FISHBOT_RAW_LOG=1 可关闭。"""
    if os.environ.get("FISHBOT_RAW_LOG"):
        return

    def _print(*args, **kwargs):
        ts = datetime.datetime.now().strftime("%m-%d %H:%M:%S")
        _orig_print(f"[{ts}]", *args, **kwargs)

    builtins.print = _print


# ---------- token 记账 ----------

def _token_count(value):
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


@contextmanager
def _usage_db():
    USAGE_FILE.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(USAGE_FILE.with_suffix(".sqlite3"), timeout=15)
    try:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS usage (
                day TEXT NOT NULL, model TEXT NOT NULL, calls INTEGER NOT NULL,
                prompt_tokens INTEGER NOT NULL, completion_tokens INTEGER NOT NULL,
                PRIMARY KEY(day, model));
            CREATE TABLE IF NOT EXISTS usage_meta (key TEXT PRIMARY KEY);
        """)
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM usage_meta WHERE key='legacy_imported'").fetchone():
            try:
                legacy = json.loads(USAGE_FILE.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                legacy = {}
            if isinstance(legacy, dict) and legacy.get("date") and isinstance(legacy.get("models"), dict):
                for model, counts in legacy["models"].items():
                    if isinstance(counts, dict):
                        db.execute("INSERT OR IGNORE INTO usage VALUES (?,?,?,?,?)",
                                   (legacy["date"], model, _token_count(counts.get("calls")),
                                    _token_count(counts.get("prompt_tokens")),
                                    _token_count(counts.get("completion_tokens"))))
            db.execute("INSERT INTO usage_meta VALUES ('legacy_imported')")
        db.commit()
        with db:
            yield db
    finally:
        db.close()


def track_usage(model: str, usage: dict) -> None:
    if not isinstance(usage, dict):
        return
    with _usage_db() as db:
        db.execute("INSERT INTO usage VALUES (?,?,1,?,?) ON CONFLICT(day,model) DO UPDATE SET "
                   "calls=calls+1, prompt_tokens=prompt_tokens+excluded.prompt_tokens, "
                   "completion_tokens=completion_tokens+excluded.completion_tokens",
                   (str(datetime.date.today()), model, _token_count(usage.get("prompt_tokens")),
                    _token_count(usage.get("completion_tokens"))))


def today_usage() -> dict:
    today = str(datetime.date.today())
    with _usage_db() as db:
        models = {row[0]: {"calls": row[1], "prompt_tokens": row[2], "completion_tokens": row[3]}
                  for row in db.execute("SELECT model,calls,prompt_tokens,completion_tokens "
                                        "FROM usage WHERE day=? ORDER BY model", (today,))}
    return {"date": today, "models": models}


def usage_summary() -> str:
    d = today_usage()
    if not d["models"]:
        return "今日 token 消耗：暂无记录"
    parts = [
        f"{m}：{v['calls']}次 输入{v['prompt_tokens']:,} 输出{v['completion_tokens']:,}"
        for m, v in d["models"].items()
    ]
    return "今日 token 消耗 → " + "  |  ".join(parts)


# ---------- 文本清洗 ----------

import re as _re

_AT_PATTERN = _re.compile(r"(?<![\w@.])@[0-9A-Za-z_\u4e00-\u9fff\-·]+")


def strip_mentions(text: str) -> str:
    """剥掉 LLM 正文里自行写入的 @昵称（防止误@UP主/陌生人触发通知）。

    发送方拼接的受控@前缀应在清洗之后再拼。
    """
    cleaned = _AT_PATTERN.sub("", text)
    return _re.sub(r"\s{2,}", " ", cleaned).strip()


# ---------- 进程锁 ----------

_lock_handles = []  # 持有文件描述符，直到进程结束才释放 flock。


class LockBusy(RuntimeError):
    """锁被其他任务占用。带友好说明，调用方可据此给出准确指引而非泛化的'检查配置'。"""


def acquire_lock(name: str = "sprite") -> None:
    """独占文件锁：防止双开导致重复发布。不同入口可用不同 name 互不阻塞。"""
    if name in ("qq", "sprite"):
        from .platforms import AlreadyRunning, acquire_platform_locks

        try:
            _lock_handles.extend(acquire_platform_locks("qq" if name == "qq" else "bilibili", DATA_DIR.parent))
        except AlreadyRunning as error:
            _orig_print(str(error))
            sys.exit(1)
        return
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    lock_path = DATA_DIR / f"{name}.lock"
    f = open(lock_path, "a+")
    try:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        hint = ("另一个知识库写任务（论文精读/抓取入库/日报/蒸馏）正在进行，"
                "完成后即可启动B站；无需修改配置。") if name == "knowledge" else "请等待该任务退出。"
        _orig_print(f"⛔ 已有 {name} 实例在运行（{lock_path.name} 被占用）。{hint}")
        _orig_print("   不要删除仍被占用的锁文件。")
        raise LockBusy(name)
    f.seek(0)
    f.truncate()
    f.write(f"{os.getpid()} {datetime.datetime.now().isoformat()}\n")
    f.flush()
    _lock_handles.append(f)
