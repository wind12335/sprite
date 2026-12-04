"""智谱娘 QQ 适配层：把 sprite 的人设/知识库/限流大脑接到 OneBot 消息上。

与 B 站侧完全隔离：独立数据文件（qq_sessions.json）、独立配额、独立进程锁，
不触碰 credential / memory / comment_history。
"""

import asyncio
import json
import os
import random
import re
import tempfile
import time
from pathlib import Path

from ..config import DATA_DIR
from ..flow.websearch import clean_query, format_results, looks_like_question, search_web
from ..mind.guard import (
    detect_injection, frame_data, frame_owner, frame_user, guard_output,
    sanitize_user_text,
)
from ..llm import LLM

SESSION_FILE = DATA_DIR / "qq_sessions.json"

QQ_SYSTEM_SUFFIX = """
场景：QQ群/私聊。像群友说话：一两句，口语化，可用少量颜文字，禁列表标题。技术问题优先依据「知识库参考」回答，不确定就直说。"""

_CQ_AT = re.compile(r"\[CQ:at,qq=(\d+)[^\]]*\]")
_CQ_ANY = re.compile(r"\[CQ:[^\]]+\]")
_CQ_IMG_URL = re.compile(r"\[CQ:image,[^\]]*url=([^,\]]+)[^\]]*\]")

VISION_PROMPT = """你是图片解读助手。根据用户的问题解读图片：
- 报错/日志截图：完整转写关键错误信息（报错正文、文件名、行号），给出初步诊断方向
- 代码/文档截图：转写关键内容
- 其他图片：客观描述关键信息
输出纯文本，≤200字，信息优先。用户的问题：{question}"""


def extract_message(message) -> tuple[str, list[str], list[str], int | None]:
    """OneBot message → (纯文本, 被@的qq号列表, 图片URL列表, 引用回复的目标消息id)。"""
    ats: list[str] = []
    images: list[str] = []
    reply_id: int | None = None
    if isinstance(message, list):
        parts = []
        for seg in message:
            if not isinstance(seg, dict):
                continue
            if seg.get("type") == "text":
                parts.append(seg.get("data", {}).get("text", ""))
            elif seg.get("type") == "at":
                ats.append(str(seg.get("data", {}).get("qq", "")))
            elif seg.get("type") == "image":
                u = (seg.get("data") or {}).get("url") or ""
                if u:
                    images.append(u)
            elif seg.get("type") == "reply":
                try:
                    reply_id = int((seg.get("data") or {}).get("id"))
                except (TypeError, ValueError):
                    pass
        return "".join(parts).strip(), [a for a in ats if a], images, reply_id
    raw = str(message or "")
    ats = _CQ_AT.findall(raw)
    images = _CQ_IMG_URL.findall(raw)
    m = re.search(r"\[CQ:reply,id=(-?\d+)\]", raw)
    reply_id = int(m.group(1)) if m else None
    return _CQ_ANY.sub("", raw).strip(), ats, [u for u in images if u], reply_id


# 兼容旧调用（仅取文本和@）
def extract_text_and_ats(message) -> tuple[str, list[str]]:
    text, ats, _, _ = extract_message(message)
    return text, ats


