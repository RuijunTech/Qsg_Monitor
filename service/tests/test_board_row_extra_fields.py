"""行级非列字段：`rows[].is_sealed`（当前仍封）。

口径（已确认）：
- 封板率 = **当前仍封**（炸板后为 False）÷ 可见行，不是"当日曾封过"；
- 分母是**前端过滤后的可见行**（`hidden` + 「隐藏跌破行」），后端只下发标记、不预聚合。
"""

import sqlite3

from app.board import _snapshot_common, first_board_auction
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
        "(trade_date, ts_code, strategy_id, score, seal_prob, updated_at) "
        "VALUES (?,?,?,?,?,?)",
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
