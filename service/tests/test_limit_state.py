"""stock_last_limit：按股票维护“最近实际交易日是否涨停”（跳过停牌）。"""
import sqlite3

import pytest

from app import state as app_state
from app.board import consecutive_intraday, first_board_intraday
from app.market import context, limit_state, state as market_state, tushare_remote
from app.persistence.schema import init_immutable_db

DATES = ["20261110", "20261109", "20261106", "20261105", "20261102"]
DAILY = {
    "20261110": {"002623.SZ", "000520.SZ", "600000.SH"},
    "20261109": {"000520.SZ", "600000.SH", "600003.SH", "000595.SZ"},
    "20261106": set(),
    "20261105": set(),
    "20261102": {"002623.SZ"},
}
LIMITS = {
    "20261110": {"002623.SZ": "U", "000520.SZ": "D"},
    "20261109": {"600000.SH": "U", "600003.SH": "U", "000520.SZ": "D", "000595.SZ": "Z"},
    "20261102": {"002623.SZ": "U"},
}
STOCKS = [
    {"ts_code": "002623.SZ", "name": "亚玛顿", "list_date": "20111013"},
    {"ts_code": "000520.SZ", "name": "凤凰航运", "list_date": "19960101"},
    {"ts_code": "600000.SH", "name": "浦发银行", "list_date": "19991110"},
    {"ts_code": "600003.SH", "name": "停牌 carry", "list_date": "19960101"},
    {"ts_code": "000595.SZ", "name": "宝塔实业", "list_date": "19960101"},
    {"ts_code": "600002.SH", "name": "长期停牌", "list_date": "19960101"},
    {"ts_code": "688827.SH", "name": "N钶锐", "list_date": "20261110"},
]


@pytest.fixture()
def fake_tushare(monkeypatch):
    limit_state.clear_state_cache()
    def _trade_dates(start, end):
        return sorted(
            (d for d in DATES if start <= d <= end),
            reverse=True,
        )

    monkeypatch.setattr(tushare_remote, "fetch_stock_basic_listed", lambda: list(STOCKS))
    monkeypatch.setattr(tushare_remote, "fetch_trade_dates", _trade_dates)
    monkeypatch.setattr(
        tushare_remote,
        "fetch_daily_codes",
        lambda d: [{"ts_code": code} for code in DAILY.get(d, set())],
    )
    monkeypatch.setattr(
        tushare_remote,
        "fetch_limit_up_codes",
        lambda d: [
            {"ts_code": code, "limit": limit}
            for code, limit in LIMITS.get(d, {}).items()
        ],
    )


@pytest.fixture()
def db_path(tmp_path, monkeypatch):
    path = str(tmp_path / "immutable.db")
    init_immutable_db(path)
    monkeypatch.setenv("IMMUTABLE_DB", path)
    return path


def test_schema_creates_stock_last_limit(db_path):
    conn = sqlite3.connect(db_path)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(stock_last_limit)")}
    meta_columns = {row[1] for row in conn.execute("PRAGMA table_info(sync_meta)")}
    conn.close()
    assert columns == {"ts_code", "last_trade_date", "is_limit_up", "source", "updated_at"}
    assert meta_columns == {"key", "value", "updated_at"}


