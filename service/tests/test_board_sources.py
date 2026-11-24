"""看板取数：逐列来源读取 + 降级链 + 缺失不编造。"""

import sqlite3

import pytest

from app.board import sources
from app.market import state as market_state
from app.persistence.schema import init_immutable_db


def _db(monkeypatch, tmp_path) -> str:
    path = str(tmp_path / "immutable.db")
    init_immutable_db(path)
    monkeypatch.setenv("IMMUTABLE_DB", path)
    return path


def _seal_row(**overrides) -> dict:
    row = dict(
        price=11.0,
        pct_chg=10.0,
        upper_limit=11.0,
        pre_close=10.0,
        bid_p1=11.0,
        bid_v1=12000.0,
        seal_amount=1.32e5,
        seal_state="首封",
        is_sealed=1,
        first_touch_time="09:31:00",
        first_seal_time="09:35:00",
        zhaban_count=0,
    )
    row.update(overrides)
    return row


# ── 盘前 ──────────────────────────────────────────────────────────────────────


def test_load_prev_limit_reads_daily_limit(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO daily_limit (trade_date, ts_code, limit_type, limit_times, close, name) "
        "VALUES ('20260915', '000001.SZ', 'U', 2, 10.0, '平安银行')"
    )
    conn.commit()
    conn.close()

    prev = sources.load_prev_limit("20260915")
    assert prev["000001.SZ"]["limit_times"] == 2
    assert prev["000001.SZ"]["limit_type"] == "U"
    assert prev["000001.SZ"]["name"] == "平安银行"


def test_load_prev_limit_falls_back_to_memory_for_today(monkeypatch, tmp_path):
    """当日实时：落库为空时降级用启动加载的内存集合（仅当日，历史日期不降级）。"""
    _db(monkeypatch, tmp_path)
    monkeypatch.setattr(market_state, "prev_limit_up", {"000002.SZ": {"limit": "U", "limit_times": 3}}, raising=False)

    assert sources.load_prev_limit(sources.today())["000002.SZ"]["limit_times"] == 3
    assert sources.load_prev_limit("20250101") == {}


def test_load_names_falls_back_to_memory(monkeypatch, tmp_path):
    _db(monkeypatch, tmp_path)
    monkeypatch.setattr(market_state, "stock_names", {"000001.SZ": "平安银行"}, raising=False)
    assert sources.load_names("20260915") == {"000001.SZ": "平安银行"}


# ── 竞价 / 盘中 ───────────────────────────────────────────────────────────────


def test_load_auction_reads_snapshot_table(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO auction_limit (trade_date, ts_code, bid_p, bid_v, upper_limit, time, pre_close, pct_chg, amount) "
        "VALUES ('20260915', '000001.SZ', 11.0, 5000, 11.0, '09:25:00', 10.0, 10.0, 8800000.0)"
    )
    conn.commit()
    conn.close()

    auction = sources.load_auction("20260915")
    assert auction["000001.SZ"]["pct_chg"] == 10.0
    assert auction["000001.SZ"]["amount"] == 8800000.0


def test_load_seal_status_reads_stock_status(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO stock_status (trade_date, ts_code, price, pct_chg, seal_state, is_sealed, first_touch_time, first_seal_time) "
        "VALUES ('20260915', '000001.SZ', 11.0, 10.0, '首封', 1, '09:31:00', '09:35:00')"
    )
    conn.commit()
    conn.close()

    status = sources.load_seal_status("20260915")
    assert status["000001.SZ"]["seal_state"] == "首封"
    assert status["000001.SZ"]["is_sealed"] == 1


def test_load_strategy_scores_reads_strategy_score(monkeypatch, tmp_path):
    monkeypatch.setenv("QSG_SCORING_RUNTIME", "in_process")
    path = _db(monkeypatch, tmp_path)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO strategy_score (trade_date, ts_code, strategy_id, score, seal_prob, updated_at) "
        "VALUES ('20260915', '000001.SZ', 'limit_up_v1', 88.0, 76.5, '2026-09-15T10:00:00')"
    )
    conn.execute(
        "INSERT INTO strategy_score (trade_date, ts_code, strategy_id, score, seal_prob, updated_at) "
        "VALUES ('20260915', '000001.SZ', '', 1.0, 2.0, '2026-09-15T10:00:00')"
    )
    conn.execute(
        "INSERT INTO strategy_score (trade_date, ts_code, strategy_id, score, seal_prob, updated_at) "
        "VALUES ('20260915', '000001.SZ', 'first_board_intraday', 3.0, 4.0, '2026-09-15T10:00:00')"
    )
    # 双跑期新链路行：in_process 模式不得混读
    conn.execute(
        "INSERT INTO strategy_score (trade_date, ts_code, strategy_id, score, seal_prob, updated_at, release_id, activation_seq) "
        "VALUES ('20260915', '000001.SZ', 'limit_up_runner', 55.0, 66.0, '2026-09-15T10:00:00', 'r1', 1)"
    )
    conn.commit()
    conn.close()

    assert sources.load_strategy_scores("20260915") == {
        "000001.SZ": {"score": 88.0, "seal_prob": 76.5}
    }


