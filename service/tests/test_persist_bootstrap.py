"""盘前 / 竞价 / 策略打分的落库与读回（看板列 4/5/7/8/9/12/13 的产出落地）。"""

import sqlite3

from app.board import sources
from app.market import context
from app.market import auction, state as market_state
from app.persistence.persist_bootstrap import (
    persist_auction_snapshot,
    persist_daily_limit,
    persist_lu_desc,
    persist_stock_basic,
)
from app.persistence.persist_strategy import persist_strategy_scores
from app.persistence.schema import init_immutable_db
from app.quote.models import QuoteTick


def _db(monkeypatch, tmp_path) -> str:
    path = str(tmp_path / "immutable.db")
    init_immutable_db(path)
    monkeypatch.setenv("IMMUTABLE_DB", path)
    return path


def _tick(**overrides) -> QuoteTick:
    data = dict(
        code="000001",
        time="09:25:00.000",
        price=11.0,
        pre_close=10.0,
        open=0.0,
        high=0.0,
        low=0.0,
        upper_limit=11.0,
        lower_limit=9.0,
        recv_idx=1,
        acc_volume=800000,
        acc_turover=8800000.0,
        bid_p1=11.0,
        bid_v1=5000,
    )
    data.update(overrides)
    return QuoteTick(**data)


