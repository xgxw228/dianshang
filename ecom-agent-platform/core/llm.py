"""LLM 客户端：OpenAI 兼容接口（DeepSeek / 硅基流动等）或 Anthropic。

- 未配置 key 时 available=False，chat() 返回 None，调用方走确定性回退；
- 网络/HTTP 失败抛 LLMError，调用方自行决定降级。
"""
from __future__ import annotations

from typing import Any

import httpx

from core.settings import Settings, get_settings


class LLMError(RuntimeError):
    """LLM 调用失败（网络、HTTP 非 200、响应结构异常）。"""


class LLMClient:
    def __init__(self, settings: Settings | None = None):
        self.settings = settings or get_settings()

    @property
    def available(self) -> bool:
        return self.settings.llm_enabled

    def chat(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        timeout: float | None = None,
    ) -> str | None:
        """发一次对话补全请求；未配置 key 返回 None（调用方回退规则实现）。"""
        if not self.available:
            return None
        s = self.settings
        timeout = timeout or s.llm_timeout_seconds
        temperature = s.llm_temperature if temperature is None else temperature
        try:
            if s.llm_provider == "anthropic":
                return self._chat_anthropic(messages, temperature, max_tokens, timeout)
            return self._chat_openai_compatible(messages, temperature, max_tokens, timeout)
        except httpx.HTTPError as exc:
            raise LLMError(f"LLM 网络错误: {type(exc).__name__}: {exc}") from exc
        except (KeyError, IndexError, ValueError) as exc:
            raise LLMError(f"LLM 响应解析失败: {exc}") from exc

    def _chat_openai_compatible(
        self, messages: list[dict[str, str]], temperature: float, max_tokens: int | None, timeout: float
    ) -> str:
        s = self.settings
        payload: dict[str, Any] = {
            "model": s.llm_model,
            "messages": messages,
            "temperature": temperature,
        }
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        resp = httpx.post(
            f"{s.llm_base_url}/chat/completions",
            headers={"Authorization": f"Bearer {s.llm_api_key}", "Content-Type": "application/json"},
            json=payload,
            timeout=timeout,
        )
        if resp.status_code != 200:
            raise LLMError(f"LLM HTTP {resp.status_code}: {resp.text[:200]}")
        data = resp.json()
        content = data["choices"][0]["message"]["content"]
        if content is None:
            raise LLMError("LLM 返回空内容")
        return str(content).strip()

    def _chat_anthropic(
        self, messages: list[dict[str, str]], temperature: float, max_tokens: int | None, timeout: float
    ) -> str:
        s = self.settings
        system_parts = [m["content"] for m in messages if m.get("role") == "system"]
        chat_messages = [m for m in messages if m.get("role") != "system"]
        payload: dict[str, Any] = {
            "model": s.llm_model,
            "max_tokens": max_tokens or 1024,
            "temperature": temperature,
            "messages": chat_messages,
        }
        if system_parts:
            payload["system"] = "\n\n".join(system_parts)
        resp = httpx.post(
            f"{s.llm_base_url}/v1/messages" if "anthropic" in s.llm_base_url else "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": s.llm_api_key,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=timeout,
        )
        if resp.status_code != 200:
            raise LLMError(f"Anthropic HTTP {resp.status_code}: {resp.text[:200]}")
        data = resp.json()
        parts = [b.get("text", "") for b in data.get("content", []) if b.get("type") == "text"]
        if not parts:
            raise LLMError("Anthropic 返回空内容")
        return "".join(parts).strip()
