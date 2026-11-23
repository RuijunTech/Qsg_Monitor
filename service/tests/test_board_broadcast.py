"""看板 SSE 广播：merge 语义 + 单生产者广播 / 帧去重 / 新订阅补帧 / 端点事件格式。"""

import asyncio
import json
import sys

import pytest

from app.board import broadcast


class FakeBuilds:
    """按调用次序返回预设帧；耗尽后停在最后一帧。"""

    def __init__(self, frames: list[dict]) -> None:
        self.frames = frames
        self.calls = 0

    def __call__(self) -> dict:
        idx = min(self.calls, len(self.frames) - 1)
        self.calls += 1
        return self.frames[idx]


async def _next_frame(queue: asyncio.Queue[str], timeout: float = 2.0) -> dict:
    return json.loads(await asyncio.wait_for(queue.get(), timeout))


# ── merge（自旧 GET 端点平移的语义） ───────────────────────────────────────


def test_merge_prefers_the_version_with_rows():
    base = {
        "date": "20260915",
        "groups": [
            {
                "id": "first",
                "tables": [
                    {"id": "first_board_auction", "rows": []},
                    {"id": "first_board_intraday", "rows": [{"code": "000001"}]},
                ],
            }
        ],
    }
    other = {
        "date": "20260915",
        "groups": [
            {
                "id": "first",
                "tables": [
                    {"id": "first_board_auction", "rows": [{"code": "000002"}]},
                    {"id": "first_board_intraday", "rows": []},
                ],
            }
        ],
    }
    merged = broadcast._merge_panels("20260915", [base, other])
    tables = merged["groups"][0]["tables"]
    assert tables[0]["rows"][0]["code"] == "000002"
    assert tables[1]["rows"][0]["code"] == "000001"
    assert merged["date"] == "20260915"


# ── 广播循环 ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_broadcast_pushes_new_frames_and_dedupes(monkeypatch):
    from app.board import state as board_state

    builds = FakeBuilds(
        [
            {"date": "20260915", "seq": 1},
            {"date": "20260915", "seq": 1},  # 与上一帧相同：不应推送
            {"date": "20260915", "seq": 2},
        ]
    )

    def build_and_bump() -> dict:
        # 帧重建由代次门闩决定：每拍构建都代表写入侧推进了一次代次
        # （真实链路由 shm 快照写入 / tick_cache 推进触发）。
        board_state.bump()
        return builds()

    monkeypatch.setattr(broadcast, "build_panels", build_and_bump)

    bc = broadcast.BoardBroadcaster(interval=0.01)
    await bc.start()
    try:
        q1 = bc.subscribe()
        assert await _next_frame(q1) == {"date": "20260915", "seq": 1}
        # 第 2 拍被去重跳过，下一个到达的必然是 seq=2
        assert await _next_frame(q1) == {"date": "20260915", "seq": 2}

        # 新订阅：立即补发最近一帧，不必等下一拍
        q2 = bc.subscribe()
        assert await _next_frame(q2) == {"date": "20260915", "seq": 2}
    finally:
        await bc.stop()
    assert builds.calls >= 2


@pytest.mark.asyncio
async def test_broadcast_survives_build_errors(monkeypatch):
    calls = {"n": 0}

    def flaky() -> dict:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("db gone")
        return {"date": "20260915", "ok": True}

    monkeypatch.setattr(broadcast, "build_panels", flaky)

    bc = broadcast.BoardBroadcaster(interval=0.01)
    await bc.start()
    try:
        q = bc.subscribe()
        assert await _next_frame(q) == {"date": "20260915", "ok": True}
    finally:
        await bc.stop()


@pytest.mark.asyncio
async def test_warmup_builds_once_then_skips_without_subscribers(monkeypatch):
    """刚启动无条件构建一帧（预热冷缓存 + 填 latest），之后无订阅者则不再构建。"""
    builds = FakeBuilds([{"date": "20260915"}])
    monkeypatch.setattr(broadcast, "build_panels", builds)

    bc = broadcast.BoardBroadcaster(interval=0.01)
    await bc.start()
    try:
        await asyncio.sleep(0.05)  # 足够跑过多拍
        assert builds.calls == 1  # 仅预热那一拍

        # 有订阅者后又恢复构建
        q = bc.subscribe()
        assert await _next_frame(q) == {"date": "20260915"}  # 立即补发预热帧
    finally:
        await bc.stop()


