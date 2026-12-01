"""QuoteControl 与回放目录解析单元测试。"""

import asyncio

import pytest

from app.quote import control as ctrl_mod
from app.quote.control import (
    QuoteControl,
    list_replay_dates,
    resolve_replay_csv,
)


def _make_replay_root(tmp_path, dates):
    for d in dates:
        day = tmp_path / d
        day.mkdir()
        (day / "limit_tick.csv").write_text(
            "code,time,price,pre_close,open,high,low,upper_limit,lower_limit,recv_idx\n"
            "000001,09:30:00.000,10.0,9.9,9.9,10.1,9.8,10.9,8.9,0\n",
            encoding="utf-8",
        )
    return tmp_path


def test_list_replay_dates_sorted_desc(tmp_path):
    root = _make_replay_root(tmp_path, ["20260909", "20260911", "20260910"])
    (tmp_path / "not-a-date").mkdir()
    assert list_replay_dates(root) == ["20260911", "20260910", "20260909"]


def test_list_replay_dates_missing_root(tmp_path):
    assert list_replay_dates(tmp_path / "nope") == []


def test_resolve_replay_csv(tmp_path):
    root = _make_replay_root(tmp_path, ["20260911"])
    csv_path, data_type = resolve_replay_csv("20260911", root)
    assert csv_path is not None and csv_path.name == "limit_tick.csv"
    assert data_type == "limit_only"  # 无 tick.csv 时降级到 limit_tick.csv
    missing, missing_type = resolve_replay_csv("20260101", root)
    assert missing is None
    assert missing_type == "missing"


@pytest.mark.asyncio
async def test_switch_to_replay_runs_and_consumes(tmp_path, monkeypatch):
    root = _make_replay_root(tmp_path, ["20260911"])
    monkeypatch.setattr(ctrl_mod, "REPLAY_ROOT", root)
    # 避免切换时走真实 Tushare 上下文加载
    import app.market.context as ctx
    monkeypatch.setattr(ctx, "load_for_trade_date", lambda d: None)

    seen = []
    control = QuoteControl(consume=lambda tick: seen.append(tick.code))
    state = await control.switch("replay", date="20260911", speed=0.0)
    assert state.mode == "replay"
    assert state.running is True
    await asyncio.sleep(0.1)  # 让回放任务消费完 1 行
    await control.shutdown()
    assert "000001" in seen


@pytest.mark.asyncio
async def test_switch_replay_rejects_bad_date():
    control = QuoteControl(consume=lambda t: None)
    with pytest.raises(ValueError):
        await control.switch("replay", date="2026", speed=1.0)


@pytest.mark.asyncio
async def test_switch_rejects_unknown_mode():
    control = QuoteControl(consume=lambda t: None)
    with pytest.raises(ValueError):
        await control.switch("bogus")


@pytest.mark.asyncio
async def test_switch_replay_missing_data(tmp_path, monkeypatch):
    monkeypatch.setattr(ctrl_mod, "REPLAY_ROOT", tmp_path)
    control = QuoteControl(consume=lambda t: None)
    with pytest.raises(FileNotFoundError):
        await control.switch("replay", date="20260101", speed=1.0)


@pytest.mark.asyncio
async def test_pause_resume_seek(tmp_path, monkeypatch):
    root = _make_replay_root(tmp_path, ["20260911"])
    monkeypatch.setattr(ctrl_mod, "REPLAY_ROOT", root)
    import app.market.context as ctx
    monkeypatch.setattr(ctx, "load_for_trade_date", lambda d: None)

    control = QuoteControl(consume=lambda t: None)
    await control.switch("replay", date="20260911", speed=0.0)

    st = await control.pause()
    assert st.paused is True
    st = await control.resume()
    assert st.paused is False

    st = await control.seek("09:31")
    assert st.seeking is True or st.paused is True  # seek 中或已到达
    await control.shutdown()


@pytest.mark.asyncio
async def test_seek_rejects_when_not_replay():
    control = QuoteControl(consume=lambda t: None)
    with pytest.raises(ValueError):
        await control.seek("09:31")


@pytest.mark.asyncio
async def test_seek_rejects_bad_time(tmp_path, monkeypatch):
    root = _make_replay_root(tmp_path, ["20260911"])
    monkeypatch.setattr(ctrl_mod, "REPLAY_ROOT", root)
    import app.market.context as ctx
    monkeypatch.setattr(ctx, "load_for_trade_date", lambda d: None)
    control = QuoteControl(consume=lambda t: None)
    await control.switch("replay", date="20260911", speed=0.0)
    with pytest.raises(ValueError):
        await control.seek("not-a-time")
    await control.shutdown()