def test_resolve_as_of_skips_suspension_and_handles_dz(fake_tushare, db_path):
    stats = limit_state.resolve_as_of("20261109", db_path, lookback_days=5)

    states = limit_state.load_states(db_path)
    assert len(states) == 7
    # 11/09 停牌，回看到 11/02 涨停
    assert states["002623.SZ"] == {
        "ts_code": "002623.SZ",
        "last_trade_date": "20261102",
        "is_limit_up": 1,
        "source": "lookback",
        "updated_at": states["002623.SZ"]["updated_at"],
    }
    # D / Z 都不算涨停
    assert states["000520.SZ"]["last_trade_date"] == "20261109"
    assert states["000520.SZ"]["is_limit_up"] == 0
    assert states["000595.SZ"]["is_limit_up"] == 0
    # 正常涨停
    assert states["600000.SH"]["is_limit_up"] == 1
    # 尚未上市 / 回看窗口内找不到
    assert states["688827.SH"]["is_limit_up"] is None
    assert states["688827.SH"]["source"] == "not_listed"
    assert states["600002.SH"]["is_limit_up"] is None
    assert states["600002.SH"]["source"] == "unknown"

    assert stats["effective_date"] == "20261109"
    assert stats["listed"] == 6
    assert stats["not_listed"] == 1
    assert stats["traded"] == 4
    assert stats["resolved_lookback"] == 1
    assert stats["unresolved"] == 1
    assert stats["max_lookback_days"] == 3
    assert stats["limit_up"] == 3
    assert limit_state.get_meta(limit_state.META_STATE_AS_OF, db_path) == "20261109"


def test_resolve_as_of_lookback_limit_marks_unknown(fake_tushare, db_path):
    stats = limit_state.resolve_as_of("20261109", db_path, lookback_days=1)

    states = limit_state.load_states(db_path)
    assert states["002623.SZ"]["is_limit_up"] is None
    assert states["002623.SZ"]["source"] == "unknown"
    assert stats["resolved_lookback"] == 0
    assert stats["unresolved"] == 2


def test_update_one_day_carries_suspended_and_updates_traded(fake_tushare, db_path):
    limit_state.resolve_as_of("20261109", db_path, lookback_days=5)
    stats = limit_state.update_one_day("20261110", db_path)

    states = limit_state.load_states(db_path)
    # 11/10 复牌涨停：状态更新为 11/10
    assert states["002623.SZ"]["last_trade_date"] == "20261110"
    assert states["002623.SZ"]["is_limit_up"] == 1
    # 11/10 跌停：0
    assert states["000520.SZ"]["last_trade_date"] == "20261110"
    assert states["000520.SZ"]["is_limit_up"] == 0
    # 11/10 交易但没涨停：昨日 U → 今天必须清成 0
    assert states["600000.SH"]["last_trade_date"] == "20261110"
    assert states["600000.SH"]["is_limit_up"] == 0
    # 11/10 没交易：carry 11/09 的涨停
    assert states["600003.SH"]["last_trade_date"] == "20261109"
    assert states["600003.SH"]["is_limit_up"] == 1

    assert stats["updated"] == 3
    assert stats["limit_up"] == 1
    assert limit_state.get_meta(limit_state.META_STATE_AS_OF, db_path) == "20261110"


def test_maintain_as_of_incremental_and_idempotent(fake_tushare, db_path):
    limit_state.resolve_as_of("20261109", db_path, lookback_days=5)

    stats = limit_state.maintain_as_of("20261110", db_path)
    assert stats["mode"] == "incremental"
    assert stats["days"] == ["20261110"]
    assert limit_state.load_state("002623.SZ", db_path)["is_limit_up"] == 1

    again = limit_state.maintain_as_of("20261110", db_path)
    assert again["mode"] == "up_to_date"

    ahead = limit_state.maintain_as_of("20261109", db_path)
    assert ahead["mode"] == "ahead"


def test_update_one_day_rejects_non_trading_day(fake_tushare, db_path):
    limit_state.resolve_as_of("20261109", db_path, lookback_days=5)
    with pytest.raises(limit_state.LimitStateError):
        limit_state.update_one_day("20261108", db_path)


