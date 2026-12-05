"""看板实时列缓存（board/value_cache）单元测试。

覆盖：日期隔离、帧内快照一致、下一帧跟随 tick_cache、惰性回填自 tick_cache、
无帧上下文时直读、clear 后重取、字段级回落规则（0 价 / 缺失成交额）。
"""

import pytest

from app.board import value_cache
from app.market import state as market_state
from app.market.snapshot import TickSnapshotCache


def _cache_with(ts_code: str, price: float, pct: float, amount: float) -> TickSnapshotCache:
    cache = TickSnapshotCache()
    snap = cache.get_or_create(ts_code)
    snap.price = price
    snap.pct_chg = pct
    snap.amount = amount
    return cache


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    value_cache.clear()
    value_cache.set_active_date("")
    monkeypatch.setattr(market_state, "tick_cache", TickSnapshotCache())
    yield
    value_cache.clear()
    value_cache.set_active_date("")


def test_miss_without_active_date(monkeypatch):
    """实时链路没起来（没有摄入日）时一律 miss → 读库。"""
    monkeypatch.setattr(market_state, "tick_cache", _cache_with("600000.SH", 10.5, 5.0, 1e8))
    assert value_cache.get("600000.SH", "20261201") is None


def test_lazy_fill_from_tick_cache(monkeypatch):
    monkeypatch.setattr(market_state, "tick_cache", _cache_with("600000.SH", 10.5, 5.0, 1e8))
    value_cache.set_active_date("20261201")
    assert value_cache.get("600000.SH", "20261201") == (10.5, 5.0, 1e8)


def test_hit_stays_stable_within_frame(monkeypatch):
    """同一帧内复用第一次取到的 tick：一张帧里 6 张表的价格必须一致。"""
    cache = _cache_with("600000.SH", 10.5, 5.0, 1e8)
    monkeypatch.setattr(market_state, "tick_cache", cache)
    value_cache.set_active_date("20261201")
    value_cache.begin_frame()
    assert value_cache.get("600000.SH", "20261201") == (10.5, 5.0, 1e8)

    # 帧构建途中来了新 tick：本帧不跟着变（否则同帧不同表会读到不同价）
    snap = cache.get("600000.SH")
    snap.price, snap.pct_chg, snap.amount = 11.0, 10.0, 2e8
    assert value_cache.get("600000.SH", "20261201") == (10.5, 5.0, 1e8)


def test_next_frame_follows_tick_cache(monkeypatch):
    """下一帧必须重取 tick_cache：展示值跟 0.5s 推帧节奏走，不被 5s 落库周期冻住。"""
    cache = _cache_with("600000.SH", 10.5, 5.0, 1e8)
    monkeypatch.setattr(market_state, "tick_cache", cache)
    value_cache.set_active_date("20261201")

    value_cache.begin_frame()
    assert value_cache.get("600000.SH", "20261201") == (10.5, 5.0, 1e8)

    snap = cache.get("600000.SH")
    snap.price, snap.pct_chg, snap.amount = 11.0, 10.0, 2e8
    assert value_cache.get("600000.SH", "20261201") == (10.5, 5.0, 1e8)  # 仍在本帧

    value_cache.begin_frame()  # 下一帧
    assert value_cache.get("600000.SH", "20261201") == (11.0, 10.0, 2e8)


def test_no_frame_context_reads_through(monkeypatch):
    """没有帧上下文（build_rows 被单独调用）时直读 tick_cache，不缓存也不报错。"""
    cache = _cache_with("600000.SH", 10.5, 5.0, 1e8)
    monkeypatch.setattr(market_state, "tick_cache", cache)
    value_cache.set_active_date("20261201")
    value_cache.clear()  # 确保不在帧内

    assert value_cache.get("600000.SH", "20261201") == (10.5, 5.0, 1e8)
    snap = cache.get("600000.SH")
    snap.price, snap.pct_chg, snap.amount = 11.0, 10.0, 2e8
    assert value_cache.get("600000.SH", "20261201") == (11.0, 10.0, 2e8)