# ── HTTP 端点 ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_stream_endpoint_emits_panels_event(monkeypatch):
    """端到端：路由 → broadcaster → SSE 事件格式（event: panels + data JSON）。

    httpx ASGITransport 会整包缓冲响应体，对无限流会直接挂住（见 test_sse_endpoint.py
    的同类注释），故用原生 ASGI driver + 手动收帧 + 超时兑底。
    """
    import time

    from fastapi import FastAPI

    import app.board.router  # noqa: F401  确保模块已加载（app.board.__init__ 重导出了同名对象）
    from app.board import router as board_routes

    bc = broadcast.BoardBroadcaster(interval=0.01)
    monkeypatch.setattr(broadcast, "build_panels", lambda: {"date": "20260915", "groups": []})
    monkeypatch.setattr(sys.modules["app.board.router"], "broadcaster", bc)

    app = FastAPI()
    app.include_router(board_routes)

    chunks: list[bytes] = []

    async def send(message) -> None:
        if message["type"] == "http.response.start":
            assert message["status"] == 200
            headers = {k.decode().lower(): v.decode() for k, v in message.get("headers", [])}
            assert headers["content-type"].startswith("text/event-stream")
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))

    async def receive() -> dict:
        # sse-starlette 会并发 await receive() 监听断连：必须真阻塞
        # （立即返回会造成忙循环饿死事件循环），只在“客户端断开”时返回。
        await disconnected.wait()
        return {"type": "http.disconnect"}

    disconnected = asyncio.Event()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/board/first-board-auction/stream",
        "raw_path": b"/board/first-board-auction/stream",
        "query_string": b"",
        "headers": [(b"host", b"test")],
        "server": ("test", 80),
        "client": ("testclient", 12345),
        "root_path": "",
    }

    await bc.start()
    app_task = asyncio.create_task(app(scope, receive, send))
    try:
        blob = b""
        deadline = time.monotonic() + 3
        while b"data:" not in blob and time.monotonic() < deadline:
            blob = b"".join(chunks)
            await asyncio.sleep(0.01)
        assert b"event: panels" in blob, f"未收到 panels 事件: {blob[:200]!r}"
        data_line = next(line for line in blob.decode().splitlines() if line.startswith("data:"))
        assert json.loads(data_line[len("data:") :].strip()) == {"date": "20260915", "groups": []}
    finally:
        app_task.cancel()
        await asyncio.gather(app_task, return_exceptions=True)
        await bc.stop()


def test_old_polling_endpoint_removed():
    """决策：旧 2s AJAX 轮询端点删除，取数只能走 SSE 流。"""
    from app.board.router import router as board_routes

    paths = {route.path for route in board_routes.routes}
    assert "/board/first-board-auction" not in paths
    assert "/board/first-board-auction/stream" in paths


# ── tick_cache 推进也要推进代次（回放里 Rust 先跑完的场景） ─────────────


def test_bump_for_tick_cache_only_on_change(monkeypatch):
    """tick_cache 时间不变→不推进；变化→推进；空值→不推进。"""
    from app.board import state as board_state

    monkeypatch.setattr(board_state, "_last_cache_time", "")
    base = board_state.generation()

    assert board_state.bump_for_tick_cache("") is False
    assert board_state.generation() == base

    assert board_state.bump_for_tick_cache("10:00:00") is True
    assert board_state.generation() == base + 1

    assert board_state.bump_for_tick_cache("10:00:00") is False
    assert board_state.generation() == base + 1

    assert board_state.bump_for_tick_cache("10:01:00") is True
    assert board_state.generation() == base + 2


@pytest.mark.asyncio
async def test_broadcast_rebuilds_when_tick_cache_advances(monkeypatch):
    """shm 计数冻结（回放里 Rust 摄入端先跑完）时，tick_cache 推进仍要推新帧。

    否则 prev_pool / 行内最新价会冻在最后一帧，前端一直看到旧值。
    """
    from app.board import state as board_state

    monkeypatch.setattr(board_state, "_last_cache_time", "")
    builds = FakeBuilds([{"date": "20260915", "n": 1}, {"date": "20260915", "n": 2}])
    monkeypatch.setattr(broadcast, "build_panels", builds)

    bc = broadcast.BoardBroadcaster(interval=0.01)
    monkeypatch.setattr(bc, "_close_block_changed", lambda: False)
    await bc.start()
    try:
        q = bc.subscribe()
        assert (await _next_frame(q))["n"] == 1
        await asyncio.sleep(0.1)  # 代次未变：不重建
        assert builds.calls == 1

        assert board_state.bump_for_tick_cache("10:00:00") is True  # 模拟 Python 消费推进
        assert (await _next_frame(q))["n"] == 2
    finally:
        await bc.stop()
