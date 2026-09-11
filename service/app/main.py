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
from .sector.router import router as sector_router
from .sector import state as sector_state
from .market.router import router as market_router
from .market import state as market_state
from .subscriptions.routes import router as subs_router

logger = logging.getLogger(__name__)


def build_sector_engine():
    """
    盘前初始化 SectorEngine。
    所需：TUSHARE_TOKEN 或 ~/.tushare_token
    可选：SECTOR_TODAY（今日日期 YYYYMMDD）, SECTOR_WINDOW（窗口天数，默认10）
    失败时返回 None，服务仍可启动，/sector/* 接口返回 503。
    """
    try:
        from .sector.tushare_client import TushareClient, load_token
        from .sector.topic_window import TopicWindow
        from .sector.hist_cache import HistCache
        from .sector.engine import SectorEngine

        token  = load_token()
        client = TushareClient(token)
        window_days = int(os.getenv("SECTOR_WINDOW", "10"))
        today = os.getenv("SECTOR_TODAY", "")
        if not today:
            dates_tmp = client.get_trade_dates("20260101", "29991231", n=1)
            today = dates_tmp[0] if dates_tmp else ""
        if not today:
            logger.warning("sector: 无法获取今日日期，跳过 SectorEngine 初始化")
            return None

        trade_dates = client.get_trade_dates("20260101", today, n=5)
        limit_date  = trade_dates[1] if len(trade_dates) > 1 else trade_dates[0]

        logger.info("sector: 构建题材窗口（今日=%s，窗口=%d天）...", today, window_days)
        tw = TopicWindow.build(client, today=today, window_days=window_days)
        logger.info("sector: 题材窗口完成，总题材=%d 活跃=%d", len(tw.topics), len(tw.active_topics()))

        logger.info("sector: 构建历史缓存（近5日）...")
        hc = HistCache.build(client, trade_dates=trade_dates, limit_date=limit_date)
        logger.info("sector: 历史缓存完成，股票数=%d", len(hc.data))

        fmv = {ts: h.float_mv for ts, h in hc.data.items()}
        client.close()
        return SectorEngine(topic_window=tw, hist_cache=hc, float_mv_map=fmv)

    except Exception as exc:  # noqa: BLE001
        logger.warning("sector: 初始化失败（%s），/sector/* 将返回 503", exc)
        return None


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
    # 1. 题材引擎盘前初始化
    sector_state.sector_engine = await asyncio.to_thread(build_sector_engine)

    # 2. 加载昨日涨停 / 跌停数据 + 全市场股票名称
    #    优先用本地 tushare_db 缓存（127.0.0.1:8000），失败时回退到直接调 Tushare HTTP
    from .market.tushare_local import query_local, is_available

    prev_date = os.getenv("QUOTE_PREV_DATE", "")
    if prev_date:
        try:
            rows = query_local(
                "limit_list_d",
                {"trade_date": prev_date},
                ["ts_code","name","close","pct_chg","limit_times","limit","open_times","first_time"]
            )
            for r in rows:
                if r.get("limit") == "U":
                    # limit_times 可能是字符串（SQLite 返回），统一转 int
                    if r.get("limit_times") is not None:
                        r["limit_times"] = int(r["limit_times"])
                    market_state.prev_limit_up[r["ts_code"]] = r
                elif r.get("limit") == "D":
                    market_state.prev_limit_down[r["ts_code"]] = r
            logger.info("market: 昨日涨停=%d 跌停=%d （来源: tushare_db 本地）",
                        len(market_state.prev_limit_up), len(market_state.prev_limit_down))
        except Exception as exc:  # noqa: BLE001
            logger.warning("market: 加载昨日涨跌停失败(%s)", exc)

    # 全市场股票名称（优先本地缓存）
    try:
        name_rows = query_local("stock_basic", {"list_status": "L"}, ["ts_code","name","symbol"])
        market_state.stock_names = {r["ts_code"]: r["name"] for r in name_rows if r.get("name")}
        logger.info("market: 股票名称字典加载完成，%d 条（来源: tushare_db 本地）",
                    len(market_state.stock_names))
    except Exception as exc:  # noqa: BLE001
        # 本地失败，回退到直接 Tushare HTTP
        logger.warning("market: 本地 tushare_db 读取名称失败(%s)，尝试直接回源", exc)
        try:
            from .sector.tushare_client import TushareClient, load_token
            client2 = TushareClient(load_token())
            name_rows2 = client2.fetch("stock_basic", {"list_status": "L"}, "ts_code,name,symbol")
            client2.close()
            market_state.stock_names = {r["ts_code"]: r["name"] for r in name_rows2 if r.get("name")}
            logger.info("market: 名称字典回源完成，%d 条", len(market_state.stock_names))
        except Exception as exc2:  # noqa: BLE001
            logger.warning("market: 名称字典全部失败(%s)", exc2)

    # 3. tick 流同时驱动 SnapshotCache + SectorEngine
    async def quote_and_sector_run(runner) -> None:
        async for tick in runner._source.stream():
            # 三条件报警
            try:
                for alert in runner._engine.evaluate(tick):
                    runner._bus.publish(alert)
            except Exception:  # noqa: BLE001
                pass
            # tick 快照缓存（market 模块，常驻服务端）
            try:
                market_state.tick_cache.update(tick)
            except Exception:  # noqa: BLE001
                pass
            # 题材指数引擎
            if sector_state.sector_engine is not None:
                try:
                    sector_state.sector_engine.process(tick)
                except Exception:  # noqa: BLE001
                    pass

    source     = MockAggregationSource(state.bus)
    mock_task  = asyncio.create_task(source.run())
    qrunner    = build_quote_runner()
    quote_task = asyncio.create_task(quote_and_sector_run(qrunner))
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
    app.include_router(sector_router)
    app.include_router(market_router)

    @app.get("/")
    def root() -> dict:
        return {"service": "Qsg_Monitor", "status": "ok"}

    # TODO(M4+)：引入运维角色鉴权后，/health 迁移到 app/health/ 路由（或改 /internal/health）。
    @app.get("/health")
    def health() -> dict:
        return {"status": "ok"}

    return app


app = create_app()