def test_load_strategy_scores_reads_active_runner_rows(monkeypatch, tmp_path):
    """runner 模式按 release_id 认新链路，按 activation_seq 取最新激活。"""
    monkeypatch.setenv("QSG_SCORING_RUNTIME", "runner")
    path = _db(monkeypatch, tmp_path)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO strategy_score (trade_date, ts_code, strategy_id, score, seal_prob, updated_at) "
        "VALUES ('20260915', '000001.SZ', 'limit_up_v1', 88.0, 76.5, '2026-09-15T10:00:00')"
    )
    conn.execute(
        "INSERT INTO strategy_score (trade_date, ts_code, strategy_id, score, seal_prob, updated_at, release_id, activation_seq) "
        "VALUES ('20260915', '000001.SZ', 'limit_up_runner', 50.0, 60.0, '2026-09-15T10:00:00', 'r1', 5)"
    )
    conn.execute(
        "INSERT INTO strategy_score (trade_date, ts_code, strategy_id, score, seal_prob, updated_at, release_id, activation_seq) "
        "VALUES ('20260915', '000001.SZ', 'limit_up', 56.84, 0.7329, '2026-09-15T10:01:00', 'r2', 6)"
    )
    # 只有旧链路行、没有新链路行的代码不应出现在结果中
    conn.execute(
        "INSERT INTO strategy_score (trade_date, ts_code, strategy_id, score, seal_prob, updated_at) "
        "VALUES ('20260915', '000002.SZ', 'limit_up_v1', 77.0, 55.0, '2026-09-15T10:00:00')"
    )
    conn.commit()
    conn.close()

    assert sources.load_strategy_scores("20260915") == {
        "000001.SZ": {"score": 56.84, "seal_prob": 0.7329}
    }


# ── 事件库 ────────────────────────────────────────────────────────────────────


def test_load_event_contexts_reads_events_db(monkeypatch, tmp_path):
    events_db = tmp_path / "events.db"
    conn = sqlite3.connect(events_db)
    conn.execute(
        "CREATE TABLE event_stocks (code TEXT, topic_name TEXT, calendar_day TEXT, layer TEXT,"
        " reason TEXT, title TEXT, main_id TEXT, primary_main_id TEXT)"
    )
    conn.execute(
        "INSERT INTO event_stocks VALUES ('000001.SZ', '题材A', '2026-09-15', '半导体', '行业利好', '订单事件', 'm1', 'm1')"
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(sources, "EVENTS_DB", events_db)

    contexts = sources.load_event_contexts(["000001.SZ", "000002.SZ"])
    assert contexts["000001.SZ"]["reason"] == "行业利好"
    assert contexts["000001.SZ"]["news"].startswith("订单事件")
    assert contexts["000001.SZ"]["topics"] == ["半导体"]
    assert "000002.SZ" not in contexts


# ── 汇总：缺失列保持 null ─────────────────────────────────────────────────────


def test_collect_keeps_unavailable_columns_null(monkeypatch, tmp_path):
    """金额/流值/得分等无来源时必须是 None，不得由其它列推算。"""
    path = _db(monkeypatch, tmp_path)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO daily_limit (trade_date, ts_code, limit_type, limit_times, close, name) "
        "VALUES (?, '000001.SZ', 'U', 1, 10.0, '平安银行')",
        (sources.today(),),
    )
    conn.execute(
        "INSERT INTO stock_status (trade_date, ts_code, price, pct_chg, seal_state, is_sealed, first_touch_time, first_seal_time) "
        "VALUES (?, '000001.SZ', 11.0, 10.0, '首封', 1, '09:31:00', '09:35:00')",
        (sources.today(),),
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(sources, "load_market_snapshot", lambda: {})
    monkeypatch.setattr(sources, "load_float_mv", lambda: {})
    monkeypatch.setattr(sources, "load_topics", lambda ts_code: [])
    monkeypatch.setattr(sources, "load_event_contexts", lambda codes: {})

    facts = sources.collect(sources.today())
    row = next(item for item in facts if item.ts_code == "000001.SZ")
    assert row.amount is None
    assert row.float_mv is None
    assert row.auction_pct is None
    assert row.strategy_scores == {}
    assert row.pct_chg == 10.0
    assert row.prev_limit_times == 1


def test_load_manual_topics_parses_csv(monkeypatch, tmp_path):
    """手工补录：一行一只，跳过表头/空行。"""
    manual = tmp_path / "manual_topics.csv"
    manual.write_text("ts_code,topic\n000001.SZ,半导体\n\n000002.SZ,算力\n", encoding="utf-8")
    monkeypatch.setattr(sources, "MANUAL_TOPICS_FILE", manual)
    sources.invalidate_board_reads()

    assert sources.load_manual_topics() == {"000001.SZ": ["半导体"], "000002.SZ": ["算力"]}


def test_load_manual_topics_missing_file(monkeypatch, tmp_path):
    monkeypatch.setattr(sources, "MANUAL_TOPICS_FILE", tmp_path / "missing.csv")
    sources.invalidate_board_reads()

    assert sources.load_manual_topics() == {}


def test_collect_topics_priority_window_manual_events(monkeypatch, tmp_path):
    """概念列优先级：topic_window → manual_topics.csv（覆盖 events）→ events.db.layer。"""
    path = _db(monkeypatch, tmp_path)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO daily_limit (trade_date, ts_code, limit_type, limit_times, close, name) "
        "VALUES (?, '000001.SZ', 'U', 1, 10.0, '平安银行')",
        (sources.today(),),
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(sources, "load_market_snapshot", lambda: {})
    monkeypatch.setattr(sources, "load_float_mv", lambda: {})
    monkeypatch.setattr(sources, "load_manual_topics", lambda: {"000001.SZ": ["手工题材"]})

    monkeypatch.setattr(sources, "load_topics", lambda ts_code: [])
    monkeypatch.setattr(sources, "load_event_contexts", lambda codes: {"000001.SZ": {"topics": ["事件题材"]}})
    assert sources.collect(sources.today())[0].topics == ["手工题材"]

    # topic_window 仍是第一优先（手工补录只覆盖 events 降级源）
    monkeypatch.setattr(sources, "load_topics", lambda ts_code: ["KPL题材"])
    assert sources.collect(sources.today())[0].topics == ["KPL题材"]

    # 手工补录缺失时才用 events.db.layer
    monkeypatch.setattr(sources, "load_manual_topics", lambda: {})
    monkeypatch.setattr(sources, "load_topics", lambda ts_code: [])
    assert sources.collect(sources.today())[0].topics == ["事件题材"]


def test_collect_topics_001232_manual_overrides_stale_event_layers(monkeypatch, tmp_path):
    """001232：最新事件的 layer 是占位符、旧层是过期产业链层级 → 用手工补录的 PCB概念。"""
    path = _db(monkeypatch, tmp_path)
    _seed_prev_limit(path, "001232.SZ")
    db = tmp_path / "events.db"
    _events_db(db, [
        ("001232.SZ", "PCB覆铜板电子布涨价链延续", "2026-09-28", "** **", None, None, "m1", "m1"),
        ("001232.SZ", "旧题材", "2026-09-01", "中游制造", None, None, "m1", "m1"),
    ])
    monkeypatch.setattr(sources, "EVENTS_DB", db)
    monkeypatch.setattr(sources, "load_market_snapshot", lambda: {})
    monkeypatch.setattr(sources, "load_float_mv", lambda: {})
    monkeypatch.setattr(sources, "load_topics", lambda ts_code: [])
    monkeypatch.setattr(sources, "load_manual_topics", lambda: {"001232.SZ": ["PCB概念"]})

    assert _row_for("001232.SZ").topics == ["PCB概念"]


def test_collect_prefers_snapshot_amount(monkeypatch, tmp_path):
    """聚合层全市场快照的 amount 是「金额」列的权威来源。"""
    _db(monkeypatch, tmp_path)
    monkeypatch.setattr(
        sources,
        "load_market_snapshot",
        lambda: {"000001.SZ": {"price": 11.0, "pct_chg": 10.0, "upper_limit": 11.0, "amount": 4.2e8}},
    )
    monkeypatch.setattr(sources, "load_float_mv", lambda: {"000001.SZ": 6.0e9})
    monkeypatch.setattr(sources, "load_topics", lambda ts_code: [])
    monkeypatch.setattr(sources, "load_event_contexts", lambda codes: {})

    row = next(item for item in sources.collect(sources.today()) if item.ts_code == "000001.SZ")
    assert row.amount == 4.2e8
    assert row.float_mv == 6.0e9


def test_zero_pct_change_is_kept(monkeypatch, tmp_path):
    """涨幅 0.00% 是合法值，不能被降级链当成「无数据」丢掉。"""
    path = _db(monkeypatch, tmp_path)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO daily_limit (trade_date, ts_code, limit_type, limit_times, close, name) "
        "VALUES (?, '000001.SZ', 'U', 1, 10.0, '平安银行')",
        (sources.today(),),
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(
        sources,
        "load_market_snapshot",
        lambda: {"000001.SZ": {"price": 10.0, "pct_chg": 0.0, "upper_limit": 11.0, "pre_close": 10.0}},
    )
    monkeypatch.setattr(sources, "load_float_mv", lambda: {})
    monkeypatch.setattr(sources, "load_topics", lambda ts_code: [])
    monkeypatch.setattr(sources, "load_event_contexts", lambda codes: {})

    row = next(item for item in sources.collect(sources.today()) if item.ts_code == "000001.SZ")
    assert row.pct_chg == 0.0


# ── 盘中值来源：按来源整体切换（契约 §3「来源优先级」） ────────────────────────


def _seed_prev_limit(path: str, ts_code: str = "000001.SZ") -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT OR REPLACE INTO daily_limit (trade_date, ts_code, limit_type, limit_times, close, name) "
        "VALUES (?, ?, 'U', 1, 10.0, '平安银行')",
        (sources.today(), ts_code),
    )
    conn.commit()
    conn.close()


