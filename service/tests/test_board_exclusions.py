"""ST / 退市整理排除名单：名称判据、按日作用域、live/replay 取数与重试窗口。

覆盖：
- 名称双形态（ST/*ST/SST/S*ST 与 退市XX/XX退）；
- 按 trade_date 作用域（回放历史日不套用今日名单）；
- live：名称判据 ∪ stock_st；stock_st 空结果不缓存（留给 09:35 前重试）；
- replay：``bak_basic + daily − bak_basic``（退市整理期），按日期缓存；
- 监视任务：09:35 之后不再补拉；
- board 写侧/读侧：退市整理股不入表、不展示。
"""

import asyncio
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from app.board import _snapshot_common, exclusion_refresh, exclusions, first_board_auction
from app.persistence.schema import init_immutable_db

_DATE = "20260915"


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    exclusions.set_exclusions("", (), (), "")
    monkeypatch.setattr(exclusion_refresh, "_names_date", "")
    with exclusion_refresh._lock:
        exclusion_refresh._cache.clear()
        exclusion_refresh._remote_state.update(
            {
                "trade_date": "",
                "ready": False,
                "last_error": "",
                "last_try_at": "",
                "next_retry_at": "",
            }
        )
    yield
    exclusions.set_exclusions("", (), (), "")


# ── 名称判据 ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "name",
    ["ST星农", "*ST美丽", "SST前锋", "S*ST天发", "  ＊ST某某", "XD*ST传媒", "st测试"],
)
def test_classify_st(name):
    assert exclusions.classify_name(name) == "st"


@pytest.mark.parametrize("name", ["退市海润", "萃华退", "元道退", "云创退"])
def test_classify_delisting(name):
    assert exclusions.classify_name(name) == "delisting"


@pytest.mark.parametrize("name", ["巨星农牧", "平安银行", "万 科Ａ", "S佳通", "TCL科技", "", None])
def test_classify_negative(name):
    assert exclusions.classify_name(name) is None


def test_derive_exclusions():
    st, delisting = exclusions.derive_exclusions(
        {
            "603789.SH": "ST星农",
            "000010.SZ": "*ST美丽",
            "002731.SZ": "萃华退",
            "600000.SH": "浦发银行",
        }
    )
    assert st == frozenset({"603789.SH", "000010.SZ"})
    assert delisting == frozenset({"002731.SZ"})


# ── 作用域 / is_excluded ────────────────────────────────────────


def test_scope_and_is_excluded():
    exclusions.set_exclusions(_DATE, ["600000.SH"], ["600488.SH"], "test")
    assert exclusions.is_excluded("600000.SH", _DATE)  # ST
    assert exclusions.is_excluded("600488.SH", _DATE)  # 退市整理
    assert exclusions.is_excluded("830001.BJ", _DATE)  # 北交所
    assert not exclusions.is_excluded("000001.SZ", _DATE)
    # 日期不匹配 → 名单不生效（回放历史日不会套用今日名单）
    assert not exclusions.is_excluded("600000.SH", "20260916")
    assert exclusions.exclusion_sets("20260916") == (frozenset(), frozenset())


def test_set_st_codes_compat():
    """旧接口 ``set_st_codes`` 仍可用（tests/调用方兼容）。"""
    _snapshot_common.set_st_codes("20260915", ["600000.SH"])
    assert _snapshot_common.st_codes("20260915") == frozenset({"600000.SH"})
    assert _snapshot_common.delisting_codes("20260915") == frozenset()


# ── replay 取数（bak_basic + daily）─────────────────────────────


class _FakeClient:
    def __init__(self, bak, daily):
        self._bak = bak
        self._daily = daily
        self.calls: list[str] = []

    def fetch(self, api, params, fields=""):
        self.calls.append(api)
        return {"bak_basic": self._bak, "daily": self._daily}[api]

    def close(self):
        pass


def _patch_replay(monkeypatch, bak, daily) -> _FakeClient:
    client = _FakeClient(bak, daily)
    monkeypatch.setattr(exclusion_refresh, "_tushare_client", lambda: client)
    monkeypatch.setattr(
        "app.quote.trade_calendar.is_trading_day", lambda date, refresh=False: True
    )
    return client


