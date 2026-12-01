# service/tests/test_quote_startup.py
"""QuoteControl 启动/建源 env-var 配置测试（原 build_quote_runner 迁移到 QuoteControl）。"""
from pathlib import Path

import pytest

from app.quote.control import QuoteControl
from app.quote.csv_replay import CsvReplayQuoteSource
from app.quote.live_json import LiveJsonQuoteSource

FIXTURE = Path(__file__).parent / "fixtures" / "quote_ticks_sample.csv"


def _control() -> QuoteControl:
    return QuoteControl(consume=lambda tick: None)


def test_build_source_live():
    """live 模式建 LiveJsonQuoteSource。"""
    src, csv_path, data_type = _control()._build_source("live", "", 0.0)
    assert isinstance(src, LiveJsonQuoteSource)
    assert csv_path == ""
    assert data_type == "live"


def test_build_source_live_host_port(monkeypatch):
    """QUOTE_LIVE_HOST/PORT 传递给 LiveJsonQuoteSource。"""
    monkeypatch.setenv("QUOTE_LIVE_HOST", "192.168.1.10")
    monkeypatch.setenv("QUOTE_LIVE_PORT", "9999")
    src, _, _ = _control()._build_source("live", "", 0.0)
    assert isinstance(src, LiveJsonQuoteSource)
    assert src._host == "192.168.1.10"
    assert src._port == 9999


@pytest.mark.asyncio
async def test_start_initial_replay_when_csv_env(monkeypatch):
    """QUOTE_REPLAY_CSV 已设定时初始进入 replay（CsvReplayQuoteSource）。"""
    monkeypatch.setenv("QUOTE_REPLAY_CSV", str(FIXTURE))
    monkeypatch.setenv("QUOTE_REPLAY_SPEED", "5")
    monkeypatch.delenv("QUOTE_PREV_DATE", raising=False)
    control = _control()
    await control.start_initial()
    assert control.state.mode == "replay"
    assert isinstance(control._source, CsvReplayQuoteSource)
    assert control._source._speed == 5.0  # type: ignore[union-attr]
    await control.shutdown()


@pytest.mark.asyncio
async def test_start_initial_live_when_no_csv_env(monkeypatch):
    """CSV 未设定时初始进入 live。"""
    monkeypatch.delenv("QUOTE_REPLAY_CSV", raising=False)
    monkeypatch.delenv("QUOTE_PREV_DATE", raising=False)
    control = _control()
    await control.start_initial()
    assert control.state.mode == "live"
    assert isinstance(control._source, LiveJsonQuoteSource)
    await control.shutdown()
