"""FastAPI 应用入口（M4 骨架）。

独立租户体系（ADR-0001），不依赖 QuantNext_QSG 终端认证。
"""

import asyncio
import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

# 统一日志配置：所有模块 INFO 及以上输出到 stderr(重定向到 backend-*.log)，
# 避免默认 root WARNING 级别静默丢失关键诊断信息。
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    force=True,
)

from . import state
from .ai_generation.routes import router as ai_router
from .auth.routes import router as auth_router
from .datasources.routes import router as datasources_router
from .ingress.mock_source import MockAggregationSource
from .quote.control import QuoteControl
from .quote.prev_limit import load_prev_limit_up
from .quote.router import router as quote_router
from .ops.router import router as ops_router
from .sse.endpoint import router as sse_router
from .sector.router import router as sector_router
from .sector import state as sector_state
from .market.router import router as market_router
from .market import state as market_state
from .market.async_bar_cache import async_bar_aggregator
from .market.auction import record_auction_snapshot, update_auction_limit
from .board import tipping_mode, touch_score
from .persistence.schema import init_immutable_db
from .scoring.router_admin import router as scoring_admin_router
from .scoring.router_multi import router as multi_score_router
from .subscriptions.routes import router as subs_router
from .system.health import router as system_router
from .board.router import router as board_router
from .notify.router import router as notify_router

logger = logging.getLogger(__name__)


def immutable_db_path() -> str:
    """不可变状态库路径（环境变量覆盖，默认 /nas/qsg_monitor/state/immutable.db）。"""
    return os.getenv("IMMUTABLE_DB", "/nas/qsg_monitor/state/immutable.db")


def _today_str() -> str:
    """今日日期 YYYYMMDD（Asia/Shanghai）。"""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    return datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d")


def _current_trade_date() -> str:
    """当前交易日：回放取回放日期，实盘取今日。

    热路径（每秒数千次）：走 ``QuoteControl.trade_date``，不分配 ``QuoteModeState``。
    """
    control = state.quote_control
    if control is not None:
        date = getattr(control, "trade_date", "") or control.state.date
        if date:
            return date
    return _today_str()


def build_sector_engine():
    """
    盘前初始化 SectorEngine。
    所需：TUSHARE_TOKEN 或 ~/.tushare_token
    可选：SECTOR_TODAY（今日日期 YYYYMMDD）, SECTOR_WINDOW（窗口天数，默认3）
    失败时返回 None，服务仍可启动，/sector/* 接口返回 503。
    """
    try:
        from .sector.tushare_client import TushareClient, load_token
        from .sector.topic_window import TopicWindow
        from .sector.hist_cache import HistCache
        from .sector.engine import SectorEngine

        token  = load_token()
        client = TushareClient(token)
        window_days = int(os.getenv("SECTOR_WINDOW", "3"))
        today = os.getenv("SECTOR_TODAY", "")
        if not today:
            # 用「今天」（Asia/Shanghai）而非 trade_cal 的最后交易日：
            # trade_cal 可能含未来日期（如 20271231），导致题材窗口基于未来构建为空。
            # get_trade_dates(..., today) 会自动处理非交易日（返回最近交易日）。
            from datetime import datetime
            from zoneinfo import ZoneInfo
            today = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d")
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


# 回放轻量消费开关：跳过报警 / 题材引擎 / 分钟 K 线聚合（详见 _consume_tick docstring）。
# 默认关；**仅建议回放时开启**（live 会失去报警与题材推送）。
_LIGHT_CONSUME = os.getenv("TICK_CONSUME_LIGHT", "0").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}