def test_replay_uses_daily_minus_bak_for_delisting(monkeypatch):
    bak = [
        {"ts_code": "603789.SH", "name": "ST星农"},
        {"ts_code": "600000.SH", "name": "浦发银行"},
        {"ts_code": "000010.SZ", "name": "*ST美丽"},
    ]
    # bak_basic 不含退市整理期股票：当日有行情却缺席 → 退市整理
    daily = [{"ts_code": c} for c in ("603789.SH", "600000.SH", "000010.SZ", "002731.SZ")]
    client = _patch_replay(monkeypatch, bak, daily)

    snap = exclusion_refresh.refresh_for("20261028", "replay")

    assert snap["trade_date"] == "20261028"
    assert snap["st_count"] == 2
    assert snap["delisting_count"] == 1
    assert exclusions.st_codes("20261028") == frozenset({"603789.SH", "000010.SZ"})
    assert exclusions.delisting_codes("20261028") == frozenset({"002731.SZ"})
    assert client.calls == ["bak_basic", "daily"]

    # 同一日期再来一次：命中缓存，不重复触网
    exclusion_refresh.refresh_for("20261028", "replay")
    assert client.calls == ["bak_basic", "daily"]


def test_replay_non_trading_day_skips_fetch(monkeypatch):
    client = _patch_replay(monkeypatch, [], [])
    monkeypatch.setattr(
        "app.quote.trade_calendar.is_trading_day", lambda date, refresh=False: False
    )
    snap = exclusion_refresh.refresh_for("20260801", "replay")
    assert snap["st_count"] == 0 and snap["delisting_count"] == 0
    assert client.calls == []


def test_replay_fetch_failure_does_not_raise(monkeypatch):
    class _Broken:
        def fetch(self, *args, **kwargs):
            raise RuntimeError("tushare down")

        def close(self):
            pass

    monkeypatch.setattr(exclusion_refresh, "_tushare_client", lambda: _Broken())
    monkeypatch.setattr(
        "app.quote.trade_calendar.is_trading_day", lambda date, refresh=False: True
    )
    snap = exclusion_refresh.refresh_for("20261028", "replay")
    assert snap["ready"] is False
    # 失败也把日期落下来，避免监视任务每 10s 重试同一回放日
    assert exclusions.current_date() == "20261028"


# ── live 取数（名称 ∪ stock_st）─────────────────────────────────


def _patch_live(monkeypatch, names, remote_codes, error=""):
    from app.market import state as market_state

    monkeypatch.setattr(market_state, "stock_names", dict(names))
    monkeypatch.setattr(exclusion_refresh, "_refresh_names", lambda: dict(names))
    monkeypatch.setattr(
        "app.quote.trade_calendar.is_trading_day", lambda date, refresh=False: True
    )
    # 名称刷新失败时也不去读真实 DB（保持用例离线）
    monkeypatch.setattr("app.board.sources.load_names", lambda trade_date: {})
    calls: list[str] = []

    def fake_fetch(trade_date):
        calls.append(trade_date)
        return set(remote_codes), error

    monkeypatch.setattr(exclusion_refresh, "_fetch_st_codes", fake_fetch)
    return calls


def test_live_unions_names_and_stock_st(monkeypatch):
    calls = _patch_live(
        monkeypatch,
        {"603789.SH": "ST星农", "002731.SZ": "萃华退", "600000.SH": "浦发银行"},
        {"000001.SZ"},
    )
    snap = exclusion_refresh.refresh_for("20261119", "live")
    assert snap["ready"] is True
    assert exclusions.st_codes("20261119") == frozenset({"603789.SH", "000001.SZ"})
    assert exclusions.delisting_codes("20261119") == frozenset({"002731.SZ"})
    # 成功结果缓存：再次调用不重复拉 stock_st
    exclusion_refresh.refresh_for("20261119", "live")
    assert calls == ["20261119"]