def _seed_stock_status(path: str, ts_code: str = "000001.SZ") -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT OR REPLACE INTO stock_status "
        "(trade_date, ts_code, price, pct_chg, upper_limit, seal_state, is_sealed, first_touch_time, first_seal_time) "
        "VALUES (?, ?, 11.0, 10.0, 11.0, '首封', 1, '09:31:00', '09:35:00')",
        (sources.today(), ts_code),
    )
    conn.commit()
    conn.close()


def _stub_sources(monkeypatch, snapshot: dict) -> None:
    monkeypatch.setattr(sources, "load_market_snapshot", lambda: snapshot)
    monkeypatch.setattr(sources, "load_float_mv", lambda: {})
    monkeypatch.setattr(sources, "load_topics", lambda ts_code: [])
    monkeypatch.setattr(sources, "load_event_contexts", lambda codes: {})


def _row_for(ts_code: str = "000001.SZ"):
    return next(item for item in sources.collect(sources.today()) if item.ts_code == ts_code)


def test_collect_falls_back_to_ths_topics(monkeypatch, tmp_path):
    """KPL / 手工 / events 都没有时，概念列用同花顺兜底。"""
    path = _db(monkeypatch, tmp_path)
    _seed_prev_limit(path)
    _stub_sources(monkeypatch, {})
    monkeypatch.setattr(sources, "load_fallback_topics", lambda codes: {"000001.SZ": ["PCB概念"]})

    assert _row_for().topics == ["PCB概念"]


def test_unusable_snapshot_price_does_not_shadow_stock_status(monkeypatch, tmp_path):
    """快照 price<=0（开盘前/竞价撮合前）时整体回落 stock_status，而不是把 0 当价格。"""
    path = _db(monkeypatch, tmp_path)
    _seed_stock_status(path)
    _stub_sources(monkeypatch, {"000001.SZ": {"price": 0.0, "pct_chg": 0.0, "upper_limit": 0.0}})

    row = _row_for()
    assert row.price == 11.0
    assert row.pct_chg == 10.0
    assert row.upper_limit == 11.0


def test_usable_snapshot_wins_for_the_whole_row(monkeypatch, tmp_path):
    """快照可用时价格/涨幅都取快照，不与 stock_status 的事件时点值混用。"""
    path = _db(monkeypatch, tmp_path)
    _seed_stock_status(path)
    _stub_sources(monkeypatch, {"000001.SZ": {"price": 10.5, "pct_chg": 5.0, "upper_limit": 11.0}})

    row = _row_for()
    assert row.price == 10.5
    assert row.pct_chg == 5.0


