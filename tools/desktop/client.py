"""Blocking, loopback-only transport. Used exclusively by the Qt worker."""
import base64
import json
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

BASE_URL = "http://127.0.0.1:47615"
MAX_IMPORT = 20 * 1024 * 1024
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
PLATFORM_IDS = ("qq", "bilibili")
PLATFORM_STATES = ("stopped", "starting", "running", "auth_required", "connection_error",
                   "failed", "stopping", "conflict")


def valid_plan_id(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value) is not None


def platform_snapshot(value):
    value = value if isinstance(value, dict) else {}
    error = value.get("error") if isinstance(value.get("error"), str) else ""
    items = value.get("items")
    by_id = {item["id"]: item for item in items if isinstance(item, dict)
             and isinstance(item.get("id"), str) and item["id"] in PLATFORM_IDS} if isinstance(items, list) else {}
    result = []
    for platform_id in PLATFORM_IDS:
        item = by_id.get(platform_id, {})
        state = item.get("state") if item.get("state") in PLATFORM_STATES else ""
        pids = item.get("pids")
        result.append({"id": platform_id, "state": state, "running": bool(state) and item.get("running") is True,
            "pids": [pid for pid in pids if type(pid) is int and pid > 0] if state and isinstance(pids, list) else [],
            "message": error or (item.get("message") if isinstance(item.get("message"), str) else "")
                       or ("" if state else "未获取平台状态"),
            "auth_event": item.get("auth_event") if isinstance(item.get("auth_event"), str) else "",
            "can_start": bool(state) and item.get("can_start") is True,
            "can_stop": bool(state) and item.get("can_stop") is True})
    return {"items": result, "error": error}


class ClientError(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Never forward a bearer token, even to another loopback port.


def validate_connection(value, testing=False):
    if not isinstance(value, dict):
        raise ClientError("连接信息不是 JSON 对象")
    try:
        url = urlsplit(value.get("url", ""))
        port = url.port
    except (ValueError, TypeError):
        raise ClientError("连接地址无效") from None
    if (url.scheme != "http" or url.hostname != "127.0.0.1" or not port
            or (not testing and port != 47615) or url.path not in ("", "/")
            or url.query or url.fragment or url.username or url.password):
        raise ClientError("只允许连接本机 127.0.0.1:47615 服务")
    token = value.get("token")
    if not isinstance(token, str) or not token or len(token) > 4096 or any(c in token for c in "\r\n"):
        raise ClientError("连接令牌无效")
    return {"url": f"http://127.0.0.1:{port}", "token": token}


def decode_wsl(data):
    encoding = "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else (
        "utf-16-le" if b"\x00" in data else "utf-8-sig")
    return data.decode(encoding, errors="replace").replace("\x00", "").strip()


