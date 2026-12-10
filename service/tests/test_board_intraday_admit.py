"""盘中表「分数驱动」入池（`write_intraday_snapshot` 的第二条通道）。

规则：未触板、但 **距涨停价 <= 3%**（`price >= 涨停价 × 0.97`）且 **seal_prob >= 0.8** → 入表；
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
    # 距涨停价 (11-10.75)/11≈2.3% <= 3%，seal_prob=0.8（门槛含等号）→ 入池（未触板）
    _write(db, {"600001.SH": _snap(_ns(9, 40), 10.75)}, {"600001.SH": 0.8})
    assert _prices(db) == {"600001.SH": 10.75}


def test_admits_at_exact_distance_boundary(db):
    # 10.67 = 涨停价 11 × 0.97（距涨停价正好 3%）→ 入池
    _write(db, {"600008.SH": _snap(_ns(9, 40), 10.67)}, {"600008.SH": 0.9})
    assert _prices(db) == {"600008.SH": 10.67}


def test_rejects_when_prob_below_threshold(db):
    _write(db, {"600002.SH": _snap(_ns(9, 40), 10.75)}, {"600002.SH": 0.799})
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


def test_window_starts_at_0931_not_0930(db):
    """09:30:00 那拍是竞价撮合尾巴，不入盘中池；09:31:00 起才入池。"""
    _write(db, {"600009.SH": _snap(_ns(9, 30), 11.0)}, None)
    assert _prices(db) == {}
    _write(db, {"600009.SH": _snap(_ns(9, 31), 11.0)}, None)
    assert _prices(db) == {"600009.SH": 11.0}


def test_window_boundary_applies_to_score_channel_too(db):
    # 分数驱动通道同样要过 09:31 窗口：09:30 的近距离高价不放行
    _write(db, {"600010.SH": _snap(_ns(9, 30), 10.75)}, {"600010.SH": 0.9})
    assert _prices(db) == {}
    _write(db, {"600010.SH": _snap(_ns(9, 31), 10.75)}, {"600010.SH": 0.9})
    assert _prices(db) == {"600010.SH": 10.75}


def _seed_name(db_path, code: str, name: str) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT OR REPLACE INTO stock_basic (ts_code, name) VALUES (?, ?)",
            (code, name),
        )
        conn.commit()
    finally:
        conn.close()
    sources.invalidate_board_reads()


def test_st_name_never_enters_pool(db):
    """名称中带 ST 的票两条通道都不入池（写侧兜底，不依赖已注入的排除名单）。"""
    _seed_name(db, "600011.SH", "*ST测试")
    _seed_name(db, "600012.SH", "ST测试")
    _write(db, {
        "600011.SH": _snap(_ns(9, 40), 11.0),   # 触板通道
        "600012.SH": _snap(_ns(9, 40), 10.75),  # 分数通道
    }, {"600012.SH": 0.95})
    assert _prices(db) == {}


def test_st_name_does_not_delete_existing_row(db):
    """ST 兜底只拦新进：已入表行不因名称变 ST 而被删。"""
    code = "600013.SH"
    _seed_name(db, code, "测试股份")
    _write(db, {code: _snap(_ns(9, 40), 11.0)}, None)
    assert _prices(db) == {code: 11.0}

    _seed_name(db, code, "*ST测试")
    _write(db, {code: _snap(_ns(9, 41), 10.9)}, None)
    assert _prices(db) == {code: 10.9}