def test_no_usable_price_means_null_price_and_pct(monkeypatch, tmp_path):
    """两个来源都没有可用价时：最新价 null，涨幅一并置空（同源，不能只留一个）。"""
    path = _db(monkeypatch, tmp_path)
    _seed_prev_limit(path)  # 进关注集合，但没有任何盘中数据
    _stub_sources(monkeypatch, {"000001.SZ": {"price": 0.0, "pct_chg": 7.0}})

    row = _row_for()
    assert row.price is None
    assert row.pct_chg is None


def _seed_day_prices(path: str, **overrides) -> None:
    """落 stock_status 行的当日四价（open/high/low/pre_close 由 seal-signal 产出）。"""
    row = dict(price=11.0, pre_close=10.0, open=10.5, high=11.0, low=10.2)
    row.update(overrides)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT OR REPLACE INTO stock_status "
        "(trade_date, ts_code, price, pre_close, open, high, low, seal_state, is_sealed) "
        "VALUES (?, '000001.SZ', ?, ?, ?, ?, ?, '首封', 1)",
        (sources.today(), row["price"], row["pre_close"], row["open"], row["high"], row["low"]),
    )
    conn.commit()
    conn.close()


def test_build_facts_reads_day_prices_from_stock_status(monkeypatch, tmp_path):
    """当日开/高/低价唯一来源是 stock_status（全市场快照槽位不含这三项）。"""
    path = _db(monkeypatch, tmp_path)
    _seed_prev_limit(path)
    _seed_day_prices(path)
    _stub_sources(monkeypatch, {})

    row = _row_for()
    assert row.open == 10.5
    assert row.high == 11.0
    assert row.low == 10.2
    assert row.prev_close == 10.0


def test_non_positive_day_prices_become_none(monkeypatch, tmp_path):
    """stock_status 里的 0/负价是「没取到」而非价格，按缺失处理（契约 §3.1）。"""
    path = _db(monkeypatch, tmp_path)
    _seed_prev_limit(path)
    _seed_day_prices(path, open=0.0, high=-1.0, low=0.0)
    _stub_sources(monkeypatch, {})

    row = _row_for()
    assert row.open is None
    assert row.high is None
    assert row.low is None


def test_panels_trade_date_is_calendar_today(monkeypatch, tmp_path):
    """缺省交易日 = 日历今日，不理会库里已落库的其它日期（不回落到上一交易日）。"""
    path = _db(monkeypatch, tmp_path)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO daily_limit (trade_date, ts_code, limit_type, limit_times, close, name) "
        "VALUES ('20200101', '000001.SZ', 'U', 1, 10.0, 'x')"
    )
    conn.execute(
        "INSERT INTO auction_limit (trade_date, ts_code, bid_p, upper_limit) VALUES ('20200102', '000002.SZ', 11.0, 11.0)"
    )
    conn.commit()
    conn.close()

    assert sources.panels_trade_date() == sources.today()


def test_panels_trade_date_ignores_future_dates(monkeypatch, tmp_path):
    """未来日期（脏数据/节假日回补）不会影响缺省交易日。"""
    path = _db(monkeypatch, tmp_path)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO daily_limit (trade_date, ts_code, limit_type, limit_times, close, name) "
        "VALUES ('29991231', '000001.SZ', 'U', 1, 10.0, 'x')"
    )
    conn.commit()
    conn.close()

    assert sources.panels_trade_date() == sources.today()


def test_panels_trade_date_without_db_is_today(monkeypatch, tmp_path):
    monkeypatch.setenv("IMMUTABLE_DB", str(tmp_path / "missing.db"))
    assert sources.panels_trade_date() == sources.today()


def test_panels_trade_date_follows_replay(monkeypatch):
    """回放：缺省交易日 = 回放日（与写入端 signal_ingest.date 对齐）；实盘仍为日历今日。"""
    from app import state as app_state

    class _Replay:
        mode = "replay"
        date = "20261008"

    monkeypatch.setattr(app_state, "signal_ingest", _Replay())
    assert sources.panels_trade_date() == "20261008"

    class _Live:
        mode = "live"
        date = "20261008"

    monkeypatch.setattr(app_state, "signal_ingest", _Live())
    assert sources.panels_trade_date() == sources.today()


# ── 流值：当日用「流通股本 × 最新价」现算 ─────────────────────────────────────


def test_intraday_float_mv_uses_shares_times_price():
    """当日口径 = 流通股本 × 最新价；股本/现价缺失时回落基准日 circ_mv（不留空）。"""
    shares = 1940568.4991 * 1e4                      # 000001.SZ：194.06 亿股
    assert sources.intraday_float_mv(1.0, shares, 11.57) == pytest.approx(shares * 11.57)
    assert sources.intraday_float_mv(2.24e11, shares, 11.57) != 2.24e11   # 现算覆盖基准日值
    # 无现价（停牌/无快照）→ 回落基准日
    assert sources.intraday_float_mv(2.24e11, shares, None) == 2.24e11
    assert sources.intraday_float_mv(2.24e11, shares, 0.0) == 2.24e11     # 非正价按缺失
    # 无股本 → 回落基准日
    assert sources.intraday_float_mv(2.24e11, None, 11.57) == 2.24e11
    assert sources.intraday_float_mv(2.24e11, 0.0, 11.57) == 2.24e11
    # 都没有 → None（缺失不编造）
    assert sources.intraday_float_mv(None, None, 11.57) is None


def test_load_float_shares_from_hist_cache(monkeypatch):
    """流通股本（万股）× 1e4 → 股；与 load_float_mv 同源（HistCache）。"""
    from app.sector import state as sector_state
    from app.sector.hist_cache import StockHist

    hist = StockHist(
        ts_code="000001.SZ", float_mv=22452377.545, pct_chg=[0.0], amount=[0.0],
        turnover_rate_f=[0.0], float_share=1940568.4991,
    )

    class _Engine:
        hist_cache = type("_HC", (), {"data": {"000001.SZ": hist}})()

    monkeypatch.setattr(sector_state, "sector_engine", _Engine(), raising=False)
    assert sources.load_float_mv()["000001.SZ"] == pytest.approx(224523775450.0)
    assert sources.load_float_shares()["000001.SZ"] == pytest.approx(19405684991.0)

    monkeypatch.setattr(sector_state, "sector_engine", None, raising=False)
    assert sources.load_float_shares() == {}          # 无引擎 → 空（不报错）