def test_live_empty_stock_st_still_filters_by_name_and_retries(monkeypatch):
    calls = _patch_live(monkeypatch, {"603789.SH": "ST星农", "002731.SZ": "萃华退"}, set())
    snap = exclusion_refresh.refresh_for("20261119", "live")
    assert snap["ready"] is False  # 留给监视任务 09:35 前重试
    assert exclusions.st_codes("20261119") == frozenset({"603789.SH"})
    assert exclusions.delisting_codes("20261119") == frozenset({"002731.SZ"})
    # 空结果不缓存：下一次调用会重新拉
    exclusion_refresh.refresh_for("20261119", "live")
    assert calls == ["20261119", "20261119"]


def test_live_empty_result_never_overwrites_existing(monkeypatch):
    exclusions.set_exclusions("20261119", ["600000.SH"], ["600488.SH"], "earlier")
    _patch_live(monkeypatch, {}, set())
    exclusion_refresh.refresh_for("20261119", "live")
    assert exclusions.st_codes("20261119") == frozenset({"600000.SH"})
    assert exclusions.delisting_codes("20261119") == frozenset({"600488.SH"})


# ── 监视任务：09:35 之后不再补拉 ────────────────────────────────


@pytest.mark.asyncio
async def test_watch_stops_retry_after_deadline(monkeypatch):
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(exclusion_refresh, "WATCH_INTERVAL_S", 0.001)
    monkeypatch.setattr(exclusion_refresh, "RETRY_INTERVAL_EARLY_S", 0.0)
    monkeypatch.setattr(exclusion_refresh, "current_scope", lambda: ("20261119", "live"))
    monkeypatch.setattr(
        exclusion_refresh,
        "_now",
        lambda: datetime(2026, 11, 19, 9, 40, tzinfo=ZoneInfo("Asia/Shanghai")),
    )

    def fake_refresh(date, mode="live"):
        calls.append((date, mode))
        return exclusion_refresh.snapshot()

    monkeypatch.setattr(exclusion_refresh, "refresh_for", fake_refresh)
    exclusions.set_exclusions("20261119", ["600000.SH"], (), "test")
    with exclusion_refresh._lock:
        exclusion_refresh._remote_state.update({"trade_date": "20261119", "ready": False})

    task = asyncio.create_task(exclusion_refresh.watch_forever())
    await asyncio.sleep(0.05)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert calls == []


@pytest.mark.asyncio
async def test_watch_retries_before_deadline(monkeypatch):
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(exclusion_refresh, "WATCH_INTERVAL_S", 0.001)
    monkeypatch.setattr(exclusion_refresh, "RETRY_INTERVAL_EARLY_S", 0.0)
    monkeypatch.setattr(exclusion_refresh, "RETRY_INTERVAL_LATE_S", 0.0)
    monkeypatch.setattr(exclusion_refresh, "current_scope", lambda: ("20261119", "live"))
    monkeypatch.setattr(
        exclusion_refresh,
        "_now",
        lambda: datetime(2026, 11, 19, 9, 10, tzinfo=ZoneInfo("Asia/Shanghai")),
    )

    def fake_refresh(date, mode="live"):
        calls.append((date, mode))
        return exclusion_refresh.snapshot()

    monkeypatch.setattr(exclusion_refresh, "refresh_for", fake_refresh)
    exclusions.set_exclusions("20261119", ["600000.SH"], (), "test")
    with exclusion_refresh._lock:
        exclusion_refresh._remote_state.update({"trade_date": "20261119", "ready": False})

    task = asyncio.create_task(exclusion_refresh.watch_forever())
    await asyncio.sleep(0.05)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert calls and all(item == ("20261119", "live") for item in calls)


# ── board 写侧 / 读侧 ──────────────────────────────────────────


def _db(monkeypatch, tmp_path) -> str:
    path = str(tmp_path / "immutable.db")
    init_immutable_db(path)
    monkeypatch.setenv("IMMUTABLE_DB", path)
    return path


def _ns(hour: int, minute: int, second: int = 0) -> int:
    return (hour * 3600 + minute * 60 + second) * 1_000_000_000


