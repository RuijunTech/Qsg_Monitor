"""FastAPI 应用入口（M4 骨架）。

独立租户体系（ADR-0001），不依赖 QuantNext_QSG 终端认证。
"""

import asyncio
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI

from . import state
from .ai_generation.routes import router as ai_router
from .auth.routes import router as auth_router
from .datasources.routes import router as datasources_router
from .ingress.mock_source import MockAggregationSource
from .quote.csv_replay import CsvReplayQuoteSource
from .quote.prev_limit import load_prev_limit_up
from .quote.runner import QuoteRunner
from .sse.endpoint import router as sse_router
from .subscriptions.routes import router as subs_router


def build_quote_runner() -> "QuoteRunner | None":
    """Assemble a dev replay runner from env vars; return None if unconfigured.

    Env vars:
      QUOTE_REPLAY_CSV    – path to tick CSV (required to enable runner)
      QUOTE_PREV_DATE     – trade date string e.g. '20260908' (optional)
      QUOTE_REPLAY_DELAY  – float seconds between ticks, default 0
    """
    csv_path = os.getenv("QUOTE_REPLAY_CSV")
    if not csv_path:
        return None
    prev_date = os.getenv("QUOTE_PREV_DATE")
    if prev_date:
        mapping = load_prev_limit_up(prev_date)
        state.quote_engine.set_prev_limit_up(mapping)
    delay = float(os.getenv("QUOTE_REPLAY_DELAY", "0"))
    source = CsvReplayQuoteSource(csv_path, delay=delay)
    return QuoteRunner(source, state.quote_engine, state.bus)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 启动 mock 聚合层数据源，把记录灌进 bus；关闭时取消。
    source = MockAggregationSource(state.bus)
    task = asyncio.create_task(source.run())
    quote_runner = build_quote_runner()
    quote_task = asyncio.create_task(quote_runner.run()) if quote_runner else None
    yield
    task.cancel()
    if quote_task:
        quote_task.cancel()
    await asyncio.gather(task, *([quote_task] if quote_task else []), return_exceptions=True)


def create_app() -> FastAPI:
    app = FastAPI(title="Qsg_Monitor", version="0.1.0", lifespan=lifespan)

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