def test_load_float_shares_ignores_non_positive(monkeypatch):
    """股本 0/缺失不放进字典（与 load_float_mv 的 `> 0` 规则一致）。"""
    from app.sector import state as sector_state
    from app.sector.hist_cache import StockHist

    def _hist(ts, share):
        return StockHist(ts_code=ts, float_mv=1.0, pct_chg=[0.0], amount=[0.0],
                         turnover_rate_f=[0.0], float_share=share)

    class _Engine:
        hist_cache = type("_HC", (), {"data": {
            "A.SZ": _hist("A.SZ", 100.0), "B.SZ": _hist("B.SZ", 0.0)}})()

    monkeypatch.setattr(sector_state, "sector_engine", _Engine(), raising=False)
    assert sources.load_float_shares() == {"A.SZ": pytest.approx(1e6)}


def test_load_prev_amount_converts_thousand_yuan_to_yuan(monkeypatch):
    """昨日成交额：Tushare ``daily.amount`` 是千元，×1e3 才是元（不是 ×1e4）。"""
    from app.sector import state as sector_state
    from app.sector.hist_cache import StockHist

    def _hist(ts, prev_amount_qian):
        return StockHist(ts_code=ts, float_mv=1.0, pct_chg=[0.0], amount=[0.0],
                         turnover_rate_f=[0.0], prev_amount=prev_amount_qian)

    class _Engine:
        hist_cache = type("_HC", (), {"data": {
            # 500000 千元 = 5.0 亿元；0/负值不入字典
            "A.SZ": _hist("A.SZ", 500000.0),
            "B.SZ": _hist("B.SZ", 0.0),
            "C.SZ": _hist("C.SZ", -1.0),
        }})()

    sources.invalidate_board_reads()
    monkeypatch.setattr(sector_state, "sector_engine", _Engine(), raising=False)
    assert sources.load_prev_amount() == {"A.SZ": pytest.approx(5e8)}


# ── 流值兜底：HistCache 缺席的票（停牌跨窗口 / 复牌首日）按 ts_code 直查 ──────


def test_with_float_fallback_fills_missing_code(monkeypatch):
    """300773 类票（HistCache 整只缺席）读时补出市值/股本，且不写入共享缓存对象。"""
    monkeypatch.setenv("BOARD_FLOAT_FALLBACK", "1")
    mv = {"000001.SZ": 2.24e11}
    shares = {"000001.SZ": 1.94e10}
    calls: list[str] = []

    def fake_load(ts_code, day=None):
        calls.append(ts_code)
        return (1.479e11, 1.0286e10)

    monkeypatch.setattr(sources, "load_prev_float", fake_load)
    out_mv, out_shares = sources.with_float_fallback(
        mv, shares, ["000001.SZ", "300773.SZ", "300773.SZ"]
    )
    assert calls == ["300773.SZ"]                       # 只查缺的，且去重
    assert out_mv["300773.SZ"] == pytest.approx(1.479e11)
    assert out_shares["300773.SZ"] == pytest.approx(1.0286e10)
    assert out_mv["000001.SZ"] == pytest.approx(2.24e11)  # 已有值不被覆盖
    assert "300773.SZ" not in mv                        # 共享缓存对象只读
    assert "300773.SZ" not in shares


def test_with_float_fallback_noop_when_nothing_missing():
    """全部命中时不复制字典（保持 _read_cached 的共享对象身份）。"""
    mv = {"000001.SZ": 1.0}
    shares = {"000001.SZ": 2.0}
    out_mv, out_shares = sources.with_float_fallback(mv, shares, ["000001.SZ"])
    assert out_mv is mv and out_shares is shares


def test_with_float_fallback_can_be_disabled(monkeypatch):
    monkeypatch.setenv("BOARD_FLOAT_FALLBACK", "0")
    monkeypatch.setattr(sources, "load_prev_float", lambda *a, **k: (1.0, 2.0))
    mv, shares = {}, {}
    out_mv, out_shares = sources.with_float_fallback(mv, shares, ["300773.SZ"])
    assert out_mv is mv and out_shares is shares


def test_query_prev_float_takes_latest_positive(monkeypatch):
    """Tushare 万元/万股 → 元/股，且取最近一条有值的行。"""
    class _Client:
        def fetch(self, api, params, fields):
            assert api == "daily_basic"
            assert params["ts_code"] == "300773.SZ"
            return [
                {"trade_date": "20260929", "circ_mv": 1488399.68, "float_share": 102861.07},
                {"trade_date": "20260930", "circ_mv": 1479142.19, "float_share": 102861.07},
            ]

    monkeypatch.setattr(sources, "_get_tushare_client", lambda: _Client())
    mv, shares = sources._query_prev_float("300773.SZ", "20261019")
    assert mv == pytest.approx(1479142.19 * 1e4)
    assert shares == pytest.approx(102861.07 * 1e4)


def test_query_prev_float_swallows_errors(monkeypatch):
    """Tushare 失败 → (None, None)，不抛给看板。"""
    class _Boom:
        def fetch(self, *a, **k):
            raise RuntimeError("tushare down")

    monkeypatch.setattr(sources, "_get_tushare_client", lambda: _Boom())
    assert sources._query_prev_float("300773.SZ", "20261019") == (None, None)


def test_load_prev_float_memoizes_per_day(monkeypatch):
    calls: list[tuple[str, str]] = []

    def fake_query(ts_code, day):
        calls.append((ts_code, day))
        return (1.0, 2.0)

    monkeypatch.setattr(sources, "_query_prev_float", fake_query)
    monkeypatch.setattr(sources, "_prev_float_memo", {})
    assert sources.load_prev_float("300773.SZ", "20261019") == (1.0, 2.0)
    assert sources.load_prev_float("300773.SZ", "20261019") == (1.0, 2.0)
    assert calls == [("300773.SZ", "20261019")]