def _snap(ns: int, price: float = 5.9, pre_close: float = 5.36, upper: float = 5.9) -> dict:
    return {
        "tick_time_ns": ns,
        "price": price,
        "pre_close": pre_close,
        "amount": 1.0e7,
        "bid_p1": price,
        "upper_limit": upper,
        "bid_v1": 1000,
    }


def test_write_side_excludes_delisting(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    exclusions.set_exclusions(_DATE, [], ["600488.SH"], "test")
    first_board_auction.update_snapshot(
        _DATE,
        {"600488.SH": _snap(_ns(9, 25)), "600000.SH": _snap(_ns(9, 25))},
    )
    conn = sqlite3.connect(path)
    codes = {row[0] for row in conn.execute("SELECT ts_code FROM first_board_auction_snapshot")}
    conn.close()
    assert codes == {"600000.SH"}


def test_build_rows_excludes_delisting(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    conn = sqlite3.connect(path)
    conn.executemany(
        "INSERT INTO first_board_auction_snapshot "
        "(trade_date, ts_code, time, pct_chg, amount, price, auction_pct, auction_amount) "
        "VALUES (?,?,?,?,?,?,?,?)",
        [
            (_DATE, "600000.SH", "09:25:00", 10.0, 1.0e7, 11.0, 10.0, 1.0e7),
            (_DATE, "600488.SH", "09:25:00", 10.0, 1.0e7, 11.0, 10.0, 1.0e7),
        ],
    )
    conn.executemany(
        "INSERT INTO strategy_score "
        "(trade_date, ts_code, strategy_id, score, seal_prob, updated_at, release_id) "
        "VALUES (?,?,?,?,?,?,'test-release')",
        [(_DATE, code, "limit_up_v1", 50.0, 0.9, "2026-09-15T10:00:00+08:00")
         for code in ("600000.SH", "600488.SH")],
    )
    conn.commit()
    conn.close()
    exclusions.set_exclusions(_DATE, [], ["600488.SH"], "test")
    rows = first_board_auction.build_rows(_DATE)
    assert [row["row_id"] for row in rows] == ["600000.SH"]


def test_live_names_refresh_on_date_change(monkeypatch):
    """跨日（服务不重启）必须重拉名称：新戴帽股票不能漏。"""
    from app.market import state as market_state

    monkeypatch.setattr(market_state, "stock_names", {"600000.SH": "浦发银行"})
    monkeypatch.setattr(exclusion_refresh, "_names_date", "20261118")
    monkeypatch.setattr(
        exclusion_refresh, "_refresh_names", lambda: {"603789.SH": "ST星农"}
    )
    names = exclusion_refresh._live_names("20261119")
    assert names == {"603789.SH": "ST星农"}
    assert exclusion_refresh._names_date == "20261119"


def test_live_non_trading_day_skips_fetch(monkeypatch):
    monkeypatch.setattr(
        "app.quote.trade_calendar.is_trading_day", lambda date, refresh=False: False
    )
    calls: list[str] = []

    def fake_fetch(trade_date):
        calls.append(trade_date)
        return set(), ""

    monkeypatch.setattr(exclusion_refresh, "_fetch_st_codes", fake_fetch)
    snap = exclusion_refresh.refresh_for("20261121", "live")
    assert calls == []
    assert snap["ready"] is True


@pytest.mark.asyncio
async def test_watch_refreshes_on_date_change(monkeypatch):
    """回放切日 / live 跨日：已应用名单的日期变化即重算（缓存命中则不触网）。"""
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(exclusion_refresh, "WATCH_INTERVAL_S", 0.001)
    monkeypatch.setattr(exclusion_refresh, "current_scope", lambda: ("20261120", "replay"))

    def fake_refresh(date, mode="live"):
        calls.append((date, mode))
        exclusions.set_exclusions(date, ["600000.SH"], (), "test")  # 模拟实际落库
        return exclusion_refresh.snapshot()

    monkeypatch.setattr(exclusion_refresh, "refresh_for", fake_refresh)
    exclusions.set_exclusions("20261119", ["600000.SH"], (), "test")

    task = asyncio.create_task(exclusion_refresh.watch_forever())
    await asyncio.sleep(0.03)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert calls == [("20261120", "replay")]
