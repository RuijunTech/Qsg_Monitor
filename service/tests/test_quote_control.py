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
        # list_replay_dates 按 MDBX 目录（含 mdbx.dat）判定可用交易日
        (day / "mdbx.dat").touch()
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
    assert resolve_replay_csv("20260911", root).name == "limit_tick.csv"
    assert resolve_replay_csv("20260101", root) is None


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


def test_date_from_path_extracts_trade_date():
    assert QuoteControl._date_from_path("/x/data/replay/20260910/limit_tick.csv") == "20260910"
    assert QuoteControl._date_from_path("/x/foo/limit_tick.csv") == ""


@pytest.mark.asyncio
async def test_env_replay_sets_trade_date_and_loads_context(tmp_path, monkeypatch):
    """env 回放（QUOTE_REPLAY_CSV）必须带上回放日 + 加载回放上下文。

    回归：以前 `start_initial` 两个都不做，`state.date=""` → `_current_trade_date()` 回落
    日历今天，把历史回放数据写到今天。
    """
    csv = tmp_path / "20260910" / "limit_tick.csv"
    csv.parent.mkdir(parents=True)
    csv.write_text("code,time,price\n", encoding="utf-8")
    monkeypatch.setenv("QUOTE_REPLAY_CSV", str(csv))
    monkeypatch.delenv("QUOTE_REPLAY_DATE", raising=False)
    monkeypatch.delenv("QUOTE_PREV_DATE", raising=False)

    seen: dict = {}
    import app.market.context as ctx

    monkeypatch.setattr(ctx, "load_for_trade_date", lambda d: seen.__setitem__("date", d))

    control = QuoteControl(consume=lambda t: None)
    await control.start_initial()
    assert control.state.date == "20260910"  # 回放日不再回落今天
    assert seen.get("date") == "20260910"  # 且加载了该日的回放上下文
    await control.shutdown()