def test_collect_accepts_strategy_score_rows(monkeypatch, tmp_path):
    """回归：strategy_score 有当日行时 collect() 不得崩。

    此前 ``collect()`` 里写的是 ``{ts for ts, _ in scores}``，而 ``load_strategy_scores``
    返回 ``{ts_code: {...}}``——迭代出来是字符串 key，解包成二元组直接 ValueError。
    该 bug 只在「当日有分」时触发（09:38 分之前 strategy_score 为空，所以一直没暴露），
    导致旧的 ``GET /board/panels``（已删除）500；SSE 路径不经过 ``collect()`` 故不受影响。
    """
    monkeypatch.setenv("QSG_SCORING_RUNTIME", "in_process")
    path = _db(monkeypatch, tmp_path)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO strategy_score (trade_date, ts_code, strategy_id, score, seal_prob, updated_at) "
        "VALUES (?, '000001.SZ', 'limit_up_v1', 88.0, 76.5, '2026-10-08T10:00:00')",
        (sources.today(),),
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(sources, "load_market_snapshot", lambda: {})
    monkeypatch.setattr(sources, "load_float_mv", lambda: {})
    monkeypatch.setattr(sources, "load_topics", lambda ts_code: [])
    monkeypatch.setattr(sources, "load_event_contexts", lambda codes: {})

    facts = sources.collect(sources.today())          # 不得抛异常
    row = next(item for item in facts if item.ts_code == "000001.SZ")   # 有分也应进关注集合
    assert row.strategy_scores == {"score": 88.0, "seal_prob": 76.5}


# ── 事件库：整表读 + 进程内 TTL 缓存（EVENTS_DB 在 NFS 上，按 code 探测 ≈20ms/码）──

_EVENT_DDL = (
    "CREATE TABLE event_stocks (code TEXT, topic_name TEXT, calendar_day TEXT, layer TEXT,"
    " reason TEXT, title TEXT, main_id TEXT, primary_main_id TEXT)"
)


def _events_db(path, rows) -> None:
    conn = sqlite3.connect(path)
    conn.execute(_EVENT_DDL)
    conn.executemany("INSERT INTO event_stocks VALUES (?,?,?,?,?,?,?,?)", rows)
    conn.commit()
    conn.close()


def _counting_sqlite(monkeypatch):
    """包装 sources.sqlite3 以统计 connect 次数（验证缓存命中）。"""

    class _Proxy:
        def __init__(self, real):
            self._real = real
            self.connects = 0

        def connect(self, *args, **kwargs):
            self.connects += 1
            return self._real.connect(*args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._real, name)

    proxy = _Proxy(sqlite3)
    monkeypatch.setattr(sources, "sqlite3", proxy)
    return proxy


def test_events_table_is_read_once_within_ttl(monkeypatch, tmp_path):
    """一拍内多次调用只读库一次（看板每拍要为 6 张表各查一次事件库）。"""
    db = tmp_path / "events.db"
    _events_db(db, [("000001.SZ", "题材A", "2026-09-15", "半导体", "行业利好", "订单事件", "m1", "m1")])
    monkeypatch.setattr(sources, "EVENTS_DB", db)
    proxy = _counting_sqlite(monkeypatch)

    first = sources.load_event_contexts(["000001.SZ"])
    second = sources.load_event_contexts(["000001.SZ", "000002.SZ"])
    assert proxy.connects == 1                       # 第 2 次命中缓存
    assert first["000001.SZ"]["reason"] == "行业利好"
    assert "000002.SZ" not in second

    monkeypatch.setattr(sources, "EVENTS_CACHE_TTL", 0.0)   # TTL 归零 → 每次重读
    monkeypatch.setattr(sources, "_events_cache", None)     # 清掉上面那次（其到期时间按 600s 写好了）
    sources.load_event_contexts(["000001.SZ"])
    sources.load_event_contexts(["000001.SZ"])
    assert proxy.connects == 3


def test_events_cache_refreshes_when_db_changes(monkeypatch, tmp_path):
    """库被更新（mtime/size 变）→ 缓存自动失效，不必等 TTL。"""
    db = tmp_path / "events.db"
    _events_db(db, [("000001.SZ", "题材A", "2026-09-15", "半导体", "行业利好", "订单事件", "m1", "m1")])
    monkeypatch.setattr(sources, "EVENTS_DB", db)
    assert sources.load_event_contexts(["000002.SZ"]) == {}

    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO event_stocks VALUES ('000002.SZ','题材B','2026-09-16','算力','公告','公告标题','m2','m2')"
    )
    conn.commit()
    conn.close()

    assert sources.load_event_contexts(["000002.SZ"])["000002.SZ"]["topics"] == ["算力"]


def test_events_keeps_codes_with_empty_fields(monkeypatch, tmp_path):
    """有行但三字段全空 → 仍要出现在返回值里（与旧实现一致，避免语义漂移）。"""
    db = tmp_path / "events.db"
    _events_db(db, [("000001.SZ", None, "2026-09-15", None, None, None, "m1", "m1")])
    monkeypatch.setattr(sources, "EVENTS_DB", db)
    assert sources.load_event_contexts(["000001.SZ"])["000001.SZ"] == {
        "topics": [], "reason": None, "news": None
    }


def test_events_placeholder_layer_is_treated_as_missing(monkeypatch, tmp_path):
    """上游 layer 占位符（** **）按 NULL 处理，不占用概念位。"""
    db = tmp_path / "events.db"
    _events_db(db, [
        ("001232.SZ", "PCB覆铜板电子布涨价链延续", "2026-09-28", "** **", None, "标题", "m1", "m1"),
        ("001232.SZ", "旧题材", "2026-09-01", "中游制造", None, None, "m1", "m1"),
    ])
    monkeypatch.setattr(sources, "EVENTS_DB", db)
    assert sources.load_event_contexts(["001232.SZ"])["001232.SZ"]["topics"] == ["中游制造"]


