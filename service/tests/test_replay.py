"""历史回放引擎 + 指标 + 装载测试（合成数据，离线）。"""

from app.replay.engine import HistoricalSnapshot, ReplayEngine
from app.replay.loader import build_snapshots
from app.replay.metrics import validate
from app.replay.signals import PctChangeSignal, TurnoverNormSignal


def make_snapshots(n: int = 8) -> list[HistoricalSnapshot]:
    """score 与 next_day_return 正相关（score = 10 * next_day_return）。"""
    snaps = []
    for i in range(n):
        close = 10.0 + i  # 10, 11, ... 17
        snaps.append(
            HistoricalSnapshot(
                symbol="X",
                date=f"2026-01-{i + 1:02d}",
                fields={"close": close, "prev_close": 10.0, "turnover_rate": 5.0},
                next_day_return=0.01 * i,  # 0, 0.01, ... 0.07
            )
        )
    return snaps


def test_replay_produces_records():
    engine = ReplayEngine()
    records = engine.replay([PctChangeSignal(), TurnoverNormSignal()], make_snapshots())
    assert len(records) == 8 * 2
    ids = {r.signal_id for r in records}
    assert ids == {"pct_change", "turnover_norm"}


def test_validate_positive_correlation():
    engine = ReplayEngine()
    records = engine.replay([PctChangeSignal()], make_snapshots())
    result = validate(records)
    assert result["pct_change"]["count"] == 8
    # score 与 next_day_return 完全线性正相关 → pearson ≈ 1
    assert result["pct_change"]["pearson"] > 0.99
    assert result["pct_change"]["top_minus_bottom"] > 0


def test_build_snapshots_computes_next_day_return():
    records = [
        {"symbol": "A", "trade_date": "2026-01-01", "close": 10.0, "prev_close": 9.0},
        {"symbol": "A", "trade_date": "2026-01-02", "close": 11.0, "prev_close": 10.0},
    ]
    snaps = build_snapshots(records)
    assert len(snaps) == 2
    assert snaps[0].next_day_return == 0.1  # (11-10)/10
    assert snaps[1].next_day_return is None  # 最后一日无次日
