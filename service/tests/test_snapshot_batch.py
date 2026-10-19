"""一轮 5 张快照表共用 ``SnapshotBatch``：共享列一次算好、单连接、单 commit。

两条不变式：
1. ``begin_batch`` 剔掉北交所/ST/无 tick 的空槽（5 张表本来都会跳过）；
2. **共用 Batch 的写入结果与「每张表各自传快照字典」逐字段一致**。
"""

import sqlite3

from app.board import capacity_mode, sources
from app.board._snapshot_common import begin_batch, set_st_codes, write_auction_snapshot, write_intraday_snapshot
from app.persistence.schema import init_immutable_db

DATE = "20260915"
TABLES = (
    ("first_board_auction_snapshot", write_auction_snapshot, lambda t: t == 0, False),
    ("consecutive_auction_snapshot", write_auction_snapshot, lambda t: t >= 1, False),
    ("first_board_intraday_snapshot", write_intraday_snapshot, lambda t: t == 0, True),
    ("consecutive_intraday_snapshot", write_intraday_snapshot, lambda t: t >= 1, False),
)
ALL_TABLES = [name for name, *_ in TABLES] + ["capacity_mode_snapshot"]


def _ns(hour: int, minute: int, second: int = 0) -> int:
    return (hour * 3600 + minute * 60 + second) * 1_000_000_000


def _db(monkeypatch, tmp_path, name: str) -> str:
    path = str(tmp_path / name)
    init_immutable_db(path)
    monkeypatch.setenv("IMMUTABLE_DB", path)
    return path


def _snap(ns: int, price: float, pre_close: float = 10.0, limit: float = 11.0, bid_v1: int = 1000) -> dict:
    # amount 与 price 一起给，避免 None 分支干扰对比
    return {
        "tick_time_ns": ns,
        "price": price,
        "pre_close": pre_close,
        "amount": price * 1000,
        "bid_p1": price,
        "bid_v1": bid_v1,
        "upper_limit": limit,
    }


def _snapshots() -> dict[str, dict]:
    return {
        "600001.SH": _snap(_ns(9, 20), price=11.0),          # 竞价窗口内触板 → 入池
        "600002.SH": _snap(_ns(9, 26), price=11.0),          # 撮合后触板 → 入池
        "600003.SH": _snap(_ns(10, 0), price=10.5, limit=10.5),  # 盘中触板
        "600004.SH": _snap(_ns(10, 0), price=10.2),          # 未触板
        "600005.SH": _snap(0, price=10.2),                   # 空槽（无 tick）
        "830001.BJ": _snap(_ns(10, 0), price=10.5, limit=10.5),  # 北交所
        "600006.SH": _snap(_ns(10, 0), price=10.5, limit=10.5),  # ST
        "600007.SH": _snap(_ns(9, 20), price=11.0, bid_v1=0),  # 竞价虚拟金额 0（合法）
        "600008.SH": _snap(_ns(10, 5), price=10.8),          # 容量模式：+8%（未触板）
    }


def _mock_static(monkeypatch) -> None:
    monkeypatch.setattr(
        sources, "load_float_mv", lambda: {"600003.SH": 6e9, "600004.SH": 6e9, "600008.SH": 6e9}
    )
    monkeypatch.setattr(
        sources, "load_prev_amount", lambda: {"600003.SH": 6e8, "600004.SH": 6e8, "600008.SH": 6e8}
    )


def _dump(path: str) -> dict[str, list[tuple]]:
    conn = sqlite3.connect(path)
    out = {}
    for table in ALL_TABLES:
        cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
        out[table] = conn.execute(
            f"SELECT {','.join(cols)} FROM {table} WHERE trade_date = ? ORDER BY ts_code", (DATE,)
        ).fetchall()
    conn.close()
    return out


def test_begin_batch_drops_bj_st_and_empty_slots(monkeypatch, tmp_path):
    _db(monkeypatch, tmp_path, "a.db")
    set_st_codes(DATE, ["600006.SH"])
    snapshots = _snapshots()
    rows = begin_batch(DATE, snapshots).rows
    codes = [row[0] for row in rows]
    assert codes == [
        "600001.SH",
        "600002.SH",
        "600003.SH",
        "600004.SH",
        "600007.SH",
        "600008.SH",
    ]
    # 共享列：涨幅算好（10.5 vs 10.0 → +5%），买一量也提成共享列（竞价虚拟金额要用）
    row = next(r for r in rows if r[0] == "600003.SH")
    assert row[7] == 10.5 and row[8] == 5.0


def test_shared_batch_matches_per_table_dicts(monkeypatch, tmp_path):
    snapshots = _snapshots()
    set_st_codes(DATE, ["600006.SH"])
    _mock_static(monkeypatch)

    alone = _db(monkeypatch, tmp_path, "alone.db")
    for table, writer, eligible, align in TABLES:
        writer(table, DATE, snapshots, eligible, align_price=align)
    capacity_mode.update_snapshot(DATE, snapshots)

    shared = _db(monkeypatch, tmp_path, "shared.db")
    batch = begin_batch(DATE, snapshots)
    try:
        for table, writer, eligible, align in TABLES:
            writer(table, DATE, batch, eligible, align_price=align)
        capacity_mode.update_snapshot(DATE, batch)
        batch.commit()
    finally:
        batch.close()

    monkeypatch.setenv("IMMUTABLE_DB", alone)
    expected = _dump(alone)
    monkeypatch.setenv("IMMUTABLE_DB", shared)
    assert _dump(shared) == expected
    assert expected["first_board_auction_snapshot"]  # 确实写了行，不是空对比
    assert expected["capacity_mode_snapshot"]
