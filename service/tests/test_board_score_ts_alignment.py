"""看板分数时间对齐：快回放时“分数比 board 当前 tick 新”不得展示/入池。

Runner 把 ``input_ts`` 写成因子行的 ``ts_event``（市场 epoch ms）；board 在
``build_rows`` 里用 ``tick_cache`` 的当前 tick 时间比较，超前的分数直接丢弃。
"""

import sqlite3

import pytest

from app.board import sources, tipping_mode
from app.market import state as market_state
from app.persistence.schema import init_immutable_db

DATE = "20261203"
CODE = "600001.SH"


def _ns(hour: int, minute: int, second: int = 0) -> int:
    return ((hour * 3600 + minute * 60 + second) * 1000) * 1_000_000


def _epoch_seconds(hour: int, minute: int, second: int = 0) -> float:
    # 2026-12-03 00:00:00 +08:00 = 1796227200
    return 1796227200.0 + hour * 3600 + minute * 60 + second


@pytest.fixture
def db(monkeypatch, tmp_path) -> str:
    path = str(tmp_path / "immutable.db")
    init_immutable_db(path)
    monkeypatch.setenv("IMMUTABLE_DB", path)
    monkeypatch.setattr(sources, "panels_trade_date", lambda: DATE)
    monkeypatch.setattr(
        sources, "load_admission_output", lambda: "limit_up_v1.seal_prob"
    )
    monkeypatch.setattr(
        sources,
        "load_model_columns",
        lambda: [
            {
                "key": "limit_up_v1.seal_prob",
                "model_id": "limit_up_v1",
                "output_name": "seal_prob",
                "label": "封板概率",
                "display_order": 95,
                "format": "prob",
                "unit": None,
                "sortable": True,
            }
        ],
    )
    market_state.tick_cache.reset()
    sources.invalidate_board_reads()
    try:
        yield path
    finally:
        # 全局单例：本文件会往 tick_cache 塞 600001.SH；不清理会污染后续
        # test_first_board_auction / load_day_prices 的“当前会话”分支。
        market_state.tick_cache.reset()
        sources.invalidate_board_reads()


def _seed(path: str, input_ts: float, value: float = 0.9) -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO tipping_mode_snapshot (trade_date, ts_code, time, pct_chg, amount, price) "
        "VALUES (?,?,?,?,?,?)",
        (DATE, CODE, "09:31:00", 10.0, 1.0e7, 11.0),
    )
    conn.execute(
        "INSERT INTO model_score_latest "
        "(trade_date, ts_code, model_id, output_name, model_version, value, input_ts, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (DATE, CODE, "limit_up_v1", "seal_prob", "v1", value, input_ts, "2026-12-03T10:00:00+08:00"),
    )
    conn.commit()
    conn.close()


def _board_tick(hour: int, minute: int, second: int = 0) -> None:
    snap = market_state.tick_cache.get_or_create(CODE)
    snap.tick_ns = _ns(hour, minute, second)


def test_ahead_score_is_dropped(db):
    """分数来自 10:08（因子行），board 当前 tick 还在 09:31 → 不展示。"""
    _seed(db, _epoch_seconds(10, 8, 54))
    _board_tick(9, 31)
    with sources.read_scope():
        rows = tipping_mode.build_rows(DATE)
    assert [row["row_id"] for row in rows] == [CODE]
    assert rows[0]["seal_prob"] is None


def test_behind_or_equal_score_is_kept(db):
    """分数来自 09:01（<= board 09:31）→ 正常展示。"""
    _seed(db, _epoch_seconds(9, 1, 59))
    _board_tick(9, 31)
    with sources.read_scope():
        rows = tipping_mode.build_rows(DATE)
    assert [row["row_id"] for row in rows] == [CODE]
    assert rows[0]["seal_prob"] == pytest.approx(0.9)


def test_unaligned_legacy_input_ts_is_not_filtered(db):
    """老数据 input_ts 是墙钟/跨日 → 无法对齐，保持旧行为（不丢分）。"""
    _seed(db, _epoch_seconds(10, 8, 54) + 86400.0)  # 次日墙钟
    _board_tick(9, 31)
    with sources.read_scope():
        rows = tipping_mode.build_rows(DATE)
    assert rows[0]["seal_prob"] == pytest.approx(0.9)
