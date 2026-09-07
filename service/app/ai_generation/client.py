"""Claude Messages API 客户端（httpx 直连，可 mock）。

不依赖 Anthropic SDK；通过 `httpx.AsyncClient` 注入 MockTransport 即可在测试中完全离线。
"""

import json
import os
from typing import Protocol, runtime_checkable

import httpx


class GenerationError(Exception):
    pass


@runtime_checkable
class GenerationModelClient(Protocol):
    async def generate_json(self, *, system: str, messages: list) -> dict:
        ...


def _extract_json(text: str) -> dict:
    """从 Claude 文本中提取 JSON（容忍 Markdown 代码块）。"""
    text = text.strip()
    if text.startswith("```"):
        text = "\n".join(l for l in text.splitlines() if not l.strip().startswith("```"))
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            return json.loads(text[start : end + 1])
        raise GenerationError("Claude 未返回合法 JSON")


class AnthropicMessagesClient:
    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        base_url: str = "https://api.anthropic.com",
        timeout_s: float = 30.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self.base_url = base_url
        self.timeout_s = timeout_s
        self._http = http_client

    async def generate_json(self, *, system: str, messages: list) -> dict:
        text = await self._call(system=system, messages=messages)
        return _extract_json(text)

    async def _call(self, *, system: str, messages: list) -> str:
        url = f"{self.base_url}/v1/messages"
        payload = {
            "model": self.model,
            "system": system,
            "messages": messages,
            "max_tokens": 2000,
        }
        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }

        if self._http is not None:
            resp = await self._http.post(url, headers=headers, json=payload)
        else:
            async with httpx.AsyncClient(timeout=self.timeout_s) as client:
                resp = await client.post(url, headers=headers, json=payload)

        if resp.status_code >= 400:
            raise GenerationError(f"Claude API 错误: {resp.status_code}")
        try:
            data = resp.json()
        except Exception as e:
            raise GenerationError(f"Claude 响应非 JSON: {e}")

        content = data.get("content", [])
        text = "".join(b.get("text", "") for b in content if b.get("type") == "text")
        if not text.strip():
            raise GenerationError("Claude 返回空 content")
        return text


def default_client() -> AnthropicMessagesClient:
    """从环境变量构造默认客户端。"""
    return AnthropicMessagesClient(
        api_key=os.getenv("ANTHROPIC_API_KEY", ""),
        model=os.getenv("ANTHROPIC_MODEL", "claude-sonnet-4-6"),
        base_url=os.getenv("ANTHROPIC_BASE_URL", "https://api.anthropic.com"),
    )
