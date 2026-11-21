"""HTTP gzip 压缩配置与 SSE 行为。

看板 SSE（~60–106KB/帧、0.5s 一拍）是公网出流量的大头；这里守护三件事：

1. ``GZipMiddleware`` 必须装到 app 上，且 **不能** 继承 Starlette 默认的
   ``text/event-stream`` 排除（否则 SSE 完全不压）；
2. SSE 流必须被压缩且 **逐事件 flush**（不能攒完整响应再发，否则看板卡住）；
3. ``HTTP_GZIP=0`` 能一键关闭（线上急停）。
"""

import asyncio
import time
import zlib

from starlette.middleware.gzip import DEFAULT_EXCLUDED_CONTENT_TYPES, GZipMiddleware

from app import main as app_main


# ── 配置 ────────────────────────────────────────────────────────


def test_gzip_defaults(monkeypatch):
    monkeypatch.delenv("HTTP_GZIP", raising=False)
    monkeypatch.delenv("HTTP_GZIP_LEVEL", raising=False)
    monkeypatch.delenv("HTTP_GZIP_MIN_SIZE", raising=False)
    opts = app_main.gzip_options()
    assert opts is not None
    assert opts["compresslevel"] == 1
    assert opts["minimum_size"] == 500
    assert "text/event-stream" not in opts["exclude_content_types"]
    # 其余默认排除项保留（图片/压缩包等）
    assert "image/png" in opts["exclude_content_types"]
    assert "application/zip" in opts["exclude_content_types"]


def test_starlette_default_would_skip_sse():
    """记录这个坑：不覆盖 exclude_content_types 时 SSE 不会被压缩。"""
    assert "text/event-stream" in DEFAULT_EXCLUDED_CONTENT_TYPES


def test_gzip_disabled(monkeypatch):
    monkeypatch.setenv("HTTP_GZIP", "0")
    assert app_main.gzip_options() is None
    monkeypatch.setenv("HTTP_GZIP", "false")
    assert app_main.gzip_options() is None


def test_gzip_level_and_min_size_clamped(monkeypatch):
    monkeypatch.setenv("HTTP_GZIP_LEVEL", "99")
    monkeypatch.setenv("HTTP_GZIP_MIN_SIZE", "-1")
    opts = app_main.gzip_options()
    assert opts["compresslevel"] == 9
    assert opts["minimum_size"] == 0

    monkeypatch.setenv("HTTP_GZIP_LEVEL", "abc")
    assert app_main.gzip_options()["compresslevel"] == 1


def test_create_app_installs_gzip_with_cors_outermost(monkeypatch):
    monkeypatch.setenv("HTTP_GZIP", "1")
    app = app_main.create_app()
    names = [m.cls.__name__ for m in app.user_middleware]
    assert "GZipMiddleware" in names
    # 后 add 的在外层：CORS 必须最外层（预检不被压缩逻辑干扰）
    assert names[0] == "CORSMiddleware"
    gz = next(m for m in app.user_middleware if m.cls.__name__ == "GZipMiddleware")
    assert gz.kwargs["compresslevel"] == 1
    assert "text/event-stream" not in gz.kwargs["exclude_content_types"]


def test_create_app_without_gzip_when_disabled(monkeypatch):
    monkeypatch.setenv("HTTP_GZIP", "0")
    app = app_main.create_app()
    assert "GZipMiddleware" not in [m.cls.__name__ for m in app.user_middleware]


# ── SSE 行为（ASGI 级，不依赖真实网络）─────────────────────────


async def _collect_sse(
    middleware_kwargs: dict,
    frames: list[str],
    *,
    accept_encoding: bytes | None = b"gzip",
    delay: float = 0.05,
):
    async def sse_app(scope, receive, send):
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"text/event-stream"),
                    (b"cache-control", b"no-store"),
                ],
            }
        )
        for frame in frames:
            await send(
                {
                    "type": "http.response.body",
                    "body": frame.encode(),
                    "more_body": True,
                }
            )
            await asyncio.sleep(delay)

    app = GZipMiddleware(sse_app, **middleware_kwargs)
    headers: dict[bytes, bytes] = {}
    bodies: list[bytes] = []
    times: list[float] = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            headers.update(dict(message["headers"]))
        elif message["type"] == "http.response.body":
            bodies.append(message.get("body", b""))
            times.append(time.monotonic())

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/board/first-board-auction/stream",
        "query_string": b"",
        "headers": [(b"accept-encoding", accept_encoding)] if accept_encoding else [],
    }
    await app(scope, receive, send)
    return headers, bodies, times


def test_sse_is_gzipped_and_flushed_per_event(monkeypatch):
    monkeypatch.delenv("HTTP_GZIP", raising=False)
    frames = [
        'event: panels\r\ndata: {"n": %d, "pad": "%s"}\r\n\r\n' % (i, "x" * 4000)
        for i in range(3)
    ]
    headers, bodies, times = asyncio.run(
        _collect_sse(app_main.gzip_options(), frames)
    )

    assert headers[b"content-encoding"] == b"gzip"
    assert b"accept-encoding" in headers.get(b"vary", b"").lower()

    decoded = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(b"".join(bodies))
    text = decoded.decode()
    assert text.count("event: panels") == 3
    assert '"n": 2' in text

    # 逐事件 flush：至少 3 个线上 chunk，且首末到达有间隔（不是攒完再发）
    assert len(bodies) >= 3
    assert times[-1] - times[0] >= 0.05
    assert sum(map(len, bodies)) < sum(len(f.encode()) for f in frames)


def test_sse_is_identity_without_accept_encoding(monkeypatch):
    monkeypatch.delenv("HTTP_GZIP", raising=False)
    frames = ["event: panels\r\ndata: {}\r\n\r\n"]
    headers, bodies, _ = asyncio.run(
        _collect_sse(app_main.gzip_options(), frames, accept_encoding=None)
    )
    assert b"content-encoding" not in headers
    assert b"".join(bodies).decode() == frames[0]
