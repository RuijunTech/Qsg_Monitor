"""盘中表「分数驱动」入池（`write_intraday_snapshot` 的第二条通道）。

规则：未触板、但 **距涨停价 <= 3%**（`price >= 涨停价 × 0.97`）且 **seal_prob >= 0.86** → 入表；
入表后只增不删（分数/涨幅回落都不移出）；与触板通道取并集。
"""
from __future__ import annotations

import sqlite3

import pytest

from app.board import consecutive_intraday, first_board_intraday, sources
from app.board._snapshot_common import begin_batch
from app.persistence.schema import init_immutable_db

DATE = "20261130"
NS = 1_000_000_000


def _ns(h: int, m: int, s: int = 0) -> int:
    return (h * 3600 + m * 60 + s) * NS


def _snap(ns: int, price: float, pre_close: float = 10.0, limit: float = 11.0) -> dict:
    return {
        "tick_time_ns": ns,
        "price": price,
        "pre_close": pre_close,
        "amount": price * 1000,
        "bid_p1": price,
        "bid_v1": 1000,
        "upper_limit": limit,
    }


@pytest.fixture()
def db(tmp_path, monkeypatch):
    path = str(tmp_path / "immutable.db")
    init_immutable_db(path)
    monkeypatch.setenv("IMMUTABLE_DB", path)
    sources.invalidate_board_reads()   # 跨轮次缓存按库路径作键，换库后清一次
    return path


def _write(db_path, snapshots, probs, builder=first_board_intraday):
    batch = begin_batch(DATE, snapshots)
    try:
        builder.update_snapshot(DATE, batch, seal_probs=probs)
        batch.commit()
    finally:
        batch.close()


def _prices(db_path, table="first_board_intraday_snapshot") -> dict[str, float]:
    conn = sqlite3.connect(db_path)
    try:
        return {
            code: price
            for code, price in conn.execute(
                f"SELECT ts_code, price FROM {table} WHERE trade_date=?", (DATE,)
            )
        }
    finally:
        conn.close()


def test_admits_when_within_limit_distance_and_prob_ok(db):
    # 距涨停价 (11-10.75)/11≈2.3% <= 3%，seal_prob=0.86（门槛含等号）→ 入池（未触板）
    _write(db, {"600001.SH": _snap(_ns(9, 40), 10.75)}, {"600001.SH": 0.86})
    assert _prices(db) == {"600001.SH": 10.75}


def test_admits_at_exact_distance_boundary(db):
    # 10.67 = 涨停价 11 × 0.97（距涨停价正好 3%）→ 入池
    _write(db, {"600008.SH": _snap(_ns(9, 40), 10.67)}, {"600008.SH": 0.9})
    assert _prices(db) == {"600008.SH": 10.67}


def test_rejects_when_prob_below_threshold(db):
    _write(db, {"600002.SH": _snap(_ns(9, 40), 10.75)}, {"600002.SH": 0.859})
    assert _prices(db) == {}


def test_rejects_when_distance_over_threshold(db):
    # 距涨停价 (11-10.6)/11≈3.6% > 3%（分数很高也不放）
    _write(db, {"600003.SH": _snap(_ns(9, 40), 10.6)}, {"600003.SH": 0.95})
    assert _prices(db) == {}


def test_kept_after_prob_and_price_drop(db):
    _write(db, {"600004.SH": _snap(_ns(9, 40), 10.75)}, {"600004.SH": 0.9})
    assert _prices(db) == {"600004.SH": 10.75}
    # 第二轮分数 0.1、价格回落 10.2 → 行仍在（只增不删），实时列更新
    _write(db, {"600004.SH": _snap(_ns(9, 41), 10.2)}, {"600004.SH": 0.1})
    assert _prices(db) == {"600004.SH": 10.2}


def test_touch_channel_still_works_without_probs(db):
    # 未传 seal_probs 时，只有触板通道生效；未触板的票不入池
    _write(db, {
        "600005.SH": _snap(_ns(9, 40), 11.0),   # 触板
        "600006.SH": _snap(_ns(9, 40), 10.9),   # 未触板且无分数
    }, None)
    assert _prices(db) == {"600005.SH": 11.0}


def test_consecutive_table_uses_same_channel(db):
    # 连板表要求「昨日涨停」：历史日期的口径走 daily_limit（limit_type='U' → is_limit_up=1）
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "INSERT INTO daily_limit (trade_date, ts_code, limit_type, limit_times, close, name) "
            "VALUES (?, '600007.SH', 'U', 1, 10.0, '测试')", (DATE,)
        )
        conn.commit()
    finally:
        conn.close()
    _write(db, {"600007.SH": _snap(_ns(9, 40), 10.75)}, {"600007.SH": 0.9},
           builder=consecutive_intraday)
    assert _prices(db, "consecutive_intraday_snapshot") == {"600007.SH": 10.75}