def test_history_date_always_miss(monkeypatch):
    """看历史日期时不注入当前摄入日的实时值。"""
    monkeypatch.setattr(market_state, "tick_cache", _cache_with("600000.SH", 10.5, 5.0, 1e8))
    value_cache.set_active_date("20261202")
    assert value_cache.get("600000.SH", "20261201") is None


def test_clear_drops_frame_entries(monkeypatch):
    monkeypatch.setattr(market_state, "tick_cache", _cache_with("600000.SH", 10.5, 5.0, 1e8))
    value_cache.set_active_date("20261201")
    value_cache.begin_frame()
    assert value_cache.get("600000.SH", "20261201") is not None
    assert value_cache.stats()["entries"] == 1
    value_cache.clear()
    assert value_cache.stats()["entries"] == 0
    # 清空后直读（不再当帧缓存），读侧不会因此变空
    assert value_cache.get("600000.SH", "20261201") == (10.5, 5.0, 1e8)


def test_active_date_change_drops_frame(monkeypatch):
    monkeypatch.setattr(market_state, "tick_cache", _cache_with("600000.SH", 10.5, 5.0, 1e8))
    value_cache.set_active_date("20261201")
    value_cache.begin_frame()
    value_cache.get("600000.SH", "20261201")
    assert value_cache.stats()["entries"] == 1
    value_cache.set_active_date("20261202")
    assert value_cache.stats()["entries"] == 0


def test_pick_prefers_live_values(monkeypatch):
    monkeypatch.setattr(market_state, "tick_cache", _cache_with("600000.SH", 10.5, 5.0, 1e8))
    value_cache.set_active_date("20261201")
    assert value_cache.pick("600000.SH", "20261201", 9.0, 1.0, 5e7) == (10.5, 5.0, 1e8)


def test_pick_falls_back_when_cache_misses(monkeypatch):
    value_cache.clear()
    value_cache.set_active_date("20261201")
    assert value_cache.pick("600000.SH", "20261201", 9.0, 1.0, 5e7) == (9.0, 1.0, 5e7)


def test_pick_ignores_zero_price(monkeypatch):
    """竞价前 tick_cache 价为 0：价格与涨幅都回落库值，成交额仍可用。"""
    monkeypatch.setattr(market_state, "tick_cache", _cache_with("600000.SH", 0.0, 0.0, 0.0))
    value_cache.set_active_date("20261201")
    assert value_cache.pick("600000.SH", "20261201", 9.0, 1.0, 5e7) == (9.0, 1.0, 0.0)


def test_pick_keeps_stored_amount_when_live_missing(monkeypatch):
    cache = TickSnapshotCache()
    snap = cache.get_or_create("600000.SH")
    snap.price, snap.pct_chg = 10.5, 5.0  # amount 未赋值 → 0.0
    monkeypatch.setattr(market_state, "tick_cache", cache)
    value_cache.set_active_date("20261201")
    assert value_cache.pick("600000.SH", "20261201", 9.0, 1.0, 5e7) == (10.5, 5.0, 0.0)


# ── build_rows 集成：缓存覆盖落库三列（价格/涨幅/成交额）─────────────────────

def _ns(hour: int, minute: int) -> int:
    return (hour * 3600 + minute * 60) * 1_000_000_000


def _prepare(monkeypatch, tmp_path) -> None:
    """落一行盘中快照（触板入池），再把三列改成「旧值」，用于区分库值与缓存值。"""
    import sqlite3

    from app.board import _snapshot_common, first_board_intraday
    from app.persistence.schema import init_immutable_db

    path = str(tmp_path / "immutable.db")
    init_immutable_db(path)
    monkeypatch.setenv("IMMUTABLE_DB", path)
    # 放开封板概率准入门槛（本用例只验证三列取值，不验证入池规则）
    monkeypatch.setattr(
        _snapshot_common, "admitted_codes", lambda table, date: frozenset({"600001.SH"})
    )
    first_board_intraday.update_snapshot(
        "20260915",
        {
            "600001.SH": {
                "tick_time_ns": _ns(10, 0),
                "price": 11.0,          # 触板才入池（10.85 < 涨停价 11.0 不会写入）
                "pre_close": 10.0,
                "amount": 3.0e8,
                "bid_p1": 11.0,
                "upper_limit": 11.0,
            }
        },
    )
    conn = sqlite3.connect(path)
    conn.execute(
        "UPDATE first_board_intraday_snapshot "
        "SET price = 10.9, pct_chg = 9.0, amount = 1.0e8 WHERE trade_date = '20260915'"
    )
    conn.commit()
    conn.close()