class Client:
    def __init__(self, data_dir, test_connection=None):
        self.data_dir = Path(data_dir)
        self.test_connection = test_connection
        self.connection = None
        self.cancelled = threading.Event()
        self.opener = build_opener(ProxyHandler({}), NoRedirect())
        self.started_process = None
        self.start_log = None

    def safe_error(self, error):
        text = str(error)
        if self.connection:
            text = text.replace(self.connection["token"], "[已隐藏]")
        return text[:800]

    def request(self, path, body=None, timeout=6):
        if self.cancelled.is_set():
            raise ClientError("正在退出")
        if not self.connection:
            raise ClientError("请先在设置中连接 WSL 后端")
        headers = {"Authorization": "Bearer " + self.connection["token"]}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = Request(self.connection["url"] + "/v1/" + path, data=data, headers=headers)
        try:
            with self.opener.open(req, timeout=timeout) as response:
                raw = response.read(8 * 1024 * 1024 + 1)
            if len(raw) > 8 * 1024 * 1024:
                raise ClientError("服务响应过大")
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise ClientError("服务响应格式错误")
            return result
        except HTTPError as error:
            try:
                message = json.loads(error.read(16384)).get("error", "请求被拒绝")
            except (ValueError, AttributeError):
                message = "请求被拒绝"
            finally:
                error.close()
            if error.code == 404 and (path == "platforms" or path.startswith("platforms/")):
                raise ClientError("HTTP 404：平台管理需要更新 WSL 后端，请更新后重新连接") from None
            raise ClientError(f"HTTP {error.code}：{message}") from None
        except (URLError, TimeoutError, OSError):
            raise ClientError("无法连接本地服务或请求超时，请检查 WSL 后重新连接") from None
        except (ValueError, UnicodeError):
            raise ClientError("服务没有返回有效 JSON") from None

    def _argv(self, distro, root):
        return ["wsl.exe", "-d", distro, "--cd", root, "--", ".venv/bin/python", "-m", "sprite.desktop"]

    def _probe(self, argv, timeout=4):
        result = subprocess.run(argv + ["--connection"], capture_output=True,
                                timeout=timeout, creationflags=NO_WINDOW, check=False)
        if result.returncode:
            raise ClientError("WSL 服务尚未就绪")
        # Connection JSON, including the token, is only ever held in memory.
        self.connection = validate_connection(json.loads(result.stdout.decode("utf-8-sig")))
        status = self.request("status", timeout=3)
        if status.get("ready") is not True:
            raise ClientError("后端尚未就绪")
        return status

    def connect(self, distro, root):
        self.connection = None
        if self.test_connection:
            self.connection = validate_connection(json.loads(Path(self.test_connection).read_text("utf-8")), True)
            status = self.request("status")
            if status.get("ready") is not True:
                raise ClientError("测试服务尚未就绪")
            return status
        if (not distro or distro.startswith("-") or len(distro) > 128
                or any(c in distro for c in "\r\n\x00")):
            raise ClientError("请输入有效的 WSL 发行版名称")
        if not root.startswith("/") or len(root) > 1024 or any(c in root for c in "\r\n\x00"):
            raise ClientError("项目路径必须是 Linux 绝对路径")
        argv = self._argv(distro, root)
        try:
            return self._probe(argv)
        except FileNotFoundError:
            raise ClientError("找不到 wsl.exe，请先安装并启用 WSL") from None
        except (ClientError, ValueError, subprocess.TimeoutExpired):
            pass
        if self.cancelled.is_set():
            raise ClientError("连接已取消")
        if not self.started_process or self.started_process.poll() is not None:
            if self.start_log:
                self.start_log.close()
            # Anonymous temporary output, never a PIPE: no blocked backend, no resource-dir writes.
            # The --connection command above is the only token-producing command and is not logged.
            self.start_log = tempfile.TemporaryFile(dir=self.data_dir, prefix="wsl-start-")
            self.started_process = subprocess.Popen(argv + ["--port", "47615"],
                stdin=subprocess.DEVNULL, stdout=self.start_log, stderr=self.start_log,
                creationflags=NO_WINDOW)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not self.cancelled.wait(0.5):
            try:
                return self._probe(argv, timeout=min(4, max(1, deadline - time.monotonic())))
            except (ClientError, ValueError, subprocess.TimeoutExpired):
                if self.started_process.poll() is not None:
                    break
        raise ClientError("WSL 服务启动失败或等待超时。请检查发行版、项目路径、.venv 和后端依赖，然后重试。")

    def load_platforms(self):
        try:
            return platform_snapshot(self.request("platforms"))
        except ClientError as error:
            return platform_snapshot({"error": self.safe_error(error)})

    def execute(self, operation, data):
        if self.cancelled.is_set():
            raise ClientError("正在退出")
        if operation == "distros":
            result = subprocess.run(["wsl.exe", "--list", "--quiet"], capture_output=True,
                                    timeout=8, creationflags=NO_WINDOW, check=False)
            if result.returncode:
                raise ClientError("无法列出 WSL 发行版，请检查 WSL 安装")
            return [line.strip() for line in decode_wsl(result.stdout).splitlines() if line.strip()]
        if operation == "connect":
            status = self.connect(data["distro"], data["projectRoot"])
            return {"status": status, "platforms": self.load_platforms()}
        if operation == "platforms":
            return self.load_platforms()
        if operation.startswith("platform:"):
            platform_id = operation.removeprefix("platform:")
            action = data.get("action")
            if platform_id not in PLATFORM_IDS or action not in ("start", "stop"):
                raise ClientError("只允许启动或停止 QQ / Bilibili")
            if data.get("confirm") is not True:
                raise ClientError("平台操作需要明确确认")
            body = {"confirm": True}
            if action == "start":
                dry_run = data.get("dry_run", True)
                if not isinstance(dry_run, bool):
                    raise ClientError("预演选项必须为布尔值")
                body["dry_run"] = dry_run
            return platform_snapshot(self.request(f"platforms/{platform_id}/{action}", body))
        if operation == "poll":
            status = self.request("status")
            if status.get("ready") is not True:
                raise ClientError("后端尚未就绪，请重新连接")
            tasks = self.request("tasks").get("tasks") or []
            present = {str(t.get("id")) for t in tasks}
            for task_id in data.get("tracking", []):
                if task_id not in present:
                    try:
                        tasks.append(self.request("tasks/" + quote(task_id, safe=""))["task"])
                    except ClientError as error:
                        if not str(error).startswith("HTTP 404"):
                            raise
                        tasks.append({"id": task_id, "status": "failed", "error": "任务已不存在，请重试"})
            return {"status": status, "tasks": tasks, "platforms": self.load_platforms()}
        if operation == "library":
            query = data.get("query", "").strip()
            documents = self.request("documents?" + urlencode({"q": query, "limit": 100}))
            hits = self.request("search?" + urlencode({"q": query})).get("hits", []) if query else []
            return {"documents": documents.get("items", []), "hits": hits}
        if operation == "chat":
            return self.request("chat", {"text": data["text"], "session_id": data["session_id"],
                                         "request_id": data["request_id"]})
        if operation == "task":
            return self.request("tasks", data)
        if operation == "pin":
            return self.request("documents/" + quote(str(data["id"]), safe="") + "/pin", {"pinned": data["pinned"]})
        if operation == "cancel":
            return self.request("tasks/" + quote(str(data["id"]), safe="") + "/cancel", {})
        if operation == "preview":
            return self.request("storage/preview")
        if operation == "retention_prepare":
            if data.get("confirm") is not True:
                raise ClientError("知识整理需要明确确认模型费用")
            topic = data.get("topic", "")
            if not isinstance(topic, str):
                raise ClientError("综述主题必须为文本")
            return self.request("storage/prepare", {"confirm": True, "topic": topic.strip() or "知识库整理"})
        if operation == "retention_cleanup":
            if data.get("confirm") is not True or data.get("reviewed") is not True:
                raise ClientError("删除需要明确确认，并先核对详细知识稿与综述")
            plan_id = data.get("plan_id")
            if not valid_plan_id(plan_id):
                raise ClientError("清理计划编号必须为 32 位小写十六进制字符")
            # Never forward caller-supplied paths, file lists, commands or other fields.
            return self.request("storage/cleanup", {"confirm": True, "reviewed": True, "plan_id": plan_id})
        if operation == "import":
            path = Path(data["path"])
            if path.suffix.lower() not in (".pdf", ".md", ".txt") or not path.is_file():
                raise ClientError("仅支持单个 PDF、MD 或 TXT 文件")
            if path.stat().st_size > MAX_IMPORT:
                raise ClientError("文件超过 20 MiB 上限")
            with path.open("rb") as file:
                content = file.read(MAX_IMPORT + 1)
            if len(content) > MAX_IMPORT:
                raise ClientError("文件超过 20 MiB 上限")
            return self.request("import", {"name": path.name,
                "content_base64": base64.b64encode(content).decode("ascii")}, timeout=15)
        raise ClientError("未知操作")

    def close(self):
        self.cancelled.set()
        # Never terminate an existing OR newly launched WSL service when the GUI exits.
        if self.start_log:
            self.start_log.close()
            self.start_log = None