def test_events_prefers_newest_by_calendar_day(monkeypatch, tmp_path):
    """按 calendar_day 降序：reason/news 取最新，topics 取最近 3 个且去重。"""
    db = tmp_path / "events.db"
    _events_db(db, [
        ("000001.SZ", "旧题材", "2026-09-01", "旧层", "旧原因", "旧标题", "m1", "m1"),
        ("000001.SZ", "新题材", "2026-09-15", "新层", "新原因", "新标题", "m1", "m1"),
        ("000001.SZ", "题材C", "2026-09-10", "层C", None, None, "m1", "m1"),
        ("000001.SZ", "题材D", "2026-09-09", "层D", None, None, "m1", "m1"),
        ("000001.SZ", "题材E", "2026-09-08", "层E", None, None, "m1", "m1"),
    ])
    monkeypatch.setattr(sources, "EVENTS_DB", db)
    ctx = sources.load_event_contexts(["000001.SZ"])["000001.SZ"]
    assert ctx["reason"] == "新原因"
    assert ctx["news"].startswith("新标题")
    assert ctx["topics"] == ["新层", "层C", "层D"]


def test_events_sub_rows_are_ignored(monkeypatch, tmp_path):
    """``main_id != primary_main_id`` 的从事件不参与（只取主事件）。"""
    db = tmp_path / "events.db"
    _events_db(db, [
        ("000001.SZ", "从题材", "2026-09-15", "从层", "从原因", "从标题", "m-sub", "m-main"),
        ("000001.SZ", "主题材", "2026-09-14", "主层", "主原因", "主标题", "m-main", "m-main"),
    ])
    monkeypatch.setattr(sources, "EVENTS_DB", db)
    ctx = sources.load_event_contexts(["000001.SZ"])["000001.SZ"]
    assert ctx["reason"] == "主原因"
    assert ctx["topics"] == ["主层"]


def test_reset_board_snapshots_clears_only_given_date(monkeypatch, tmp_path):
    """回放切换：清空指定交易日的 6 张快照表，保留其它日期。"""
    path = _db(monkeypatch, tmp_path)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO first_board_auction_snapshot (trade_date, ts_code, time) VALUES ('20261009','000001.SZ','09:25:00')"
    )
    conn.execute(
        "INSERT INTO first_board_intraday_snapshot (trade_date, ts_code, time) VALUES ('20261009','000002.SZ','10:54:00')"
    )
    conn.execute(
        "INSERT INTO first_board_auction_snapshot (trade_date, ts_code, time) VALUES ('20261008','000003.SZ','09:25:00')"
    )
    conn.commit()
    conn.close()

    assert sources.reset_board_snapshots("20261009") == 2
    assert sources.reset_board_snapshots("") == 0

    conn = sqlite3.connect(path)
    assert conn.execute(
        "SELECT COUNT(*) FROM first_board_auction_snapshot WHERE trade_date='20261009'"
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM first_board_intraday_snapshot WHERE trade_date='20261009'"
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM first_board_auction_snapshot WHERE trade_date='20261008'"
    ).fetchone()[0] == 1
    conn.close()


# ── 异动原因（stock_basic.lu_desc → events.db.reason 兜底） ────────────────────


def test_load_lu_desc_reads_stock_basic(monkeypatch, tmp_path):
    """只返回 lu_desc 非空的 ts_code。"""
    path = _db(monkeypatch, tmp_path)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO stock_basic (ts_code, name, lu_desc) VALUES ('000001.SZ', '平安银行', '银行+中特估')"
    )
    conn.execute(
        "INSERT INTO stock_basic (ts_code, name, lu_desc) VALUES ('000002.SZ', '万科A', NULL)"
    )
    conn.commit()
    conn.close()
    assert sources.load_lu_desc() == {"000001.SZ": "银行+中特估"}