def to_data_url(url: str, max_bytes: int = 8 * 1024 * 1024) -> str:
    """只下载可信 QQ HTTPS 图床；逐跳检查地址，限制解压后的流式字节数。"""
    import base64
    import ipaddress
    import socket
    from urllib.parse import urljoin, urlsplit

    import requests

    if max_bytes <= 0:
        raise ValueError("图片大小限制无效")
    roots = ("qpic.cn", "qq.com", "qq.com.cn", "qlogo.cn")

    def validate(target):
        try:
            parts = urlsplit(target)
            host = (parts.hostname or "").lower()
            if (parts.scheme != "https" or parts.username is not None
                    or parts.password is not None or parts.port not in (None, 443)
                    or not any(host == root or host.endswith("." + root) for root in roots)):
                raise ValueError("不可信的图片地址")
            addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
            if not addresses:
                raise ValueError("图片域名无有效地址")
            for item in addresses:
                ip = ipaddress.ip_address(item[4][0])
                if not ip.is_global or ip.is_multicast or ip.is_reserved:
                    raise ValueError("图片地址必须是公网地址")
        except (OSError, ValueError):
            raise ValueError("图片地址未通过安全检查") from None

    # 不使用环境代理，防止代理绕过本地 DNS 地址检查。
    with requests.Session() as session:
        session.trust_env = False
        for hop in range(4):
            validate(url)
            with session.get(url, timeout=20, stream=True, allow_redirects=False,
                             headers={"User-Agent": "Mozilla/5.0"}) as response:
                if response.status_code in (301, 302, 303, 307, 308):
                    location = response.headers.get("location")
                    if not location or hop == 3:
                        raise ValueError("图片重定向过多或缺少目标")
                    url = urljoin(url, location)
                    continue
                response.raise_for_status()
                length = response.headers.get("content-length")
                if length is not None and (int(length) < 0 or int(length) > max_bytes):
                    raise ValueError("图片过大或长度无效")
                data = bytearray()
                for chunk in response.iter_content(chunk_size=64 * 1024):
                    if len(data) + len(chunk) > max_bytes:
                        raise ValueError("图片过大")
                    data.extend(chunk)
                if data.startswith(b"\x89PNG\r\n\x1a\n"):
                    mime = "image/png"
                elif data.startswith(b"\xff\xd8\xff"):
                    mime = "image/jpeg"
                elif data[:6] in (b"GIF87a", b"GIF89a"):
                    mime = "image/gif"
                elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
                    mime = "image/webp"
                else:
                    raise ValueError("不是支持的图片格式")
                declared = response.headers.get("content-type", "").split(";")[0].strip().lower()
                if declared == "image/jpg":
                    declared = "image/jpeg"
                if declared != mime:
                    raise ValueError("图片 MIME 与内容不符")
                return f"data:{mime};base64," + base64.b64encode(data).decode("ascii")
    raise ValueError("图片下载失败")


class QqStore:
    """会话历史 + 冷却 + 日配额，独立于 B 站侧的 memory.json。"""

    def __init__(self, path: Path = SESSION_FILE, rounds: int = 12):
        self.path = path
        self.rounds = max(0, int(rounds))
        d = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        today = time.strftime("%Y-%m-%d")
        if d.get("counters", {}).get("date") != today:
            d["counters"] = {"date": today, "replies": 0}
        self.sessions: dict = d.get("sessions", {})
        self.cooldowns: dict = d.get("cooldowns", {})
        self.counters: dict = d.get("counters", {"date": today, "replies": 0})
        # 闭嘴：按会话粒度；"*"=全局。兼容旧版布尔 muted
        self.mutes: dict = d.get("mutes") or ({"*": True} if d.get("muted") else {})
        self._d = d

    def save(self) -> None:
        self._d = {
            "sessions": self.sessions,
            "cooldowns": self.cooldowns,
            "counters": self.counters,
            "mutes": self.mutes,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent,
                                             prefix=self.path.name + ".", suffix=".tmp",
                                             delete=False) as f:
                tmp = Path(f.name)
                json.dump(self._d, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)

    def is_muted(self, chat_key: str) -> bool:
        return bool(self.mutes.get("*") or self.mutes.get(chat_key))

    def set_mute(self, chat_key: str, flag: bool) -> None:
        if flag:
            self.mutes[chat_key] = True
        else:
            self.mutes.pop(chat_key, None)
        self.save()

    def clear_all_mutes(self) -> int:
        n = len(self.mutes)
        self.mutes = {}
        self.save()
        return n

    # ---------- 配额/冷却 ----------

    def _refresh_date(self) -> None:
        today = time.strftime("%Y-%m-%d")
        if self.counters.get("date") != today:
            self.counters = {"date": today, "replies": 0}

    def quota_ok(self, limit: int) -> bool:
        self._refresh_date()
        return self.counters.get("replies", 0) < limit

    def bump(self) -> None:
        self._refresh_date()
        self.counters["replies"] = self.counters.get("replies", 0) + 1
        self.save()

    def cooldown_ok(self, chat_key: str, seconds: int) -> bool:
        return time.time() - self.cooldowns.get(chat_key, 0) >= seconds

    def touch(self, chat_key: str) -> None:
        self.cooldowns[chat_key] = time.time()
        self.save()

    # ---------- 会话 ----------

    def history(self, chat_key: str) -> list[dict]:
        return self.sessions.get(chat_key, [])[-(self.rounds * 2):] if self.rounds else []

    def append(self, chat_key: str, role: str, content: str) -> None:
        sess = self.sessions.setdefault(chat_key, [])
        sess.append({"role": role, "content": content, "ts": int(time.time())})
        self.sessions[chat_key] = sess[-(self.rounds * 2):] if self.rounds else []
        self.save()

    def reset(self, chat_key: str) -> None:
        self.sessions.pop(chat_key, None)
        self.save()


