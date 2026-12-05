"""行级非列字段：`rows[].is_sealed`（当前仍封）、`rows[].upper_limit` / `rows[].seal_amount`。

口径（已确认）：
- 封板率 = **当前仍封**（炸板后为 False）÷ 可见行，不是"当日曾封过"；
- 分母是**前端过滤后的可见行**（`hidden` + 「隐藏跌破行」+ 「隐藏涨停」），后端只下发标记、不预聚合；
- 「隐藏涨停」前端判定 = `price >= upper_limit` 且 `seal_amount > 3000 万元`（阈值在前端硬编码）。
"""

import sqlite3

from app.board import _snapshot_common, first_board_auction, sources
from app.market import state as market_state
from app.market.snapshot import TickSnapshotCache
from app.persistence.schema import init_immutable_db


def _db(monkeypatch, tmp_path) -> str:
    path = str(tmp_path / "immutable.db")
    init_immutable_db(path)
    monkeypatch.setenv("IMMUTABLE_DB", path)
    monkeypatch.setenv("QSG_SCORING_RUNTIME", "in_process")
    _snapshot_common.set_st_codes("", [])
    _snapshot_common.reset_admitted_cache()
    return path


def _seed_rows(path: str, trade_date: str, codes: list[str]) -> None:
    """快照表行 + 封板概率（过 0.75 展示门槛，本用例只验证封板标记）。"""
    conn = sqlite3.connect(path)
    conn.executemany(
        "INSERT INTO first_board_auction_snapshot "
        "(trade_date, ts_code, time, pct_chg, amount, price, auction_pct, auction_amount) "
        "VALUES (?,?,?,?,?,?,?,?)",
        [(trade_date, code, "10:00:00", 10.0, 1.0e7, 11.0, 10.0, 1.0e7) for code in codes],
    )
    conn.executemany(
        "INSERT INTO strategy_score "
        "(trade_date, ts_code, strategy_id, score, seal_prob, updated_at, release_id) "
        "VALUES (?,?,?,?,?,?,'test-release')",
        [(trade_date, code, "limit_up_v1", 50.0, 0.9, "2026-10-19T10:00:00+08:00") for code in codes],
    )
    conn.commit()
    conn.close()


def _seed_stock_status(path: str, trade_date: str, rows: list[tuple[str, int, str]]) -> None:
    conn = sqlite3.connect(path)
    conn.executemany(
        "INSERT OR REPLACE INTO stock_status (trade_date, ts_code, is_sealed, seal_state) "
        "VALUES (?,?,?,?)",
        [(trade_date, ts_code, sealed, state) for ts_code, sealed, state in rows],
    )
    conn.commit()
    conn.close()


def _seed_limit_states(
    path: str, trade_date: str, rows: list[tuple[str, float, float]]
) -> None:
    """stock_status 里的涨停价 / 封单金额（封板事件时点值，元）。"""
    conn = sqlite3.connect(path)
    conn.executemany(
        "INSERT OR REPLACE INTO stock_status (trade_date, ts_code, upper_limit, seal_amount) "
        "VALUES (?,?,?,?)",
        [(trade_date, ts_code, upper, seal) for ts_code, upper, seal in rows],
    )
    conn.commit()
    conn.close()


def test_row_is_sealed_is_current_state_not_ever_sealed(monkeypatch, tmp_path):
    """首封/回封 → True；炸板 → False；stock_status 无行 → False。"""
    path = _db(monkeypatch, tmp_path)
    trade_date = "20261019"
    _seed_rows(path, trade_date, ["600001.SH", "600002.SH", "600003.SH"])
    _seed_stock_status(
        path,
        trade_date,
        [
            ("600001.SH", 1, "首封"),
            ("600002.SH", 1, "回封(炸1次)"),
            ("600003.SH", 0, "炸板×2"),  # 当日曾封，当前已开板
        ],
    )
    rows = {row["row_id"]: row for row in first_board_auction.build_rows(trade_date)}
    assert rows["600001.SH"]["is_sealed"] is True
    assert rows["600002.SH"]["is_sealed"] is True
    assert rows["600003.SH"]["is_sealed"] is False


def test_row_without_stock_status_row_is_not_sealed(monkeypatch, tmp_path):
    """从未产生封板事件的标的（无 stock_status 行）按未封处理，不是缺省 None。"""
    path = _db(monkeypatch, tmp_path)
    trade_date = "20261019"
    _seed_rows(path, trade_date, ["600001.SH"])
    rows = first_board_auction.build_rows(trade_date)
    assert rows[0]["is_sealed"] is False


def test_row_limit_states_from_stock_status_for_history(monkeypatch, tmp_path):
    """历史日期：涨停价 / 封单金额取 stock_status（封板事件时点值）。

    前端「隐藏涨停」判定 `price >= upper_limit` 且 `seal_amount > 3000 万` 就靠这两列，
    非 13 列之一，后端不做过滤。
    """
    path = _db(monkeypatch, tmp_path)
    trade_date = "20261019"
    _seed_rows(path, trade_date, ["600001.SH", "600002.SH"])
    _seed_limit_states(
        path,
        trade_date,
        [("600001.SH", 11.0, 4.5e7), ("600002.SH", 11.0, 2.0e7)],
    )
    rows = {row["row_id"]: row for row in first_board_auction.build_rows(trade_date)}
    assert rows["600001.SH"]["upper_limit"] == 11.0
    assert rows["600001.SH"]["seal_amount"] == 4.5e7
    assert rows["600002.SH"]["seal_amount"] == 2.0e7


def test_row_limit_states_prefer_live_tick_for_today(monkeypatch, tmp_path):
    """当日：封单金额优先取 tick_cache（每 tick 重算），而不是库里的封板事件时点值。

    库里 1000 万（首封那一刻），盘中封单涨到 5000 万 → 必须按 5000 万判定是否隐藏。
    行情链没起（tick 无该票）时回落库值。
    """
    path = _db(monkeypatch, tmp_path)
    trade_date = "20261019"
    monkeypatch.setattr(sources, "today", lambda: trade_date)
    _seed_rows(path, trade_date, ["600001.SH", "600002.SH"])
    _seed_limit_states(
        path,
        trade_date,
        [("600001.SH", 11.0, 1.0e7), ("600002.SH", 12.0, 3.3e7)],
    )
    cache = TickSnapshotCache()
    snap = cache.get_or_create("600001.SH")
    snap.upper_limit = 11.0
    snap.seal_amount = 5.0e7
    monkeypatch.setattr(market_state, "tick_cache", cache)

    rows = {row["row_id"]: row for row in first_board_auction.build_rows(trade_date)}
    assert rows["600001.SH"]["seal_amount"] == 5.0e7
    assert rows["600001.SH"]["upper_limit"] == 11.0
    # 无 tick 记录的票回落库值（历史口径）
    assert rows["600002.SH"]["seal_amount"] == 3.3e7


def test_row_without_limit_state_has_null_fields(monkeypatch, tmp_path):
    """无 stock_status 行 / 无 tick 记录：两列为 None（前端判定为不隐藏，不是 0）。"""
    path = _db(monkeypatch, tmp_path)
    trade_date = "20261019"
    _seed_rows(path, trade_date, ["600001.SH"])
    rows = first_board_auction.build_rows(trade_date)
    assert rows[0]["upper_limit"] is None
    assert rows[0]["seal_amount"] is None
