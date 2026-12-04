"""OneBot v11 客户端：有界事件处理，API 回执始终由接收循环即时分发。"""

import asyncio
import itertools
import json
import time
from collections import OrderedDict
from collections.abc import Callable

import websockets


class OneBotAuthError(RuntimeError):
    """握手认证被拒绝，需修复凭据后再连接；错误信息不包含连接详情。"""


class OneBotClient:
    def __init__(self, ws_url: str, on_message, access_token: str = "", *,
                 on_state: Callable[[str, str], None] | None = None,
                 max_pending: int = 64, concurrency: int = 4, dedup_size: int = 2048):
        """消息失败时不记去重；排队有界，状态回调按状态与文案去重。"""
        self.ws_url = ws_url
        self.on_message = on_message
        self.access_token = access_token
        self.on_state = on_state
        self._last_state: tuple[str, str] | None = None
        self._ws = None
        self._echo = itertools.count(1)
        self._pending: dict[str, asyncio.Future] = {}
        self.max_pending = max(1, int(max_pending))
        self.concurrency = max(1, min(int(concurrency), self.max_pending))
        self._queue = asyncio.Queue(maxsize=self.max_pending)
        self._workers: set[asyncio.Task] = set()
        self._admitted = 0
        self._inflight: set[tuple[str, str]] = set()
        self._seen = OrderedDict()
        self._dedup_size = max(1, int(dedup_size))
        self._overload_logged_at = float("-inf")

    def _report_state(self, state: str, message: str) -> None:
        current = (state, message)
        if current == self._last_state:
            return
        self._last_state = current
        if self.on_state is not None:
            try:
                self.on_state(state, message)
            except Exception:
                # 状态落盘等外围失败不能影响收消息和 API 回执，也不泄漏异常正文。
                print("OneBot 状态回调失败")

    async def run(self) -> None:
        """断线自动重连，认证失败终止；不输出连接地址、回执内容或异常正文。"""
        backoff = 3
        while True:
            connected = False
            try:
                headers = {"Authorization": f"Bearer {self.access_token}"} if self.access_token else {}
                async with websockets.connect(
                    self.ws_url, additional_headers=headers, ping_interval=20, ping_timeout=20
                ) as ws:
                    connected = True
                    backoff = 3
                    print("已连接 OneBot 实现")
                    self._report_state("running", "OneBot 通道已连接，等待 QQ 在线状态")
                    await self._recv_loop(ws)
                self._report_state("connection_error", "OneBot 通道连接失败或已断开，正在重试")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                status_code = getattr(getattr(exc, "response", None), "status_code", None)
                if status_code is None:
                    status_code = getattr(exc, "status_code", None)
                if not connected and status_code in (401, 403):
                    message = "OneBot 认证失败，请在 NapCat 管理页检查访问令牌"
                    self._report_state("auth_required", message)
                    raise OneBotAuthError(message) from None
                print(f"OneBot 连接断开（{type(exc).__name__}）")
                self._report_state("connection_error", "OneBot 通道连接失败或已断开，正在重试")
            finally:
                await self._disconnect()
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)

    async def _recv_loop(self, ws) -> None:
        self._ws = ws
        self._workers = {asyncio.create_task(self._message_worker()) for _ in range(self.concurrency)}
        try:
            async for raw in ws:
                try:
                    data = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                if not isinstance(data, dict):
                    continue
                echo = data.get("echo")
                if echo is not None:
                    fut = self._pending.pop(str(echo), None)
                    if fut is not None:
                        if not fut.done():
                            fut.set_result(data)
                        continue
                if data.get("post_type") == "message":
                    self._enqueue(data)
                elif data.get("post_type") == "meta_event" and data.get("meta_event_type") == "heartbeat":
                    status = data.get("status")
                    if isinstance(status, dict):
                        if status.get("online") is False:
                            self._report_state("connection_error", "QQ 未登录或已掉线，请在 NapCat 中登录")
                        elif status.get("online") is True:
                            self._report_state("running", "QQ 已在线，OneBot 通道已连接")
        finally:
            await self._disconnect()

    def _enqueue(self, data: dict) -> None:
        message_id = data.get("message_id")
        key = (str(data.get("self_id") or ""), str(message_id)) if message_id is not None else None
        if key is not None:
            if key in self._inflight:
                return
            if key in self._seen:
                self._seen.move_to_end(key)
                return
        if self._admitted >= self.max_pending:
            now = time.monotonic()
            if now - self._overload_logged_at >= 30:
                print("OneBot 消息队列已满，跳过新消息")
                self._overload_logged_at = now
            return  # 不记去重：之后重投仍可处理。
        self._queue.put_nowait((data, key))
        self._admitted += 1
        if key is not None:
            self._inflight.add(key)

    async def _message_worker(self) -> None:
        while True:
            data, key = await self._queue.get()
            try:
                if await self._safe_on_message(data) and key is not None:
                    self._seen[key] = None
                    self._seen.move_to_end(key)
                    while len(self._seen) > self._dedup_size:
                        self._seen.popitem(last=False)
            finally:
                if key is not None:
                    self._inflight.discard(key)
                self._admitted -= 1
                self._queue.task_done()

    async def _safe_on_message(self, data: dict) -> bool:
        try:
            return await self.on_message(data) is not False
        except Exception as exc:
            print(f"处理消息事件出错：{type(exc).__name__}")
            return False

    async def _disconnect(self) -> None:
        self._ws = None
        for fut in self._pending.values():
            if not fut.done():
                fut.cancel()
        self._pending.clear()
        workers = tuple(self._workers)
        for task in workers:
            task.cancel()
        if workers:
            await asyncio.gather(*workers, return_exceptions=True)
        self._workers.clear()
        while not self._queue.empty():
            self._queue.get_nowait()
            self._queue.task_done()
        self._inflight.clear()
        self._admitted = 0

    async def call(self, action: str, params: dict, timeout: float = 30.0) -> dict:
        ws = self._ws
        if ws is None:
            raise RuntimeError("OneBot WebSocket 未连接")
        echo = str(next(self._echo))
        fut = asyncio.get_running_loop().create_future()
        self._pending[echo] = fut
        try:
            await ws.send(json.dumps({"action": action, "params": params, "echo": echo}))
            resp = await asyncio.wait_for(fut, timeout)
            # retcode=1 只是异步受理，不算最终成功，不能据此记回复配额/历史。
            if resp.get("retcode") != 0 or resp.get("status") not in (None, "ok"):
                raise RuntimeError("OneBot API 未确认成功")
            return resp.get("data") or {}
        finally:
            self._pending.pop(echo, None)
            if not fut.done():
                fut.cancel()

    async def send_group_text(self, group_id: int, text: str, at_user: int | None = None) -> None:
        segs = []
        if at_user:
            segs.append({"type": "at", "data": {"qq": str(at_user)}})
            text = " " + text
        segs.append({"type": "text", "data": {"text": text}})
        await self.call("send_group_msg", {"group_id": group_id, "message": segs})

    async def send_private_text(self, user_id: int, text: str) -> None:
        await self.call("send_private_msg", {"user_id": user_id,
                                             "message": [{"type": "text", "data": {"text": text}}]})