def test_board_pools_use_is_limit_up_and_unknown(monkeypatch, db_path):
    """live 表：0=首板池，1=连板池，None=两边都不进。"""
    monkeypatch.setattr(
        market_state,
        "prev_limit_state",
        {"600001.SH": 0, "600002.SH": 1, "600003.SH": None},
    )
    monkeypatch.setattr(market_state, "prev_limit_state_date", "20260914")
    at_limit = {
        "tick_time_ns": (10 * 3600) * 1_000_000_000,
        "price": 11.0,
        "pre_close": 10.0,
        "amount": 1.0e8,
        "upper_limit": 11.0,
    }
    snapshots = {code: at_limit for code in ("600001.SH", "600002.SH", "600003.SH")}

    first_board_intraday.update_snapshot("20260915", snapshots)
    consecutive_intraday.update_snapshot("20260915", snapshots)

    import sqlite3

    conn = sqlite3.connect(db_path)
    first = {row[0] for row in conn.execute(
        "SELECT ts_code FROM first_board_intraday_snapshot WHERE trade_date='20260915'"
    )}
    consec = {row[0] for row in conn.execute(
        "SELECT ts_code FROM consecutive_intraday_snapshot WHERE trade_date='20260915'"
    )}
    conn.close()
    assert first == {"600001.SH"}
    assert consec == {"600002.SH"}


def test_build_limit_state_map_is_read_only(fake_tushare, db_path):
    """只读 resolver：002623 回看到 11/02 涨停；不得写 stock_last_limit。"""
    state_map = limit_state.build_limit_state_map("20261109", lookback_days=5)

    assert state_map["002623.SZ"] == 1
    assert state_map["600000.SH"] == 1
    assert state_map["000520.SZ"] == 0
    assert state_map["688827.SH"] is None

    import sqlite3

    conn = sqlite3.connect(db_path)
    total = conn.execute("SELECT COUNT(*) FROM stock_last_limit").fetchone()[0]
    conn.close()
    assert total == 0


def test_replay_context_uses_resolver_when_table_as_of_differs(
    fake_tushare, db_path, monkeypatch
):
    """回放 11/10：表是 11/10，不等于 as_of 11/09 → 走只读 resolver。"""
    monkeypatch.setattr(context, "load_stock_names", lambda: None)
    monkeypatch.setattr(context, "prev_trade_date", lambda d: "20261109")
    monkeypatch.setattr(context, "load_prev_limit", lambda d: {})
    monkeypatch.setattr(context, "_persist_daily_limit", lambda d: None)
    monkeypatch.setattr(context, "_rebuild_sector_engine", lambda d: None)
    monkeypatch.setattr(limit_state, "get_meta", lambda key, db_path=None: "20261110")
    monkeypatch.setattr(
        limit_state,
        "build_limit_state_map",
        lambda as_of, lookback_days=60: {"002623.SZ": 1, "000520.SZ": 0},
    )
    monkeypatch.setattr(market_state, "prev_limit_state", {})
    monkeypatch.setattr(market_state, "prev_limit_state_date", "")

    context.load_for_trade_date("20261110")

    assert market_state.prev_limit_state == {"002623.SZ": 1, "000520.SZ": 0}
    assert market_state.prev_limit_state_date == "20261109"


def test_replay_context_fast_path_uses_table_when_as_of_matches(
    fake_tushare, db_path, monkeypatch
):
    """回放 11/11：表 state_as_of=11/10 == as_of → 直接读表，不跑 resolver。"""
    monkeypatch.setattr(context, "load_stock_names", lambda: None)
    monkeypatch.setattr(context, "prev_trade_date", lambda d: "20261110")
    monkeypatch.setattr(context, "load_prev_limit", lambda d: {})
    monkeypatch.setattr(context, "_persist_daily_limit", lambda d: None)
    monkeypatch.setattr(context, "_rebuild_sector_engine", lambda d: None)
    monkeypatch.setattr(limit_state, "get_meta", lambda key, db_path=None: "20261110")
    monkeypatch.setattr(
        limit_state, "load_limit_up_map", lambda db_path=None: {"002623.SZ": 1}
    )

    def _boom(*args, **kwargs):
        raise AssertionError("fast path 不应调用 build_limit_state_map")

    monkeypatch.setattr(limit_state, "build_limit_state_map", _boom)
    monkeypatch.setattr(market_state, "prev_limit_state", {})
    monkeypatch.setattr(market_state, "prev_limit_state_date", "")

    context.load_for_trade_date("20261111")

    assert market_state.prev_limit_state == {"002623.SZ": 1}
    assert market_state.prev_limit_state_date == "20261110"
