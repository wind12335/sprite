import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import uuid
from contextlib import contextmanager

from .config import ROOT, load_config

STATE_DIR = Path.home() / ".local/state/sprite/platforms"
PLATFORMS = ("qq", "bilibili")
BILI_COMMANDS = {"watch", "reply-loop", "social", "dynamic", "video"}
LAUNCH_ID = os.environ.get("SPRITE_PLATFORM_LAUNCH_ID") or uuid.uuid4().hex


class PlatformError(RuntimeError):
    pass


class AlreadyRunning(PlatformError):
    pass


def command_platform(command, post=False):
    if command == "qq":
        return "qq"
    if command in BILI_COMMANDS or command == "card" and post:
        return "bilibili"
    return None


def _read(path):
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
        return result if isinstance(result, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".platform-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _birth(pid):
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return fields[19] if fields[0] != "Z" else None
    except (OSError, IndexError):
        return None


def process_identity(pid):
    proc = Path(f"/proc/{pid}")
    try:
        if proc.stat().st_uid != os.getuid():
            return None
        argv = proc.joinpath("cmdline").read_bytes().decode(errors="replace").split("\0")
        index = next(i for i, arg in enumerate(argv) if Path(arg).name == "main.py")
        role = command_platform(argv[index + 1], "--post" in argv[index + 2:])
        script = Path(argv[index])
        if not script.is_absolute():
            script = proc.joinpath("cwd").resolve() / script
        root = script.resolve().parent
        if role is None or not (root / "sprite/config.py").is_file():
            return None
        started = _birth(pid)
        return {"pid": pid, "started": started, "root": str(root), "platform": role} if started else None
    except (OSError, StopIteration, IndexError):
        return None


def platform_processes():
    result = []
    for entry in Path("/proc").iterdir():
        if entry.name.isdecimal():
            identity = process_identity(int(entry.name))
            if identity:
                result.append(identity)
    return result


def _paths(platform, root):
    if platform not in PLATFORMS:
        raise PlatformError("未知平台。")
    return (STATE_DIR / f"{platform}.lock", Path(root) / "data" / ("qq.lock" if platform == "qq" else "sprite.lock"))


def _write_owner(handles, platform, root, pid):
    value = {"pid": pid, "started": _birth(pid), "root": str(Path(root).resolve()), "platform": platform}
    for handle in handles:
        handle.seek(0)
        handle.truncate()
        json.dump(value, handle)
        handle.flush()


def acquire_platform_locks(platform, root=ROOT, *, inherit=True):
    paths = _paths(platform, root)
    inherited = os.environ.pop("SPRITE_PLATFORM_LOCKS", None) if inherit else None
    handles = []
    try:
        if inherited:
            record = json.loads(inherited)
            if record.get("platform") != platform or record.get("root") != str(Path(root).resolve()):
                raise PlatformError("继承的运行锁与当前平台不匹配。")
            descriptors = record.get("fds", [])
            if len(descriptors) != 2 or any(type(fd) is not int for fd in descriptors):
                raise PlatformError("继承的运行锁无效。")
            for fd, path in zip(descriptors, paths):
                actual, expected = os.fstat(fd), path.stat()
                if (actual.st_dev, actual.st_ino) != (expected.st_dev, expected.st_ino):
                    raise PlatformError("继承的运行锁已变化。")
                handles.append(os.fdopen(fd, "r+", encoding="utf-8"))
                os.set_inheritable(fd, False)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            for path in paths:
                path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                handle = os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT, 0o600), "r+", encoding="utf-8")
                handles.append(handle)
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if any(p["platform"] == platform and p["pid"] != os.getpid() for p in platform_processes()):
                raise AlreadyRunning("已有该平台进程在运行，不会重复启动。")
        _write_owner(handles, platform, root, os.getpid())
        return handles
    except BlockingIOError:
        for handle in handles:
            handle.close()
        raise AlreadyRunning("已有该平台实例在运行，不会重复启动。") from None
    except BaseException:
        for handle in handles:
            handle.close()
        raise


