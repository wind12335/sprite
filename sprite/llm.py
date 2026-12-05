"""GLM 调用：走智谱的 OpenAI 兼容 /chat/completions 接口，只依赖 requests。"""

import time

import requests


class ReplyTruncated(RuntimeError):
    """回复达到 max_tokens 被截断：内容不完整，不能使用。有字数上限的任务可把它当作"写得太长"处理。"""


class LLM:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        temperature: float = 0.8,
        thinking: bool = False,
        timeout: int = 120,
    ):
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.api_key = api_key
        self.model = model
        self.temperature = temperature
        self.thinking = thinking
        self.timeout = timeout

    def _post(self, messages: list[dict], max_tokens: int, retries: int) -> str:
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
            "max_tokens": max_tokens,
        }
        if self.thinking:
            payload["thinking"] = {"type": "enabled"}
        headers = {"Authorization": f"Bearer {self.api_key}"}
        retries = max(0, int(retries))
        last_err = "请求失败"
        for attempt in range(retries + 1):
            try:
                r = requests.post(self.url, headers=headers, json=payload, timeout=self.timeout)
            except requests.RequestException as exc:
                # 异常可能含带凭据的 URL/响应正文，不将其插入日志或上层错误。
                last_err = type(exc).__name__
            else:
                try:
                    if r.status_code in (429, 500, 502, 503, 504):
                        last_err = f"HTTP {r.status_code}"
                    elif not 200 <= r.status_code < 300:
                        raise RuntimeError(f"GLM 请求失败: HTTP {r.status_code}")
                    else:
                        try:
                            body = r.json()
                        except ValueError:
                            raise RuntimeError("GLM 返回无效 JSON") from None
                        from .logutil import track_usage

                        reported_usage = body.get("usage") if isinstance(body, dict) else None
                        if reported_usage:
                            track_usage(self.model, reported_usage)
                        choices = body.get("choices") if isinstance(body, dict) else None
                        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                            raise RuntimeError("GLM 返回无效 choices")
                        choice = choices[0]
                        finish = choice.get("finish_reason")
                        if finish == "length":
                            raise ReplyTruncated("GLM 回复被截断（length）")
                        if finish != "stop":
                            raise RuntimeError("GLM 回复未正常完成")
                        message = choice.get("message")
                        content = message.get("content") if isinstance(message, dict) else None
                        if not isinstance(content, str) or not content.strip():
                            raise RuntimeError("GLM 返回空或无效 content")
                        if not reported_usage:
                            track_usage(self.model, {})
                        # reasoning_content 永不用于用户可见回答。
                        return content.strip()
                finally:
                    r.close()
            if attempt < retries:
                time.sleep(2 * (attempt + 1))
        raise RuntimeError(f"GLM 请求失败（重试 {retries} 次后）: {last_err}")

    def chat(self, messages: list[dict], max_tokens: int = 400, retries: int = 2) -> str:
        return self._post(messages, max_tokens, retries)

    def chat_vision(self, image_urls: list[str], text: str, max_tokens: int = 500) -> str:
        """多模态调用：图片（data URL 或 https）+ 文本 → 文字输出。"""
        content: list[dict] = [{"type": "image_url", "image_url": {"url": u}} for u in image_urls]
        content.append({"type": "text", "text": text})
        return self._post([{"role": "user", "content": content}], max_tokens, retries=1)
