"""盘中表排除「竞价涨停 + 开盘即涨停」（一字板 / 开盘封板）。

口径（`docs/design/board/board-contract.md` §6，严格版，2026-12-02）：

- **竞价涨停**：09:25 竞价快照 ``bid_p >= upper_limit``（盘口有买单封在涨停价）；
- **开盘涨停**：09:25 撮合价 ``open_price >= upper_limit``（撮合价即当日开盘价）。

两条**同时**成立 → 两张盘中表都不入池（触板通道与分数驱动通道都拦）。
「竞价封住但开盘低于涨停、盘中才涨停」照常入池（那才是盘中机会）；
竞价数据缺失（无行 / ``open_price`` NULL）不排除（fail-open）。
"""

from __future__ import annotations

import sqlite3

import pytest

from app.board import _snapshot_common, consecutive_intraday, first_board_intraday, sources
from app.board._snapshot_common import begin_batch
from app.persistence.schema import init_immutable_db

DATE = "20261130"
NS = 1_000_000_000
BUILDERS = [first_board_intraday, consecutive_intraday]
BUILDER_IDS = ["first_board", "consecutive"]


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
    sources.invalidate_board_reads()  # 跨轮次缓存按库路径作键，换库后清一次
    return path


def _seed_prev_limit(path: str, codes: list[str], is_limit_up: int) -> None:
    """昨日涨停（连板表池判据）：只写 U 行；首板表不写（缺失按 0 处理）。"""
    if not is_limit_up:
        return
    conn = sqlite3.connect(path)
    try:
        conn.executemany(
            "INSERT OR REPLACE INTO daily_limit "
            "(trade_date, ts_code, limit_type, limit_times, close, name) "
            "VALUES (?, ?, 'U', 1, 10.0, '测试')",
            [(DATE, code) for code in codes],
        )
        conn.commit()
    finally:
        conn.close()


def _seed_auction(path: str, rows: dict[str, dict]) -> None:
    """写 09:25 竞价快照（`bid_p` 买一价、`open_price` 撮合价、`upper_limit` 涨停价）。"""
    conn = sqlite3.connect(path)
    try:
        conn.executemany(
            "INSERT OR REPLACE INTO auction_limit "
            "(trade_date, ts_code, bid_p, bid_v, upper_limit, open_price, time, pre_close, pct_chg, amount) "
            "VALUES (?, ?, ?, 0, ?, ?, '09:25:00', 10.0, NULL, NULL)",
            [
                (DATE, code, row.get("bid_p"), row.get("upper_limit"), row.get("open_price"))
                for code, row in rows.items()
            ],
        )
        conn.commit()
    finally:
        conn.close()
    sources.invalidate_board_reads()  # 刚落库：清跨轮次缓存（`_auction_from_db` 带 30s TTL）


def _write(path, snapshots, probs=None, builder=first_board_intraday) -> None:
    batch = begin_batch(DATE, snapshots)
    try:
        builder.update_snapshot(DATE, batch, seal_probs=probs)
        batch.commit()
    finally:
        batch.close()


def _prices(path: str, table: str = "first_board_intraday_snapshot") -> dict[str, float]:
    conn = sqlite3.connect(path)
    try:
        return {
            code: price
            for code, price in conn.execute(
                f"SELECT ts_code, price FROM {table} WHERE trade_date=?", (DATE,)
            )
        }
    finally:
        conn.close()


# ── 排除：竞价封住 ∧ 开盘涨停 ────────────────────────────────────────────────


@pytest.mark.parametrize("builder", BUILDERS, ids=BUILDER_IDS)
def test_excludes_sealed_auction_with_limit_open(db, builder):
    """一字板：09:25 买一在涨停、撮合价也在涨停 → 触板通道也不入池。"""
    code = "600001.SH"
    _seed_prev_limit(db, [code], 1 if builder is consecutive_intraday else 0)
    _seed_auction(db, {code: {"bid_p": 11.0, "upper_limit": 11.0, "open_price": 11.0}})
    _write(db, {code: _snap(_ns(9, 30), 11.0)}, builder=builder)
    assert _prices(db, f"{builder.TABLE}") == {}


def test_excludes_via_score_channel_too(db):
    """分数驱动通道同样被拦（价格未触板、距涨停 2%，封板概率 0.9）。"""
    code = "600002.SH"
    _seed_auction(db, {code: {"bid_p": 11.0, "upper_limit": 11.0, "open_price": 11.0}})
    _write(db, {code: _snap(_ns(9, 31), 10.78)}, {code: 0.9})
    assert _prices(db) == {}


