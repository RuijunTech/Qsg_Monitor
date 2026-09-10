"""FastAPI 应用入口（M4 骨架）。

独立租户体系（ADR-0001），不依赖 QuantNext_QSG 终端认证。
"""

import asyncio
import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from . import state
from .ai_generation.routes import router as ai_router
from .auth.routes import router as auth_router
from .datasources.routes import router as datasources_router
from .ingress.mock_source import MockAggregationSource
from .quote.csv_replay import CsvReplayQuoteSource
from .quote.live_json import LiveJsonQuoteSource
from .quote.prev_limit import load_prev_limit_up
from .quote.runner import QuoteRunner
from .sse.endpoint import router as sse_router
from .subscriptions.routes import router as subs_router

logger = logging.getLogger(__name__)


def build_quote_runner() -> QuoteRunner:
    """Assemble a QuoteRunner from env vars.

    模式优先级：
      1. QUOTE_REPLAY_CSV 已设定 → CSV 回放模式（开发测试）
      2. 否则          → LiveJsonQuoteSource 实时模式（生产，自动断线重连）

    共同环境变量：
      QUOTE_PREV_DATE   – 昨日交易日，如 '20260909'，用于连板判定（可选）
    CSV 模式额外：
      QUOTE_REPLAY_DELAY – tick 间隔秒数，默认 0
    实时模式额外：
      QUOTE_LIVE_HOST   – JSON 流地址，默认 127.0.0.1
      QUOTE_LIVE_PORT   – JSON 流端口，默认 51567
      QUOTE_LIVE_RETRY  – 断线重连间隔秒数，默认 5
    """
    # 共同：连板所需昨日涨停数据
    prev_date = os.getenv("QUOTE_PREV_DATE")
    if prev_date:
        mapping = load_prev_limit_up(prev_date)
        state.quote_engine.set_prev_limit_up(mapping)

    csv_path = os.getenv("QUOTE_REPLAY_CSV")
    if csv_path:
        # 模式 1：CSV 回放
        delay = float(os.getenv("QUOTE_REPLAY_DELAY", "0"))
        source: CsvReplayQuoteSource | LiveJsonQuoteSource = CsvReplayQuoteSource(csv_path, delay=delay)
        logger.info("quote runner: CSV 回放模式  %s  delay=%.3fs", csv_path, delay)
    else:
        # 模式 2：实时 JSON 流
        host = os.getenv("QUOTE_LIVE_HOST", "127.0.0.1")
        port = int(os.getenv("QUOTE_LIVE_PORT", "51567"))
        retry = float(os.getenv("QUOTE_LIVE_RETRY", "5"))
        source = LiveJsonQuoteSource(host=host, port=port, retry_delay=retry)
        logger.info("quote runner: 实时模式  %s:%s  retry=%.1fs", host, port, retry)

    return QuoteRunner(source, state.quote_engine, state.bus)


@asynccontextmanager
async def lifespan(app: FastAPI):
    source = MockAggregationSource(state.bus)
    mock_task = asyncio.create_task(source.run())
    quote_task = asyncio.create_task(build_quote_runner().run())
    yield
    mock_task.cancel()
    quote_task.cancel()
    await asyncio.gather(mock_task, quote_task, return_exceptions=True)


def create_app() -> FastAPI:
    app = FastAPI(title="Qsg_Monitor", version="0.1.0", lifespan=lifespan)

    # CORS：允许前端（dev :3001 / main :3000）跨域访问后端
    # 生产环境应收紧为具体域名/IP，开发期放行所有来源
    allowed_origins = os.getenv(
        "CORS_ORIGINS",
        "http://39.101.1.234:3001,http://39.101.1.234:3000,http://localhost:3001,http://localhost:3000",
    ).split(",")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(auth_router)
    app.include_router(subs_router)
    app.include_router(sse_router)
    app.include_router(ai_router)
    app.include_router(datasources_router)

    @app.get("/")
    def root() -> dict:
        return {"service": "Qsg_Monitor", "status": "ok"}

    # TODO(M4+)：引入运维角色鉴权后，/health 迁移到 app/health/ 路由（或改 /internal/health）。
    @app.get("/health")
    def health() -> dict:
        return {"status": "ok"}

    return app


app = create_app()
