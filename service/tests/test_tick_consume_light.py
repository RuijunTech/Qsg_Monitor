"""`TICK_CONSUME_LIGHT=1`：回放轻量消费只跳报警/题材/分钟K聚合，其余必须保留。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import app.main as main


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def make(self, name: str):
        def _fn(*args, **kwargs):
            self.calls.append(name)

        return _fn


@pytest.fixture
def wired(monkeypatch):
    """把 _consume_tick 的 7 个协作者全部换成记录器。"""
    rec = _Recorder()

    monkeypatch.setattr(
        main.state, "quote_engine", SimpleNamespace(evaluate=lambda tick: [])
    )
    monkeypatch.setattr(main.state.bus, "publish", rec.make("alerts"))
    monkeypatch.setattr(
        main.market_state.tick_cache, "update", rec.make("tick_cache")
    )
    monkeypatch.setattr(main.tipping_mode, "update_tick", rec.make("tipping_mode"))
    monkeypatch.setattr(main, "update_auction_limit", rec.make("auction_limit"))
    monkeypatch.setattr(main, "record_auction_snapshot", rec.make("auction_snapshot"))
    monkeypatch.setattr(
        main.sector_state, "sector_engine", SimpleNamespace(process=rec.make("sector"))
    )
    monkeypatch.setattr(
        main.async_bar_aggregator, "update", rec.make("bar_aggregator")
    )
    return rec


def _tick():
    return SimpleNamespace(code="600000", time="10:00:00")


def test_full_consume_runs_all_stages(monkeypatch, wired):
    monkeypatch.setattr(main, "_LIGHT_CONSUME", False)

    main._consume_tick(_tick())

    assert wired.calls == [
        "tick_cache",
        "tipping_mode",
        "auction_limit",
        "auction_snapshot",
        "sector",
        "bar_aggregator",
    ]


def test_light_consume_keeps_board_dependencies(monkeypatch, wired):
    """轻量模式必须保留 tick_cache / 翘板 / 竞价；只跳报警、题材、分钟K。"""
    monkeypatch.setattr(main, "_LIGHT_CONSUME", True)

    main._consume_tick(_tick())

    assert wired.calls == [
        "tick_cache",  # prev_pool / 最新价列 / 组级四价
        "tipping_mode",  # 翘板模式04 唯一写入路径
        "auction_limit",  # 看板竞价列
        "auction_snapshot",  # 看板竞价列落库
    ]
    assert "sector" not in wired.calls
    assert "bar_aggregator" not in wired.calls
    assert "alerts" not in wired.calls


def test_light_consume_survives_stage_errors(monkeypatch, wired):
    """单步异常不中断（热路径容错语义不变）。"""

    def boom(*args, **kwargs):
        raise RuntimeError("db gone")

    monkeypatch.setattr(main, "_LIGHT_CONSUME", True)
    monkeypatch.setattr(main.tipping_mode, "update_tick", boom)

    main._consume_tick(_tick())  # 不抛

    assert wired.calls[0] == "tick_cache"
    assert "auction_limit" in wired.calls