def _consume_tick(tick) -> None:
    """单个 tick 的处理：三条件报警 + market 快照缓存 + 题材引擎 + 集合竞价涨停 + K线聚合。

    供 QuoteControl 注入；与旧 quote_and_sector_run 的处理顺序一致。
    单步失败不中断整体消费。

    热路径：10 倍速回放约 6k tick/s，所有依赖在模块级解析（原来每次调用都做
    5 次 ``from ... import``，占总 CPU 的百分之几）。

    ``TICK_CONSUME_LIGHT=1`` 时跳过只服务页面之外的三个副产品（报警 / 题材引擎 /
    分钟 K 线聚合），仅用于快速回放。保留项都不能砍：

    - ``tick_cache``：prev_pool（昨日池今日）、看板行内最新价、组级四价；
    - ``tipping_mode``：翘板模式04 的**唯一**写入路径（shm 那条不含它）；
    - ``update_auction_limit`` / ``record_auction_snapshot``：看板竞价 3 列来自
      ``auction_limit``（列契约见 board/columns.py）。
    """
    # 事件触发审计：在「触板 tick 当刻」入队（worker 内部按 start_time 过滤）。
    # 默认 no-op；只有 QSG_SCORE_AUDIT=1 且 lifespan 启动了 worker 才生效。
    try:
        from .audit import live_audit as _live_audit

        _live_audit.emit_tick(tick, _current_trade_date())
    except Exception:  # noqa: BLE001 - 审计失败不阻断行情消费
        pass
    if not _LIGHT_CONSUME:
        try:
            for alert in state.quote_engine.evaluate(tick):
                state.bus.publish(alert)
        except Exception:  # noqa: BLE001
            pass
    try:
        market_state.tick_cache.update(tick)
    except Exception:  # noqa: BLE001
        pass
    # 触板按需打分：首次触板当刻用因子段现算一次分（快速回放补分）。
    # 未启动/无准入模型时 no-op；失败不阻断行情消费。
    try:
        touch_score.emit_tick(tick, _current_trade_date())
    except Exception:  # noqa: BLE001
        pass
    try:
        tipping_mode.update_tick(_current_trade_date(), tick)  # 翘板模式04（逐 tick）
    except Exception:  # noqa: BLE001
        pass
    try:
        update_auction_limit(tick)
    except Exception:  # noqa: BLE001
        pass
    try:
        record_auction_snapshot(tick, _current_trade_date())
    except Exception:  # noqa: BLE001
        pass
    if _LIGHT_CONSUME:
        return
    if sector_state.sector_engine is not None:
        try:
            sector_state.sector_engine.process(tick)
        except Exception:  # noqa: BLE001
            pass
    try:
        async_bar_aggregator.update(tick)  # 异步，不阻塞
    except Exception:  # noqa: BLE001
        pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 0. 不可变状态库（盘前静态数据 + 盘中事件/K线）先就绪，供排查与后续 Rust 迁移对账
    #    （init 内含多模型打分的建表 + 表空 seed，D15/D28）
    init_immutable_db(immutable_db_path())
    # 事件触发审计（触板 tick / 首次入池）：默认关闭，回放/联调时 QSG_SCORE_AUDIT=1。
    try:
        from .audit import live_audit

        if live_audit.audit_enabled():
            models_root = os.getenv("QSG_MODELS_ROOT", "service/models")
            factor_segment = (
                os.getenv("QSG_SCORE_AUDIT_FACTOR_SEGMENT", "").strip()
                or os.getenv("QSG_FACTOR_SEGMENT_LIVE", "").strip()
                or os.getenv("QSG_FACTOR_SEGMENT", "").strip()
                or "qsg_factors_live_step1"
            )
            model_dir = os.getenv("QSG_SCORE_AUDIT_MODEL_DIR", "").strip() or os.path.join(
                models_root, "limit_up_v3", "v1", "model"
            )
            output_path = os.getenv("QSG_SCORE_AUDIT_PATH", "").strip() or None
            live_audit.start(
                factor_segment=factor_segment,
                model_dir=model_dir,
                immutable_db=immutable_db_path(),
                output_path=output_path,
                start_time=os.getenv("QSG_SCORE_AUDIT_START_TIME", "09:30:00").strip(),
                end_time=os.getenv("QSG_SCORE_AUDIT_END_TIME", "14:57:00").strip(),
            )
            logger.info("live audit: 已启动（factor=%s model=%s）", factor_segment, model_dir)
    except Exception:  # noqa: BLE001 - 审计启动失败不影响主服务
        logger.warning("live audit: 启动失败（继续主服务）", exc_info=True)
    if _LIGHT_CONSUME:
        logger.warning(
            "tick: TICK_CONSUME_LIGHT=1 —— 跳过报警/题材引擎/分钟K聚合（仅回放场景使用）"
        )

    # 0.05 多模型分数消费者（分数段 v2 → model_score_latest；替代旧 consumer_runtime）
    from .scoring.multi_lifecycle import shutdown_multi, startup_multi

    startup_multi(immutable_db_path())

    # 0.1 打分控制面（控制库/正式版本构件校验；失败只告警，不阻断看板/回放）
    #     注意：这里只消费 errors 与 release_id，`startup_scoring()` 返回的 warnings
    #     （任务中断、正式链重建失败、段布局升级等）目前不会打到日志——相关路径
    #     内部各自 logger.warning 过；若要统一展示，可在此处补一行逐条 warning。
    from .scoring.lifecycle import shutdown_scoring, startup_scoring

    scoring_startup = startup_scoring()
    if scoring_startup.errors:
        logger.error("scoring: 启动检查有错误：%s", "; ".join(scoring_startup.errors))
    elif scoring_startup.release_id:
        logger.info("scoring: 正式版本 %s 就绪", scoring_startup.release_id)

    from .startup_checks import (
        check_board_exclusions,
        check_prev_limit_data,
        check_stock_names,
        check_sector_engine,
        log_startup_checks,
    )
    
    startup_results = []
    
    # 1. 题材引擎盘前初始化
    logger.info("🚀 开始启动初始化...")
    sector_state.sector_engine = await asyncio.to_thread(build_sector_engine)
    startup_results.extend(check_sector_engine(sector_state.sector_engine))

    # 2. 加载昨日涨停 / 跌停数据 + 全市场股票名称
    #    直接向 Tushare 拉取；结果只放内存（market_state）+ 落 immutablev2，
    #    不依赖本地 tushare_db 服务/缓存文件。
    from .market.tushare_remote import (
        fetch_kpl_list,
        fetch_limit_list,
        fetch_limit_list_ths,
        fetch_stock_basic,
    )

    # 确定昨日日期：优先环境变量，否则自动计算今天的前一交易日
    prev_date = os.getenv("QUOTE_PREV_DATE", "")
    # 该「昨日涨跌停」所服务的交易日（看板按此 trade_date 查询连板天数）
    live_trade_date = ""
    if not prev_date:
        # 自动计算：获取今日，然后取前一交易日
        try:
            from .sector.tushare_client import TushareClient, load_token
            from datetime import datetime
            client_tmp = TushareClient(load_token())
            today = datetime.now().strftime("%Y%m%d")
            dates = client_tmp.get_trade_dates("20260101", today, n=2)
            client_tmp.close()
            # dates 降序：[today, prev_date, ...]，前一交易日是索引 1
            if len(dates) >= 2:
                prev_date = dates[1]
                live_trade_date = dates[0]
                logger.info("market: 自动计算前一交易日 = %s (今日 = %s)", prev_date, today)
            else:
                logger.warning("market: 无法获取前一交易日，dates=%s", dates)
        except Exception as exc:  # noqa: BLE001
            logger.warning("market: 自动计算前一交易日失败(%s)", exc)
    
    if prev_date:
        logger.info("market: 准备加载昨日涨跌停数据，日期 = %s", prev_date)
        try:
            rows = await asyncio.to_thread(fetch_limit_list, prev_date)
            market_state.prev_limit_up.clear()
            market_state.prev_limit_down.clear()
            for r in rows:
                if r.get("limit") == "U":
                    # limit_times 统一转 int（远程可能返回字符串/浮点）
                    if r.get("limit_times") is not None:
                        r["limit_times"] = int(r["limit_times"])
                    market_state.prev_limit_up[r["ts_code"]] = r
                elif r.get("limit") == "D":
                    market_state.prev_limit_down[r["ts_code"]] = r
            up_count = len(market_state.prev_limit_up)
            down_count = len(market_state.prev_limit_down)
            logger.info("market: ✅ 昨日涨停=%d 跌停=%d (日期=%s, 来源: Tushare 远程)",
                        up_count, down_count, prev_date)
            startup_results.extend(check_prev_limit_data(prev_date, up_count, down_count))
            # 落库昨日涨跌停：键为**本交易日**（看板按 trade_date 读取连板天数）
            try:
                from .persistence.persist_bootstrap import persist_daily_limit
                key_date = live_trade_date or _today_str()
                written = await asyncio.to_thread(persist_daily_limit, rows, key_date, immutable_db_path())
                logger.info("market: 昨日涨跌停落库 %d 行（daily_limit，trade_date=%s）", written, key_date)
            except Exception as exc:  # noqa: BLE001
                logger.warning("market: 昨日涨跌停落库失败(%s)，看板将降级用内存集合", exc)
        except Exception as exc:  # noqa: BLE001
            logger.error("market: ❌ 加载昨日涨跌停失败(%s)", exc)
            startup_results.extend(check_prev_limit_data(prev_date, 0, 0))
    else:
        logger.error("market: ⚠️  无法确定昨日日期，跳过昨日涨跌停加载")
        startup_results.extend(check_prev_limit_data(None, 0, 0))

    # 2.1 首板/连板状态表：启动时维护到「日历上的上一个交易日」。
    #     - 已处理过 → state_as_of 命中，零 Tushare 请求；
    #     - 漏跑 → 按交易日逐日补；
    #     - 多进程同时启动 → limit_state 内部 flock 串行化。
    #     - 失败时内存 map 留空：首板/连板都按 unknown 处理，不误判。
    if prev_date:
        try:
            from .market import limit_state as limit_state_mod

            stats = await asyncio.to_thread(
                limit_state_mod.maintain_as_of, prev_date, immutable_db_path()
            )
            logger.info("market: limit_state 维护完成 %s", stats)
            limit_up_map = await asyncio.to_thread(
                limit_state_mod.load_limit_up_map, immutable_db_path()
            )
            market_state.prev_limit_state = limit_up_map
            market_state.prev_limit_state_date = prev_date
            state.quote_engine.set_prev_limit_up(
                {code for code, value in limit_up_map.items() if value == 1}
            )
            logger.info(
                "market: 首板/连板状态 %d 只（known=%d, limit_up=%d）",
                len(limit_up_map),
                sum(1 for value in limit_up_map.values() if value is not None),
                sum(1 for value in limit_up_map.values() if value == 1),
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "market: ❌ limit_state 维护失败(%s)，首板/连板按 unknown 处理", exc
            )
            market_state.prev_limit_state = {}
            market_state.prev_limit_state_date = ""
            state.quote_engine.set_prev_limit_up(set())
    else:
        market_state.prev_limit_state = {}
        market_state.prev_limit_state_date = ""
        state.quote_engine.set_prev_limit_up(set())

    # 全市场股票名称（Tushare 远程）
    try:
        name_rows = await asyncio.to_thread(fetch_stock_basic)
        market_state.stock_names = {r["ts_code"]: r["name"] for r in name_rows if r.get("name")}
        stock_count = len(market_state.stock_names)
        logger.info("market: 股票名称字典加载完成，%d 条（来源: Tushare 远程）", stock_count)
        startup_results.extend(check_stock_names(stock_count))
        # 落库股票名称：看板「名称」列按 trade_date 无关的静态表读取
        try:
            from .persistence.persist_bootstrap import persist_stock_basic
            await asyncio.to_thread(persist_stock_basic, name_rows, immutable_db_path())
        except Exception as exc:  # noqa: BLE001
            logger.warning("market: 股票名称落库失败(%s)，看板将降级用内存字典", exc)
    except Exception as exc:  # noqa: BLE001
        logger.error("market: ❌ 名称字典加载失败(%s)", exc)
        startup_results.extend(check_stock_names(0))

    # 异动原因（lu_desc）：启动时取当日 limit_list_ths 涨停池；当日两源都空则回退上一交易日。
    # 每个候选日都先 limit_list_ths 后 kpl_list；两日两源全空则不动数据库（保留旧值）。
    # 口径见 docs/design/board/board-contract.md §2 第 3 行。
    try:
        from .persistence.persist_bootstrap import persist_lu_desc

        lu_days: list[str] = []
        for day in (live_trade_date or _today_str(), prev_date):
            if day and day not in lu_days:
                lu_days.append(day)
        lu_rows: list[dict] = []
        for day in lu_days:
            try:
                ths_rows = await asyncio.to_thread(fetch_limit_list_ths, day)
            except Exception as exc:  # noqa: BLE001
                logger.warning("market: 读取 limit_list_ths 失败 day=%s (%s)", day, exc)
                ths_rows = []
            ths_rows = [
                r for r in ths_rows if r.get("limit_type") == "涨停池" and r.get("lu_desc")
            ]
            if ths_rows:
                lu_rows = ths_rows
                logger.info("market: 异动原因来源 limit_list_ths(%s) %d 条", day, len(ths_rows))
                break
            try:
                kpl_rows = await asyncio.to_thread(fetch_kpl_list, day)
            except Exception as exc:  # noqa: BLE001
                logger.warning("market: 读取 kpl_list 失败 day=%s (%s)", day, exc)
                kpl_rows = []
            kpl_rows = [r for r in kpl_rows if r.get("lu_desc")]
            if kpl_rows:
                lu_rows = kpl_rows
                logger.info("market: 异动原因来源 kpl_list(%s) %d 条", day, len(kpl_rows))
                break
        if lu_rows:
            written = await asyncio.to_thread(persist_lu_desc, lu_rows, immutable_db_path())
            logger.info("market: 异动原因落库 %d 行（stock_basic.lu_desc）", written)
        else:
            logger.info("market: 异动原因两日两源均空，保留 stock_basic.lu_desc 旧值不更新")
    except Exception as exc:  # noqa: BLE001
        logger.warning("market: 异动原因落库失败(%s)，看板回落 events.db.reason", exc)

    # ST / 退市整理 排除名单（按交易日作用域）—— board 页不展示北交所 / ST / 退市整理。
    # live：stock_basic 当日名称（主判据）+ Tushare stock_st；stock_st 为空/失败时
    # 由监视任务在 09:35 前重试（见 board.exclusion_refresh）。
    try:
        from .board import exclusion_refresh

        st_date = live_trade_date or _today_str()
        st_snapshot = await asyncio.to_thread(exclusion_refresh.refresh_for, st_date, "live")
        logger.info(
            "market: 排除名单 ST=%d 退市整理=%d（trade_date=%s，来源: %s）",
            st_snapshot["st_count"], st_snapshot["delisting_count"],
            st_snapshot["trade_date"], st_snapshot["source"],
        )
        startup_results.extend(check_board_exclusions(st_snapshot))
    except Exception as exc:  # noqa: BLE001
        logger.warning("market: 排除名单加载失败(%s)，board 不做 ST/退市整理 过滤", exc)

    # 记录启动检查结果
    log_startup_checks(startup_results)
    
    # 3. tick 流由 QuoteControl 管理（支持运行时 live/replay 热切换，issue #31）
    state.quote_control = QuoteControl(consume=_consume_tick)

    # 4. 信号摄入管理器（因子宿主子进程：MDBX → .so 因子 → 共享内存）
    #    封板/K线已迁 Rust（SealSignal/KlineSignal），Python 侧读共享内存更新快照。
    from .quote.signal_ingest import SignalIngestManager
    state.signal_ingest = SignalIngestManager()

    source     = MockAggregationSource(state.bus)
    mock_task  = asyncio.create_task(source.run())
    await state.quote_control.start_initial()
    # 排除名单监视：交易日切换（跨日 / 回放 seek）时重算；live 空名单 09:35 前重试。
    from .board import exclusion_refresh

    exclusion_task = asyncio.create_task(exclusion_refresh.watch_forever(), name="board-exclusions")
    # 昨日池今日：独立于看板订阅者的 live 落库任务（历史日靠它写库）
    from .board import prev_pool

    prev_pool_task = asyncio.create_task(prev_pool.watch_forever(), name="board-prev-pool")
    # 启动信号摄入（live 模式实时跟随）
    # 信号链路是可选的：宿主缺失/启动失败不应拖垮整个后端（看板、
    # tick 消费、回放控制仍需可用），失败时降级并记 WARNING。
    # 因子宿主同时是 tick 出口（原 quote_live）：模式/日期/倍速跟随 QuoteControl，
    # 避免「QuoteControl 在回放、因子链在 live」的错配。CSV 回放不需要 tick 流。
    qc = state.quote_control.state
    try:
        await state.signal_ingest.start(
            qc.mode or "live",
            date=qc.date,
            speed=qc.speed,
            tick_out=qc.data_type in ("live", "mdbx"),
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("signal ingest: 启动失败，信号链路降级：%s", exc)
    # 4.1 触板按需打分：首次触板时用因子段现算一次分并落库/落表（快速回放补分）。
    #     需要在 signal_ingest.start 之后注入回调（write_touch_snapshot 用 _date）。
    try:
        touch_score.start(snapshot_update=state.signal_ingest.write_touch_snapshot)
    except Exception:  # noqa: BLE001 - 补分链路失败不影响主服务
        logger.warning("touch score: 启动失败（继续主服务）", exc_info=True)
    # 5. 看板 SSE 广播（单生产者 0.5s 构建 + 多连接共享，供 /board/first-board-auction/stream）
    from .board.broadcast import broadcaster

    await broadcaster.start()
    # 6. 每日 15:00 自动发送首次触板/炸板日志邮件（后台常驻调度）
    from .notify import scheduler

    notify_task = asyncio.create_task(scheduler.run_forever(), name="notify-scheduler")
    yield
    mock_task.cancel()
    await state.signal_ingest.stop()
    await broadcaster.stop()
    notify_task.cancel()
    await asyncio.gather(notify_task, return_exceptions=True)
    exclusion_task.cancel()
    await asyncio.gather(exclusion_task, return_exceptions=True)
    prev_pool_task.cancel()
    await asyncio.gather(prev_pool_task, return_exceptions=True)
    try:
        from .audit import live_audit

        live_audit.stop()
    except Exception:  # noqa: BLE001
        pass
    try:
        touch_score.stop()
    except Exception:  # noqa: BLE001
        pass
    shutdown_multi()
    shutdown_scoring()
    await state.quote_control.shutdown()
    await asyncio.gather(mock_task, return_exceptions=True)


_GZIP_DEFAULT_LEVEL = 1
_GZIP_DEFAULT_MIN_SIZE = 500


def _gzip_exclude_types() -> tuple[str, ...]:
    """压缩排除表：与 Starlette 默认值一致，**但不排除** text/event-stream。"""
    try:
        from starlette.middleware.gzip import DEFAULT_EXCLUDED_CONTENT_TYPES as defaults
    except ImportError:  # pragma: no cover - 兼容旧版 Starlette
        defaults = (
            "application/gzip",
            "application/x-gzip",
            "application/zip",
            "audio/*",
            "font/woff",
            "font/woff2",
            "image/avif",
            "image/gif",
            "image/jpeg",
            "image/png",
            "image/webp",
            "text/event-stream",
            "video/*",
        )
    return tuple(t for t in defaults if t != "text/event-stream")


def gzip_options() -> dict | None:
    """HTTP 压缩配置：``HTTP_GZIP=0`` 关闭；级别/最小体积可调。

    返回 ``None`` 表示不安装 ``GZipMiddleware``（出问题时的急停开关）。
    """
    if os.getenv("HTTP_GZIP", "1").strip().lower() in {"0", "false", "no", "off"}:
        return None
    try:
        level = int(os.getenv("HTTP_GZIP_LEVEL", str(_GZIP_DEFAULT_LEVEL)))
    except ValueError:
        level = _GZIP_DEFAULT_LEVEL
    try:
        minimum_size = int(os.getenv("HTTP_GZIP_MIN_SIZE", str(_GZIP_DEFAULT_MIN_SIZE)))
    except ValueError:
        minimum_size = _GZIP_DEFAULT_MIN_SIZE
    return {
        "minimum_size": max(0, minimum_size),
        "compresslevel": min(9, max(1, level)),
        "exclude_content_types": _gzip_exclude_types(),
    }


def create_app() -> FastAPI:
    app = FastAPI(title="Qsg_Monitor", version="0.1.0", lifespan=lifespan)

    # HTTP 压缩（看板 SSE + JSON 出流量成本）：
    # Starlette 默认把 text/event-stream 排除，这里显式去掉；level=1 实测
    # 106KB 帧 0.56ms（level 9 为 2.09ms、体积只差 ~3 个百分点）。
    gzip_cfg = gzip_options()
    if gzip_cfg is not None:
        from starlette.middleware.gzip import GZipMiddleware

        app.add_middleware(GZipMiddleware, **gzip_cfg)
        logger.info(
            "http: gzip 已启用（含 text/event-stream） level=%d min_size=%d",
            gzip_cfg["compresslevel"], gzip_cfg["minimum_size"],
        )
    else:
        logger.info("http: gzip 已关闭（HTTP_GZIP=0）")

    # CORS：浏览器直连后端时必需（frontend/lib/apiBase.ts 解析出
    # <页面主机>:7001 / NEXT_PUBLIC_API_BASE，auth/SSE/看板均为跨源请求）。
    # 默认放行 dev(:7000) 与 main(:3000) 前端，以及公网 IP / localhost / 127.0.0.1；
    # 生产环境应收紧为具体域名/IP，可用 CORS_ORIGINS（逗号分隔）整体覆盖。
    _cors_default = ",".join(
        f"http://{host}:{port}"
        for host in ("39.101.1.234", "localhost", "127.0.0.1")
        for port in (7000, 3000)
    )
    allowed_origins = [
        origin.strip()
        for origin in os.getenv("CORS_ORIGINS", _cors_default).split(",")
        if origin.strip()
    ]
    logger.info("http: CORS 允许来源 %s", allowed_origins)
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
    app.include_router(quote_router)
    app.include_router(ops_router)
    app.include_router(system_router)
    app.include_router(board_router)
    app.include_router(notify_router)
    app.include_router(scoring_admin_router)
    app.include_router(multi_score_router)

    @app.get("/")
    def root() -> dict:
        return {"service": "Qsg_Monitor", "status": "ok"}

    # TODO(M4+)：引入运维角色鉴权后，/health 迁移到 app/health/ 路由（或改 /internal/health）。
    @app.get("/health")
    def health() -> dict:
        return {"status": "ok"}

    return app


app = create_app()