@contextmanager
def _state_guard(platform):
    STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    with os.fdopen(os.open(STATE_DIR / f"{platform}-state.lock", os.O_RDWR | os.O_CREAT, 0o600), "r+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def report_state(platform, state, message, *, identity=None, expected_launch=None, preserve_terminal=False):
    path = STATE_DIR / f"{platform}.json"
    identity = identity or {"pid": os.getpid(), "started": _birth(os.getpid()), "root": str(ROOT), "platform": platform}
    identity = {"launch_id": LAUNCH_ID, **identity}
    with _state_guard(platform):
        previous = _read(path)
        if expected_launch is not None and previous.get("launch_id", "") != expected_launch:
            return
        if preserve_terminal and previous.get("state") in ("auth_required", "failed", "stopped"):
            return
        event = ""
        if state == "auth_required":
            same = all(previous.get(key) == identity[key] for key in ("pid", "started", "launch_id")) and previous.get("state") == state
            event = previous.get("auth_event", "") if same else uuid.uuid4().hex
        _write(path, {**identity, "state": state, "message": message, "auth_event": event})


def finish_platform(platform, state, message):
    previous = _read(STATE_DIR / f"{platform}.json")
    if previous.get("pid") == os.getpid() and previous.get("state") == "auth_required":
        return
    report_state(platform, state, message)


def _held(path):
    try:
        with path.open("r+") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return False
            except BlockingIOError:
                return True
    except FileNotFoundError:
        return False


class PlatformManager:
    def __init__(self, root=ROOT, config_reader=None):
        self.root = Path(root).resolve()
        self.config_reader = config_reader or (lambda: load_config(require_llm=False))
        self.mutex = threading.RLock()
        self.children = {}

    def status(self):
        with self.mutex:
            for platform, (child, identity) in list(self.children.items()):
                code = child.poll()
                if code is not None:
                    report_state(platform, "stopped" if code == 0 else "failed",
                                 "本轮任务已结束。" if code == 0 else f"进程已退出（退出码 {code}），请检查平台配置。",
                                 identity=identity, expected_launch=identity["launch_id"], preserve_terminal=True)
                    del self.children[platform]
            processes = platform_processes()
            items = []
            for platform in PLATFORMS:
                running = [p for p in processes if p["platform"] == platform]
                held = any(_held(path) for path in _paths(platform, self.root))
                record = _read(STATE_DIR / f"{platform}.json")
                active = bool(running) or held
                matches = any(p["pid"] == record.get("pid") and p["started"] == record.get("started") for p in running)
                if len(running) > 1:
                    state, message = "conflict", "检测到多个旧实例；不会再启动，请先关闭多余终端中的实例。"
                elif active:
                    state = record.get("state", "starting") if matches else "starting"
                    message = record.get("message", "平台进程启动中。") if matches else "已有实例或启动操作正在进行。"
                    if state in ("stopped", "failed"):
                        state, message = "stopping", "正在等待进程退出。"
                elif record.get("state") in ("auth_required", "failed"):
                    state, message = record["state"], record.get("message", "请检查平台配置。")
                else:
                    state, message = "stopped", "尚未运行或已结束。"
                items.append({"id": platform, "state": state, "running": active,
                              "pids": [p["pid"] for p in running], "message": message,
                              "auth_event": record.get("auth_event", "") if state == "auth_required" else "",
                              "can_start": not active, "can_stop": len(running) == 1 and state != "stopping"})
            return {"items": items}

    def start(self, platform, dry_run=True):
        if platform not in PLATFORMS:
            raise PlatformError("未知平台。")
        with self.mutex:
            row = next(item for item in self.status()["items"] if item["id"] == platform)
            if not row["can_start"]:
                return self.status()
            cfg = self.config_reader()
            if not cfg.get("llm", {}).get("api_key"):
                raise PlatformError("请先配置 WSL 项目的模型 API Key。")
            if platform == "bilibili" and not (self.root / "data/credential.json").is_file():
                raise PlatformError("B站尚未登录，请在 WSL 项目目录运行 .venv/bin/python main.py login。")
            try:
                handles = acquire_platform_locks(platform, self.root, inherit=False)
            except AlreadyRunning:
                return self.status()
            launch_id = uuid.uuid4().hex
            identity = {"pid": None, "started": None, "root": str(self.root), "platform": platform, "launch_id": launch_id}
            try:
                report_state(platform, "starting", "正在启动平台进程。", identity=identity)
                command = [sys.executable, "-u", str(self.root / "main.py"), "qq" if platform == "qq" else "watch"]
                if platform == "bilibili":
                    command.append("--once")
                    if dry_run:
                        command.append("--dry-run")
                env = dict(os.environ)
                env["SPRITE_PLATFORM_LAUNCH_ID"] = launch_id
                env["SPRITE_PLATFORM_LOCKS"] = json.dumps({"platform": platform, "root": str(self.root),
                                                           "fds": [h.fileno() for h in handles]})
                log_path = self.root / ("qq.log" if platform == "qq" else "run.log")
                with os.fdopen(os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "ab") as log:
                    child = subprocess.Popen(command, cwd=self.root, env=env, pass_fds=tuple(h.fileno() for h in handles),
                                             stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                             start_new_session=True)
                self.children[platform] = (child, {**identity, "pid": child.pid, "started": _birth(child.pid)})
            except OSError:
                report_state(platform, "failed", "平台进程启动失败，请检查项目路径和 Python 环境。",
                             identity=identity, expected_launch=launch_id)
                raise PlatformError("平台进程启动失败，请检查项目路径和 Python 环境。") from None
            finally:
                for handle in handles:
                    handle.close()
            return self.status()

    def stop(self, platform):
        if platform not in PLATFORMS:
            raise PlatformError("未知平台。")
        with self.mutex:
            row = next(item for item in self.status()["items"] if item["id"] == platform)
            if row["state"] == "stopping" or not row["running"]:
                return self.status()
            if len(row["pids"]) != 1:
                raise PlatformError("无法唯一确认平台进程，不会强制结束任何进程。")
            pid = row["pids"][0]
            original = process_identity(pid)
            try:
                fd = os.pidfd_open(pid)
            except ProcessLookupError:
                return self.status()
            try:
                if original is None or process_identity(pid) != original or original["platform"] != platform:
                    raise PlatformError("平台进程身份已变化，已取消停止操作。")
                try:
                    status = Path(f"/proc/{pid}/status").read_text()
                    ignored = next(int(line.split()[1], 16) for line in status.splitlines() if line.startswith("SigIgn:"))
                except (OSError, StopIteration, ValueError):
                    raise PlatformError("无法确认进程的信号处理状态，已取消停止操作。") from None
                if ignored & (1 << (signal.SIGINT - 1)):
                    raise PlatformError("该旧实例忽略中断信号，请通过原启动方式停止后使用新版重新启动；不会强制结束进程。")
                previous = _read(STATE_DIR / f"{platform}.json")
                identity = {**original, "launch_id": previous.get("launch_id") or uuid.uuid4().hex}
                report_state(platform, "stopping", "已请求停止，正在等待当前进程退出。", identity=identity,
                             expected_launch=previous.get("launch_id", ""))
                signal.pidfd_send_signal(fd, signal.SIGINT)
            except ProcessLookupError:
                pass
            except PermissionError:
                raise PlatformError("没有权限停止该平台进程。") from None
            finally:
                os.close(fd)
            return self.status()