def test_build_rows_prefers_live_cache(monkeypatch, tmp_path):
    _prepare(monkeypatch, tmp_path)
    monkeypatch.setattr(market_state, "tick_cache", _cache_with("600001.SH", 11.0, 10.0, 2.0e8))
    value_cache.set_active_date("20260915")

    from app.board import first_board_intraday

    row = first_board_intraday.build_rows("20260915")[0]
    assert (row["price"], row["pct_chg"], row["amount"]) == (11.0, 10.0, 2.0e8)


def test_build_rows_falls_back_to_db_when_no_tick(monkeypatch, tmp_path):
    """tick_cache 里没有这只票：回落库值（不会因为缓存层而变空/报错）。"""
    _prepare(monkeypatch, tmp_path)
    monkeypatch.setattr(market_state, "tick_cache", TickSnapshotCache())  # 无 tick → 回填失败
    value_cache.set_active_date("20260915")
    value_cache.clear()

    from app.board import first_board_intraday

    row = first_board_intraday.build_rows("20260915")[0]
    assert (row["price"], row["pct_chg"], row["amount"]) == (10.9, 9.0, 1.0e8)


def test_build_rows_history_date_ignores_live_cache(monkeypatch, tmp_path):
    """看历史日期时不能用当前摄入日的实时值（否则会把今天的价贴到历史帧）。"""
    _prepare(monkeypatch, tmp_path)
    monkeypatch.setattr(market_state, "tick_cache", _cache_with("600001.SH", 11.0, 10.0, 2.0e8))
    value_cache.set_active_date("20260916")  # 摄入日是 09-16，看的却是 09-15

    from app.board import first_board_intraday

    row = first_board_intraday.build_rows("20260915")[0]
    assert (row["price"], row["pct_chg"], row["amount"]) == (10.9, 9.0, 1.0e8)


# ── build_panels 集成：两帧之间必须刷新三列（回归：被 5s 落库周期冻住）──────

def _table_row(frame: dict, table_id: str = "first_board_intraday") -> dict:
    for group in frame["groups"]:
        for table in group["tables"]:
            if table["id"] == table_id:
                assert table["rows"], f"{table_id} 应有行"
                return table["rows"][0]
    raise AssertionError(f"帧里没有 {table_id}")


def test_build_panels_refreshes_live_columns_every_frame(monkeypatch, tmp_path):
    """每帧重建时必须重取 tick：展示值只受推帧节奏（0.5s）限制，不受 5s 落库限制。"""
    _prepare(monkeypatch, tmp_path)
    cache = _cache_with("600001.SH", 11.0, 10.0, 2.0e8)
    monkeypatch.setattr(market_state, "tick_cache", cache)
    value_cache.set_active_date("20260915")

    from app.board import broadcast

    first = _table_row(broadcast.build_panels("20260915"))
    assert (first["price"], first["pct_chg"], first["amount"]) == (11.0, 10.0, 2.0e8)

    # 模拟下一拍来了新 tick（这里不写库：落库是 5s 一次，与展示解耦）
    snap = cache.get("600001.SH")
    snap.price, snap.pct_chg, snap.amount = 11.5, 15.0, 3.0e8

    second = _table_row(broadcast.build_panels("20260915"))
    assert (second["price"], second["pct_chg"], second["amount"]) == (11.5, 15.0, 3.0e8)
