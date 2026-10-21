"""用户策略表（固定来源）：建表、分组声明、无展示门槛、参与打分池、回放不清空。"""

import sqlite3

from app.board import groups, sources, user_strategy
from app.board._snapshot_common import SEAL_PROB_EXEMPT_TABLES
from app.persistence.schema import init_immutable_db
from app.scoring import multi_contracts as mc
from app.score.repository import BOARD_TABLES


def _db(monkeypatch, tmp_path) -> str:
    path = str(tmp_path / "immutable.db")
    init_immutable_db(path)
    monkeypatch.setenv("IMMUTABLE_DB", path)
    return path


def _seed(path: str, trade_date: str, ts_code: str) -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO user_strategy_snapshot "
        "(trade_date, ts_code, time, pct_chg, amount, price, auction_pct, auction_amount) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (trade_date, ts_code, "09:31:00", 3.2, 1.5e8, 10.5, 1.0, 2.0e7),
    )
    conn.commit()
    conn.close()


def test_schema_matches_other_board_tables(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    conn = sqlite3.connect(path)
    cols = {row[1] for row in conn.execute("PRAGMA table_info(user_strategy_snapshot)")}
    conn.close()
    assert cols == {
        "trade_date", "ts_code", "time", "pct_chg",
        "amount", "price", "auction_pct", "auction_amount",
    }


def test_group_layout_is_a_single_table_group():
    (group_id, name, subtitle, table_ids) = next(
        group for group in groups.GROUP_LAYOUT if group[0] == "user_strategy"
    )
    assert group_id == user_strategy.TABLE_ID
    assert table_ids == (user_strategy.TABLE_ID,)
    assert name and subtitle
    assert groups.FIXED_TABLE_NAMES[user_strategy.TABLE_ID]


def test_rows_are_visible_without_seal_prob(monkeypatch, tmp_path):
    """固定来源表不受 seal_prob 门槛 / latch 限制：没有分数也要展示。"""
    path = _db(monkeypatch, tmp_path)
    _seed(path, "20260915", "600001.SH")
    assert user_strategy.TABLE in SEAL_PROB_EXEMPT_TABLES

    rows = user_strategy.build_rows("20260915")
    assert [row["row_id"] for row in rows] == ["600001.SH"]
    assert rows[0]["price"] == 10.5
    assert rows[0]["pct_chg"] == 3.2
    assert rows[0]["seal_prob"] is None


def test_build_panels_fills_the_fixed_group(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    _seed(path, "20260915", "600001.SH")

    payload = user_strategy.build_panels("20260915")
    group = next(item for item in payload["groups"] if item["id"] == "user_strategy")
    assert len(group["tables"]) == 1
    table = group["tables"][0]
    assert table["id"] == user_strategy.TABLE_ID
    assert table["name"] == "用户策略"
    assert table["count"] == 1
    assert table["rows"][0]["row_id"] == "600001.SH"


def test_user_strategy_is_scored_but_not_cleared_on_replay():
    """参与打分池；回放切换不清空（不是 shm/回放产物）。"""
    assert "user_strategy_snapshot" in BOARD_TABLES
    assert "user_strategy_snapshot" in mc.BOARD_POOL_TABLES
    assert "user_strategy_snapshot" not in sources.BOARD_SNAPSHOT_TABLES


def test_auction_columns_come_from_auction_limit(monkeypatch, tmp_path):
    """竞价两列不取表内值，统一从 ``auction_limit`` 补（与盘中 4 表同口径）。"""
    path = _db(monkeypatch, tmp_path)
    _seed(path, "20260915", "600001.SH")  # 表内 auction_pct=1.0 / auction_amount=2e7
    monkeypatch.setattr(
        sources,
        "load_auction",
        lambda trade_date: {"600001.SH": {"pct_chg": 5.5, "amount": 123456.0}},
    )
    row = user_strategy.build_rows("20260915")[0]
    assert row["auction_pct"] == 5.5
    assert row["auction_amount"] == 123456.0


def test_pct_chg_is_not_filled_from_auction(monkeypatch, tmp_path):
    """``pct_chg`` 缺失就显示缺失，不用竞价涨幅顶替（Q9）。"""
    path = _db(monkeypatch, tmp_path)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO user_strategy_snapshot "
        "(trade_date, ts_code, time, pct_chg, amount, price) VALUES (?, ?, ?, ?, ?, ?)",
        ("20260915", "600001.SH", "09:15:00", None, 1.0e8, 10.5),
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(
        sources,
        "load_auction",
        lambda trade_date: {"600001.SH": {"pct_chg": 5.5, "amount": 1.0}},
    )
    assert user_strategy.build_rows("20260915")[0]["pct_chg"] is None
