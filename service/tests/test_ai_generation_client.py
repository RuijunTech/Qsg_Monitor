"""Claude 客户端测试（httpx.MockTransport 离线）。"""

import asyncio

import httpx
import pytest

from app.ai_generation.client import AnthropicMessagesClient, GenerationError, _extract_json


def test_extract_json_plain():
    assert _extract_json('{"name": "x", "expression": "a + 1"}') == {"name": "x", "expression": "a + 1"}


def test_extract_json_tolerates_markdown():
    assert _extract_json('```json\n{"a": 1}\n```') == {"a": 1}


def test_client_parses_json_text():
    def handler(request):
        return httpx.Response(200, json={"content": [{"type": "text", "text": '{"name": "x"}'}]})

    transport = httpx.MockTransport(handler)
    client = AnthropicMessagesClient(
        api_key="k", model="m", base_url="http://x",
        http_client=httpx.AsyncClient(transport=transport),
    )
    result = asyncio.run(client.generate_json(system="s", messages=[]))
    assert result == {"name": "x"}


def test_client_maps_api_error():
    def handler(request):
        return httpx.Response(500, text="boom")

    transport = httpx.MockTransport(handler)
    client = AnthropicMessagesClient(
        api_key="k", model="m", base_url="http://x",
        http_client=httpx.AsyncClient(transport=transport),
    )
    with pytest.raises(GenerationError):
        asyncio.run(client.generate_json(system="s", messages=[]))


def test_client_empty_content_errors():
    def handler(request):
        return httpx.Response(200, json={"content": []})

    transport = httpx.MockTransport(handler)
    client = AnthropicMessagesClient(
        api_key="k", model="m", base_url="http://x",
        http_client=httpx.AsyncClient(transport=transport),
    )
    with pytest.raises(GenerationError):
        asyncio.run(client.generate_json(system="s", messages=[]))