# ── 不排除：三种边界 ────────────────────────────────────────────────────────


def test_keeps_auction_sealed_but_open_below_limit(db):
    """场景 3：竞价封住、开盘低于涨停、盘中才涨停 → 入池（真正的盘中机会）。"""
    code = "600003.SH"
    _seed_auction(db, {code: {"bid_p": 11.0, "upper_limit": 11.0, "open_price": 10.8}})
    _write(db, {code: _snap(_ns(9, 45), 11.0)})
    assert _prices(db) == {code: 11.0}


def test_keeps_limit_open_but_auction_not_sealed(db):
    """开盘价在涨停，但 09:25 买一不在涨停（竞价没封住）→ 入池。"""
    code = "600004.SH"
    _seed_auction(db, {code: {"bid_p": 10.9, "upper_limit": 11.0, "open_price": 11.0}})
    _write(db, {code: _snap(_ns(9, 30), 11.0)})
    assert _prices(db) == {code: 11.0}


def test_keeps_when_open_price_missing(db):
    """`open_price` NULL（无撮合价）→ fail-open，不排除。"""
    code = "600005.SH"
    _seed_auction(db, {code: {"bid_p": 11.0, "upper_limit": 11.0, "open_price": None}})
    _write(db, {code: _snap(_ns(9, 30), 11.0)})
    assert _prices(db) == {code: 11.0}


def test_keeps_when_auction_snapshot_missing(db):
    """竞价快照整行缺失（启动晚 / 回放未到 09:25）→ fail-open，不排除。"""
    code = "600006.SH"
    _write(db, {code: _snap(_ns(9, 30), 11.0)})
    assert _prices(db) == {code: 11.0}


# ── 只增不删 / 开关 ────────────────────────────────────────────────────────


def test_already_admitted_row_is_not_deleted(db):
    """新规则只拦「新进」：已入表的行不因竞价数据到达而被删除。"""
    code = "600007.SH"
    _write(db, {code: _snap(_ns(9, 30), 11.0)})
    assert _prices(db) == {code: 11.0}

    _seed_auction(db, {code: {"bid_p": 11.0, "upper_limit": 11.0, "open_price": 11.0}})
    _write(db, {code: _snap(_ns(9, 31), 11.0)})
    assert _prices(db) == {code: 11.0}


def test_switch_off_disables_exclusion(db, monkeypatch):
    """逃生阀：`BOARD_INTRADAY_EXCLUDE_AUCTION_OPEN_LIMIT=0` 等价关闭。"""
    monkeypatch.setattr(_snapshot_common, "EXCLUDE_AUCTION_OPEN_LIMIT", False)
    code = "600008.SH"
    _seed_auction(db, {code: {"bid_p": 11.0, "upper_limit": 11.0, "open_price": 11.0}})
    _write(db, {code: _snap(_ns(9, 30), 11.0)})
    assert _prices(db) == {code: 11.0}


# ── 取数函数本身 ───────────────────────────────────────────────────────────


def test_load_auction_open_limit_strict_rule(db):
    _seed_auction(
        db,
        {
            "600101.SH": {"bid_p": 11.0, "upper_limit": 11.0, "open_price": 11.0},  # 两条都成立
            "600102.SH": {"bid_p": 11.0, "upper_limit": 11.0, "open_price": 10.8},  # 开盘不涨停
            "600103.SH": {"bid_p": 10.9, "upper_limit": 11.0, "open_price": 11.0},  # 竞价没封住
            "600104.SH": {"bid_p": 11.0, "upper_limit": 11.0, "open_price": None},  # 无撮合价
        },
    )
    assert sources.load_auction_open_limit(DATE) == frozenset({"600101.SH"})


def test_load_auction_open_limit_uses_memory_fallback(db, monkeypatch):
    """09:30 落库前库是空的：降级读内存 `market_state.auction_snapshot`。"""
    from app.market import state as market_state

    _seed_auction(db, {})  # 无行
    monkeypatch.setattr(
        market_state,
        "auction_snapshot",
        {"600111.SH": {"bid_p": 11.0, "upper_limit": 11.0, "open_price": 11.0}},
        raising=False,
    )
    monkeypatch.setattr(sources, "_select", lambda *a, **k: [])
    monkeypatch.setattr(sources, "_read_cache", {})
    monkeypatch.setattr(sources, "today", lambda: DATE)
    assert sources.load_auction_open_limit(DATE) == frozenset({"600111.SH"})