def test_persist_daily_limit_writes_limit_and_consecutive_board(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    rows = [
        {"ts_code": "000001.SZ", "name": "平安银行", "close": 10.0, "limit": "U", "limit_times": 2},
        {"ts_code": "000002.SZ", "name": "万科A", "close": 8.0, "limit": "D", "limit_times": 0},
    ]
    assert persist_daily_limit(rows, "20260915", path) == 2

    conn = sqlite3.connect(path)
    limit_rows = conn.execute(
        "SELECT ts_code, limit_type, limit_times FROM daily_limit WHERE trade_date='20260915' ORDER BY ts_code"
    ).fetchall()
    stage_rows = conn.execute("SELECT ts_code, stage FROM consecutive_board").fetchall()
    conn.close()
    assert limit_rows == [("000001.SZ", "U", 2), ("000002.SZ", "D", 0)]
    assert stage_rows == [("000001.SZ", "昨日2板")]


def test_persist_stock_basic_writes_names(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    assert persist_stock_basic([{"ts_code": "000001.SZ", "name": "平安银行"}], path) == 1
    assert sources.load_names("20260915") == {"000001.SZ": "平安银行"}


def test_persist_lu_desc_updates_only_matching_rows(monkeypatch, tmp_path):
    """只 UPDATE 命中行：不在基础表里的忽略，空值跳过。"""
    path = _db(monkeypatch, tmp_path)
    persist_stock_basic(
        [{"ts_code": "000001.SZ", "name": "平安银行"}, {"ts_code": "000002.SZ", "name": "万科A"}],
        path,
    )
    assert persist_lu_desc(
        [
            {"ts_code": "000001.SZ", "lu_desc": "银行+中特估"},
            {"ts_code": "603999.SH", "lu_desc": "不在基础表"},
            {"ts_code": "000002.SZ", "lu_desc": ""},
        ],
        path,
    ) == 1

    conn = sqlite3.connect(path)
    rows = conn.execute("SELECT ts_code, lu_desc FROM stock_basic ORDER BY ts_code").fetchall()
    conn.close()
    assert rows == [("000001.SZ", "银行+中特估"), ("000002.SZ", None)]


def test_persist_stock_basic_keeps_existing_lu_desc(monkeypatch, tmp_path):
    """每日名称刷新不得清空异动原因（upsert 不是 INSERT OR REPLACE）。"""
    path = _db(monkeypatch, tmp_path)
    persist_stock_basic([{"ts_code": "000001.SZ", "name": "平安银行"}], path)
    persist_lu_desc([{"ts_code": "000001.SZ", "lu_desc": "银行+中特估"}], path)

    persist_stock_basic(
        [{"ts_code": "000001.SZ", "name": "平安银行", "industry": "银行"}], path
    )
    assert sources.load_lu_desc() == {"000001.SZ": "银行+中特估"}


def test_replay_context_persists_prev_limit_under_trade_date(monkeypatch, tmp_path):
    """回放加载的昨日涨停按「回放当日」落库，看板按该日能查到连板天数。"""
    _db(monkeypatch, tmp_path)
    monkeypatch.setattr(
        market_state,
        "prev_limit_up",
        {"000001.SZ": {"ts_code": "000001.SZ", "limit_times": 2}},
        raising=False,
    )

    context._persist_daily_limit("20260916")
    stored = sources.load_prev_limit("20260916")
    assert stored["000001.SZ"]["limit_times"] == 2
    assert stored["000001.SZ"]["limit_type"] == "U"
    assert sources.load_prev_limit("20260915") == {}


def test_persist_auction_snapshot_is_readable_by_board(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    snapshots = {
        "000001.SZ": {
            "bid_p": 11.0,
            "bid_v": 5000,
            "upper_limit": 11.0,
            "time": "09:25:00",
            "pre_close": 10.0,
            "pct_chg": 10.0,
            "amount": 8800000.0,
        }
    }
    assert persist_auction_snapshot(snapshots, "20260915", path) == 1

    auction_row = sources.load_auction("20260915")["000001.SZ"]
    assert auction_row["pct_chg"] == 10.0
    assert auction_row["amount"] == 8800000.0


def test_persist_strategy_scores_is_readable_by_board(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    records = [
        {"ts_code": "000001.SZ", "strategy_id": "limit_up_v1", "score": 91.0, "seal_prob": 80.0},
    ]
    assert persist_strategy_scores(records, "20260915", path) == 1

    # 读侧按 (trade_date, ts_code, limit_up_v1) 匹配
    scores = sources.load_strategy_scores("20260915")
    assert scores["000001.SZ"] == {"score": 91.0, "seal_prob": 80.0}


def test_record_and_flush_auction_snapshot(monkeypatch, tmp_path):
    """09:25 tick 采集竞价快照 → 09:30 后落库一次。"""
    path = _db(monkeypatch, tmp_path)
    monkeypatch.setattr(market_state, "auction_snapshot", {}, raising=False)
    monkeypatch.setattr(auction, "_flushed_dates", set())

    auction.record_auction_snapshot(_tick(), "20260915")
    snapshot = market_state.auction_snapshot["000001.SZ"]
    assert snapshot["pct_chg"] == 10.0
    assert snapshot["amount"] == 8800000.0
    # 09:25 撮合价（= 开盘价）：盘中池"开盘即涨停"排除判据用
    assert snapshot["open_price"] == 11.0

    # 09:30 后触发落库，且只落一次
    auction.record_auction_snapshot(_tick(time="09:30:00.000"), "20260915")
    auction.record_auction_snapshot(_tick(time="09:31:00.000"), "20260915")

    conn = sqlite3.connect(path)
    count, open_price, bid_p = conn.execute(
        "SELECT COUNT(*), MAX(open_price), MAX(bid_p) FROM auction_limit WHERE trade_date='20260915'"
    ).fetchone()
    conn.close()
    assert count == 1
    assert open_price == 11.0   # 撮合价
    assert bid_p == 11.0        # 买一价（两个事实分开存）


def test_auction_snapshot_open_price_null_without_match(monkeypatch, tmp_path):
    """无撮合价时 `open_price` 记 NULL（不拿买一价冒充）；`pct_chg` 口径不变。"""
    path = _db(monkeypatch, tmp_path)
    monkeypatch.setattr(market_state, "auction_snapshot", {}, raising=False)
    monkeypatch.setattr(auction, "_flushed_dates", set())

    auction.record_auction_snapshot(_tick(price=0.0), "20260915")
    snapshot = market_state.auction_snapshot["000001.SZ"]
    assert snapshot["open_price"] is None
    assert snapshot["pct_chg"] == 10.0  # 回落买一价的既有口径

    auction.record_auction_snapshot(_tick(price=0.0, time="09:30:00.000"), "20260915")
    conn = sqlite3.connect(path)
    open_price = conn.execute(
        "SELECT open_price FROM auction_limit WHERE trade_date='20260915'"
    ).fetchone()[0]
    conn.close()
    assert open_price is None


def test_auction_recording_ignores_ticks_outside_window(monkeypatch, tmp_path):
    _db(monkeypatch, tmp_path)
    monkeypatch.setattr(market_state, "auction_snapshot", {}, raising=False)
    monkeypatch.setattr(auction, "_flushed_dates", set())

    auction.record_auction_snapshot(_tick(time="09:20:00.000"), "20260915")
    assert market_state.auction_snapshot == {}