class QqAgent:
    """消息事件 → 是否回应 / 生成回复 / 发送。"""

    def __init__(self, client, llm: LLM, persona: dict, qq_cfg: dict, kb=None, store: QqStore | None = None,
                 vision_llm: LLM | None = None, screen_llm=None):
        self.client = client
        self.llm = llm
        self.persona = persona
        self.screen_llm = screen_llm  # flash路由器（工具决策），None=主模型兼任
        self.cfg = qq_cfg
        self.kb = kb
        self.store = store if store is not None else QqStore(rounds=int(qq_cfg.get("session_rounds", 12)))
        # 固定分片锁：同会话串行，陌生会话再多也不会增长锁表。
        self._chat_locks = tuple(asyncio.Lock() for _ in range(64))
        self._reserved_replies = 0  # 跨会话占位，防止并发透支日配额
        self.vision_llm = vision_llm  # glm-4.6v：看图转写，主脑仍是 llm
        self.self_id = ""  # 从事件里学自己的QQ号
        self.owner = str(qq_cfg.get("owner_qq") or "")  # 主人QQ：人设认知 + 私聊免冷却
        self._bot_nick = ""  # 自己的QQ昵称（首条群消息时缓存，触发判定用）

    # ---------- 事件入口 ----------

    async def on_message(self, ev: dict) -> None:
        if ev.get("post_type") != "message" or ev.get("message_type") not in ("group", "private"):
            return
        user_id = str(ev.get("user_id") or "")
        self.self_id = str(ev.get("self_id") or self.self_id)
        if not user_id or user_id == self.self_id:
            return
        is_group = ev["message_type"] == "group"
        chat_key = f"g{ev.get('group_id')}" if is_group else f"u{user_id}"
        async with self._chat_locks[hash(chat_key) % len(self._chat_locks)]:
            await self._handle_message(ev, chat_key, user_id, is_group)

    async def _handle_message(self, ev, chat_key, user_id, is_group) -> None:
        # 会话准入先于任何发送和主人命令的副作用。
        if is_group:
            if not self._group_allowed(int(ev.get("group_id"))):
                return
        elif not self.cfg.get("reply_private", True):
            return
        text, ats, images, reply_id = extract_message(ev.get("message"))
        if not text and not images and reply_id is None:
            return
        text = sanitize_user_text(text)
        sender = ev.get("sender") or {}
        uname = sanitize_user_text(str(sender.get("card") or sender.get("nickname") or user_id))[:80]
        is_owner = bool(self.owner) and user_id == self.owner
        speaker = f"{'主人' if is_owner else uname}（QQ {user_id}）"

        # 管理命令免触发/冷却/配额，但不能绕过会话准入。
        if is_owner and text.startswith(("/", "／")):
            cmd_reply = self._owner_command(text.lstrip("／/ ").strip(), chat_key)
            if cmd_reply is not None:
                await self._send_text(ev, user_id, guard_output(cmd_reply, self.persona.get("name", "智谱娘")))
                return
        if self.store.is_muted(chat_key) and not is_owner:
            return

        quote_note, reply_her, quoted_images = "", False, []
        if reply_id is not None:
            try:
                src = await self.client.call("get_msg", {"message_id": reply_id})
                s_sender = src.get("sender") or {}
                reply_her = str(s_sender.get("user_id") or "") == self.self_id
                s_name = "你自己" if reply_her else (s_sender.get("card") or s_sender.get("nickname") or "某人")
                s_text, _, quoted_images, _ = extract_message(src.get("message"))
                s_text = sanitize_user_text(s_text + (" [图]" if quoted_images else ""))
                if s_text:
                    quote_note = f"[引用{s_name}的话：{s_text[:120]}]"
            except Exception:
                pass
        if quoted_images:
            images = quoted_images  # 明确引用优先，不混入无关的最近群图。

        if is_group:
            if not self._bot_nick and self.self_id:
                try:
                    info = await self.client.call("get_login_info", {})
                    self._bot_nick = info.get("nickname") or ""
                except Exception:
                    pass
            hit_at = self.self_id in ats or bool(self._bot_nick and f"@{self._bot_nick}" in text)
            interject = random.random() < float(self.cfg.get("random_interject_rate", 0) or 0)
            img_trigger = bool(images) and (
                is_owner or int(ev["group_id"]) in (self.cfg.get("image_trigger_groups") or []) or reply_her)
            if not (hit_at or self._keyword_hit(text) or interject or img_trigger or reply_her):
                self.store.append(chat_key, "user", f"{speaker}: {text or '[图片]'}")
                return
            clean = self._strip_trigger(text) if text else ""
        else:
            clean = text

        # 检查与发送后的 touch 同处会话锁；全局配额用占位避免跨会话竞争。
        limit = int(self.cfg.get("daily_reply_limit", 300))
        if not self.store.quota_ok(limit - self._reserved_replies):
            return
        if not is_owner and not self.store.cooldown_ok(chat_key, int(self.cfg.get("cooldown_seconds", 20))):
            return
        self._reserved_replies += 1
        try:
            reply, image_note = None, ""
            if not is_owner and detect_injection(text):
                from ..mind.guard import DEFLECTIONS
                reply = random.choice(DEFLECTIONS)
            gcfg = self.cfg.get("gossip") or {}
            gk = gcfg.get("keywords") or ["吃瓜", "八卦", "花边"]
            if reply is None and gcfg.get("enabled", True) and (
                    text.startswith(("/瓜", "／瓜")) or any(k in text for k in gk)):
                reply = await self._gossip_reply()
            clean = clean[:600]
            if not reply:
                # 仅明确看图且无引用时回捞同一发送者的图片；普通追问不碰群图。
                if not images and is_group and reply_id is None and self._image_intent(clean):
                    recent = await self._find_recent_group_image(int(ev["group_id"]), user_id=user_id)
                    if recent:
                        images = [recent]
                if images and self.vision_llm:
                    try:
                        data_urls = await asyncio.to_thread(lambda: [to_data_url(u) for u in images[:2]])
                        desc = await asyncio.to_thread(
                            self.vision_llm.chat_vision, data_urls,
                            VISION_PROMPT.format(question=clean or "用户发来一张图片，没有附加问题"))
                        image_note = f"[图片内容：{desc}]"
                    except Exception as exc:
                        image_note = "[图片（读取失败）]"
                        print(f"  [视觉] 图片处理失败：{type(exc).__name__}")
                elif images:
                    image_note = "[图片]"
                reply = await self._generate(chat_key, clean or "看看这条", is_owner,
                                             image_note, quote_note, uname=uname, user_id=user_id)
            if not isinstance(reply, str) or not reply.strip():
                raise ValueError("回复内容为空或无效")
            reply = guard_output(reply.strip(), self.persona.get("name", "智谱娘"))
            max_chars = max(1, int(self.cfg.get("max_reply_chars", 200)))
            if len(reply) > max_chars:
                reply = reply[:max_chars - 1] + "…"
            await self._send_text(ev, user_id, reply)
            # 只有平台确认发送成功，才写入成功历史/冷却/配额。异常交给 OneBot，允许重投。
            self.store.append(chat_key, "user", f"{speaker}: {' '.join(x for x in (image_note, quote_note, clean) if x)}")
            self.store.append(chat_key, "assistant", reply)
            self.store.touch(chat_key)
            self.store.bump()
        finally:
            self._reserved_replies -= 1

    async def _send_text(self, ev, user_id, text) -> None:
        if ev["message_type"] == "group":
            await self.client.send_group_text(int(ev["group_id"]), text, at_user=int(user_id))
        else:
            await self.client.send_private_text(int(user_id), text)

    @staticmethod
    def _image_intent(text: str) -> bool:
        return bool(re.search(r"看.{0,6}(图|截图|照片)|这[张个幅]?.{0,3}(图|截图|照片)|图[里中上]|识别.{0,4}(图|照片)", text))

    # ---------- 内部 ----------

    # ---------- 主人口令 ----------

    async def _gossip_reply(self) -> str | None:
        """抓真实圈内资讯（HN/Reddit/HF博客）→ 人设口吻播报。素材走TTL缓存。"""
        import asyncio
        import time as _t

        from ..flow.gossip import BROADCAST_PROMPT, build_gossip

        if _t.time() - getattr(self, "_gossip_ts", 0) < 60:
            return getattr(self, "_gossip_text", None)
        gcfg = self.cfg.get("gossip") or {}
        try:
            raw = await asyncio.to_thread(
                build_gossip, None, gcfg.get("subreddit", "MachineLearning"),
                6, gcfg.get("cache_minutes", 30))
        except Exception:
            return "瓜田网络打不通，晚点再来～"
        if not raw:
            self._gossip_text = "今天暂时没抓到圈内的新鲜瓜，晚点再试～"
            self._gossip_ts = _t.time()
            return self._gossip_text
        out = await asyncio.to_thread(
            self.llm.chat,
            [{"role": "system", "content": self.persona.get("system_prompt", "")},
             {"role": "user", "content": BROADCAST_PROMPT + frame_data("是刚抓取的圈内资讯素材", raw)}],
            700,
        )
        self._gossip_text, self._gossip_ts = out.strip(), _t.time()
        return self._gossip_text

    def _owner_command(self, cmd: str, chat_key: str) -> str | None:
        """仅主人：/状态 /token /闭嘴 /回来 /全局闭嘴 /全局回来 /重置记忆 /帮助。"""
        head = cmd.split()[0] if cmd else ""
        if head == "帮助":
            return ("口令：/状态 /token /搜 关键词（联网搜索） /闭嘴（本会话） /回来 /全局闭嘴 /全局回来 "
                    "/重置记忆（清空当前会话上下文）")
        if head == "状态":
            import subprocess

            watch = subprocess.run(["pgrep", "-f", "main.py watch"], capture_output=True)
            kb_n = self.kb.size() if self.kb else 0
            nap = "已连接" if (self.client and self.client._ws) else "未连接"
            mutes = "全局闭嘴中" if self.store.mutes.get("*") else f"{len(self.store.mutes)}个会话闭嘴中"
            return (f"📊 sprite 状态\nB站watch：{'运行中' if watch.returncode == 0 else '未运行'}\n"
                    f"QQ适配器：运行中\nNapCat：{nap}\n"
                    f"知识库：{kb_n} 块\n回复模式：{'闭嘴中' if self.store.mutes else '正常'}（{mutes}）")
        if head == "搜":
            kw = cmd.split(maxsplit=1)[1].strip() if " " in cmd else ""
            if not kw:
                return "用法：/搜 关键词"
            items = search_web(kw, 5)
            return "🔍 " + kw + "\n" + (format_results(items)[:1200] if items else "没搜到（换个词试试）")
        if head == "token":
            from ..logutil import usage_summary

            return usage_summary()
        if head == "全局闭嘴":
            self.store.set_mute("*", True)
            return "好捏，全局闭嘴了（你的消息还是会回）。/全局回来 解除～"
        if head == "全局回来":
            n = self.store.clear_all_mutes()
            return f"全部恢复啦捏(=ﾟωﾟ)=（清了{n}条闭嘴标记）"
        if head == "闭嘴":
            self.store.set_mute(chat_key, True)
            where = "这个群" if chat_key.startswith("g") else "这个私聊"
            return f"好捏，{where}我先闭嘴了（别处照常，主人的消息也回）。/回来 解除～"
        if head == "回来":
            self.store.set_mute(chat_key, False)
            return "我回来啦捏(=ﾟωﾟ)="
        if head == "重置记忆":
            self.store.reset(chat_key)
            return "这段会话的上下文已清空捏（知识库还在，只是忘了刚才聊了啥）"
        return None  # 不是口令，走正常对话

    async def _find_recent_group_image(self, group_id: int, lookback: int = 12, within_min: int = 10,
                                       user_id: str | None = None) -> str | None:
        """只回看当前发送者在 within_min 分钟内的图片，不读取其他群友的图。"""
        if not user_id:
            return None
        try:
            hist = await self.client.call(
                "get_group_msg_history", {"group_id": group_id, "count": lookback}
            )
        except Exception:
            return None
        msgs = (hist.get("messages") or []) if isinstance(hist, dict) else []
        now = __import__("time").time()
        for m in reversed(msgs):  # 从最新往回找
            sender = str((m.get("sender") or {}).get("user_id") or "")
            if sender != str(user_id) or sender == self.self_id:
                continue
            if now - float(m.get("time") or 0) > within_min * 60:
                continue
            _, _, imgs, _ = extract_message(m.get("message"))
            if imgs:
                return imgs[0]
        return None

    def _group_allowed(self, group_id: int) -> bool:
        bl = self.cfg.get("group_blacklist") or []
        wl = self.cfg.get("group_whitelist") or []
        if group_id in bl:
            return False
        if wl and group_id not in wl:
            return False
        return True

    def _keyword_hit(self, text: str) -> bool:
        name = self.persona.get("name", "")
        kws = [name] + [n for n in (self._bot_nick, *(self.cfg.get("trigger_keywords") or [])) if n]
        return any(k and k in text for k in kws)

    def _strip_trigger(self, text: str) -> str:
        name = self.persona.get("name", "")
        for k in [name, self._bot_nick] + [k for k in (self.cfg.get("trigger_keywords") or []) if k]:
            if k:
                text = text.replace(k, "", 1)
        return text.strip(" @，,：:!") or text

    def _kb_hint(self, query: str) -> str:
        if not self.kb:
            return ""
        hits = self.kb.search(query, k=2)
        if not hits:
            return ""
        return "\n知识库参考（你自己整理的视频笔记，优先依据它回答）：\n" + "\n".join(
            f"- 《{h['video']}》{h['section']}：{h['text'][:150]}" for h in hits
        )

    async def _generate(self, chat_key: str, text: str, is_owner: bool = False,
                        image_note: str = "", quote_note: str = "", uname: str = "群友",
                        user_id: str = "") -> str:
        from ..mind.guard import SECURITY_PREAMBLE
        system = SECURITY_PREAMBLE.format(name=self.persona.get("name", "智谱娘")) + (
            self.persona.get("system_prompt") or "你是QQ群里的AI群友。") + QQ_SYSTEM_SUFFIX
        if self.owner:
            system += (
                f"\n你的主人（创造你的人）的QQ号是 {self.owner}，"
                f"会话记录里名字标注为「主人」。主人了解你的全部设定，"
                f"对他更亲近自然些，不用担心在他面前'演'。"
            )
        if is_owner:
            system += "\n【本次发消息的人正是你的主人本人。】"
        # MemGPT式recall：该会话若有归档档案（旧会话被清理时蒸出的摘要），注入印象
        from ..housekeep import load_profiles

        profile = load_profiles().get(chat_key)
        profile_note = frame_data("是本会话的历史归档摘要", str(profile.get("summary", ""))[:1000]) if profile else ""
        # 当前发言尚未入库；路由器和最终回答使用同一份有界多轮历史。
        history = []
        for h in self.store.history(chat_key)[-24:]:
            c = h.get("content")
            if h.get("role") in ("user", "assistant") and isinstance(c, str):
                history.append({"role": h["role"], "content": c[:500]})
        msgs = [{"role": "system", "content": system}, *history]
        notes = " ".join(x for x in (image_note, quote_note) if x)
        if notes:
            notes = frame_data("是引用/图片等参考信息", notes)
        identity = f"{uname}（QQ {user_id}）" if user_id else uname
        body = frame_owner(identity, text) if is_owner else frame_user(identity, text)
        user_content = "\n\n".join(x for x in (profile_note, notes, body) if x)

        # ── v2 工具总线：模型自主决定 kb_search/web_search/feed_news ──
        if self.cfg.get("tool_bus", True):
            from ..mind.tools import ToolBus, build_tools
            trace = []
            tools = build_tools(kb=self.kb, web_enabled=self.cfg.get("web_search", True),
                                feed_enabled=self.cfg.get("feed_enabled", True),
                                permissions=self.cfg.get("tool_permissions"))
            bus = ToolBus(self.llm, tools, int(self.cfg.get("tool_max_iters", 3)),
                          router_llm=getattr(self, "screen_llm", None))
            out = await asyncio.to_thread(bus.run, system, user_content, 600, trace, history=history)
            for name, _q, _r in trace:
                print(f"  [工具] {name}")
            out = guard_output(out, self.persona.get("name", "智谱娘"))
            limit = max(1, int(self.cfg.get("max_reply_chars", 200)))
            return out if len(out) <= limit else out[: limit - 1] + "…"

        kb_raw = self._kb_hint(text)
        kb = frame_data("是从本地知识库检索到的笔记片段", kb_raw) if kb_raw else ""
        web = ""
        if self.cfg.get("web_search", True) and looks_like_question(text):
            import asyncio as _aio
            try:
                items = await _aio.to_thread(search_web, clean_query(text), 5)
                if items:
                    web = frame_data(
                        "是联网搜索结果（自动搜索补充）。知识库内容若与问题无关就忽略它，"
                        "优先依据搜索结果回答并注明来源链接；两边都无关就直说不知道",
                        format_results(items))
                    print(f"  [联网] 搜索「{clean_query(text)[:24]}」命中{len(items)}条")
            except Exception as e:
                print(f"  [联网] 搜索失败: {e}")
        msgs.append({"role": "user", "content": "\n\n".join(x for x in (kb, web, user_content) if x)})
        # 同步 requests 会卡死事件循环（收不了新消息），必须放线程池跑
        out = await asyncio.to_thread(self.llm.chat, msgs, 300)
        out = guard_output(out, self.persona.get("name", "智谱娘"))
        limit = max(1, int(self.cfg.get("max_reply_chars", 200)))
        return out if len(out) <= limit else out[: limit - 1] + "…"