def test_collect_reason_prefers_lu_desc_over_events(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    _seed_prev_limit(path)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO stock_basic (ts_code, name, lu_desc) VALUES ('000001.SZ', '平安银行', '银行+中特估')"
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(sources, "load_market_snapshot", lambda: {})
    monkeypatch.setattr(sources, "load_float_mv", lambda: {})
    monkeypatch.setattr(sources, "load_topics", lambda ts_code: [])
    monkeypatch.setattr(
        sources,
        "load_event_contexts",
        lambda codes: {"000001.SZ": {"reason": "事件库原因", "news": None, "topics": []}},
    )

    assert _row_for().reason == "银行+中特估"


def test_collect_reason_falls_back_to_events(monkeypatch, tmp_path):
    """lu_desc 为空时回落 events.db.reason（契约 §2 第 3 行）。"""
    path = _db(monkeypatch, tmp_path)
    _seed_prev_limit(path)
    monkeypatch.setattr(sources, "load_market_snapshot", lambda: {})
    monkeypatch.setattr(sources, "load_float_mv", lambda: {})
    monkeypatch.setattr(sources, "load_topics", lambda ts_code: [])
    monkeypatch.setattr(
        sources,
        "load_event_contexts",
        lambda codes: {"000001.SZ": {"reason": "事件库原因", "news": None, "topics": []}},
    )

    assert _row_for().reason == "事件库原因"


# ── 帧内读取去重（read_scope） ───────────────────────────────────────────────


def test_read_scope_dedupes_only_inside_scope(monkeypatch):
    """同一帧内同一 `load_*` 只查一次库；离开作用域即丢弃帧内缓存。

    跨轮次复用由 ``_read_cached`` 负责（见下方用例），本用例关闭它。
    """
    calls: list[str] = []

    def fake_select(table, columns, where, params):
        calls.append(table)
        return []

    monkeypatch.setattr(sources, "_select", fake_select)
    monkeypatch.setattr(sources, "today", lambda: "20261016")
    monkeypatch.setattr(sources, "READ_CACHE_TTL", 0)
    monkeypatch.setattr(sources, "_read_cache", {})

    # 作用域外：直通，每次都查
    sources.load_names("20261016")
    sources.load_names("20261016")
    assert calls == ["stock_basic", "stock_basic"]

    calls.clear()
    with sources.read_scope():
        sources.load_names("20261016")
        sources.load_names("20261016")  # 命中帧内缓存
        sources.load_prev_limit("20261016")
        sources.load_prev_limit("20261016")
    assert calls == ["stock_basic", "daily_limit"]

    # 作用域结束后帧内缓存丢弃
    calls.clear()
    sources.load_names("20261016")
    assert calls == ["stock_basic"]


def test_cross_frame_cache_reused_until_invalidated(monkeypatch):
    """静态表跨轮次缓存：第一轮查库，后续各轮直接复用；写库失效后重查。"""
    calls: list[str] = []

    def fake_select(table, columns, where, params):
        calls.append(table)
        return []

    monkeypatch.setattr(sources, "_select", fake_select)
    monkeypatch.setattr(sources, "READ_CACHE_TTL", 30.0)
    monkeypatch.setitem(sources.__dict__, "_read_cache", {})
    sources.invalidate_board_reads()

    # 两轮独立取数（= 每 0.5s 的两条链路）：只有第一轮真的查库
    for _ in range(3):
        with sources.read_scope():
            sources.load_names("20261016")
            sources.load_auction("20261016")
    assert calls == ["stock_basic", "auction_limit"]

    # 写库后失效：下一轮重新查
    sources.invalidate_board_reads()
    with sources.read_scope():
        sources.load_names("20261016")
        sources.load_auction("20261016")
    assert calls == ["stock_basic", "auction_limit", "stock_basic", "auction_limit"]

    # 键包含 immutable.db 路径：换库不会命中旧值
    calls.clear()
    monkeypatch.setenv("IMMUTABLE_DB", "/tmp/other-immutable.db")
    sources.load_names("20261016")
    assert calls == ["stock_basic"]


def test_cross_frame_cache_ttl_expires(monkeypatch):
    """TTL 到点后自动重查（跨进程写库/漏挂钩子时的兜底）。"""
    calls: list[str] = []

    def fake_select(table, columns, where, params):
        calls.append(table)
        return []

    monkeypatch.setattr(sources, "_select", fake_select)
    monkeypatch.setattr(sources, "READ_CACHE_TTL", 0.05)
    monkeypatch.setitem(sources.__dict__, "_read_cache", {})

    sources.load_names("20261016")
    sources.load_names("20261016")
    assert calls == ["stock_basic"]

    import time as _time

    _time.sleep(0.08)
    sources.load_names("20261016")
    assert calls == ["stock_basic", "stock_basic"]


def test_live_memory_fallback_is_not_cached(monkeypatch):
    """库空时降级读内存实时态：不能被跨轮次缓存冻住（09:25 竞价/昨涨停仍在变）。"""
    monkeypatch.setattr(sources, "_select", lambda *a, **k: [])
    monkeypatch.setattr(sources, "today", lambda: "20261016")
    monkeypatch.setenv("IMMUTABLE_DB", "/tmp/empty-immutable.db")
    monkeypatch.setattr(sources, "READ_CACHE_TTL", 30.0)
    monkeypatch.setitem(sources.__dict__, "_read_cache", {})

    from app.market import state as market_state

    monkeypatch.setattr(market_state, "auction_snapshot", {"000001.SZ": {"bid_p": 10.0}}, raising=False)
    monkeypatch.setattr(market_state, "stock_names", {"000001.SZ": "旧名"}, raising=False)
    assert sources.load_auction("20261016")["000001.SZ"]["bid_p"] == 10.0
    assert sources.load_names("20261016")["000001.SZ"] == "旧名"

    # 内存态变了：立即看到新值（说明降级分支没被缓存）
    monkeypatch.setattr(market_state, "auction_snapshot", {"000001.SZ": {"bid_p": 11.0}}, raising=False)
    monkeypatch.setattr(market_state, "stock_names", {"000001.SZ": "新名"}, raising=False)
    assert sources.load_auction("20261016")["000001.SZ"]["bid_p"] == 11.0
    assert sources.load_names("20261016")["000001.SZ"] == "新名"

    # 而库读部分仍然被缓存（空结果也缓存：避免每轮都扫空表）
    calls: list[str] = []
    monkeypatch.setattr(sources, "_select", lambda t, *a, **k: calls.append(t) or [])
    sources.load_names("20261016")
    sources.load_names("20261016")
    assert calls == []  # 命中缓存（空结果）


def test_read_scope_is_per_thread_and_reentrant(monkeypatch):
    """帧内缓存不跨线程（看板构建在 to_thread 里跑），且可嵌套。

    关闭跨轮次缓存后测纯粹的作用域语义。
    """
    import threading

    calls: list[str] = []

    def fake_select(table, columns, where, params):
        calls.append(table)
        return []

    monkeypatch.setattr(sources, "_select", fake_select)
    monkeypatch.setattr(sources, "READ_CACHE_TTL", 0)
    monkeypatch.setattr(sources, "_read_cache", {})

    with sources.read_scope():
        sources.load_names("20261016")
        done = threading.Event()

        def worker() -> None:
            sources.load_names("20261016")  # 别的线程没有作用域 → 直通
            done.set()

        threading.Thread(target=worker).start()
        done.wait(2)
        with sources.read_scope():  # 嵌套作用域独立
            sources.load_names("20261016")
        sources.load_names("20261016")

    assert calls == ["stock_basic", "stock_basic", "stock_basic"]


def test_rank_topics_by_reason_boosts_matching_names():
    topics = ["商业航天", "毫米波雷达", "CPO", "PCB概念", "汽车电子"]
    assert sources.rank_topics_by_reason(topics, "PCB+AI服务器电源+汽车电子") == [
        "PCB概念",
        "汽车电子",
        "商业航天",
        "毫米波雷达",
        "CPO",
    ]
    # 无 reason 时保持原顺序
    assert sources.rank_topics_by_reason(topics, None) == topics
