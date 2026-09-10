# service/tests/test_quote_startup.py
"""Tests for QuoteRunner assembly via env-var config."""
from pathlib import Path

from app.main import build_quote_runner
from app.quote.csv_replay import CsvReplayQuoteSource
from app.quote.live_json import LiveJsonQuoteSource
from app.quote.runner import QuoteRunner

FIXTURE = Path(__file__).parent / "fixtures" / "quote_ticks_sample.csv"


def test_build_quote_runner_live_when_no_csv_env(monkeypatch):
    """CSV 未设定时应返回实时模式 Runner（LiveJsonQuoteSource）。"""
    monkeypatch.delenv("QUOTE_REPLAY_CSV", raising=False)
    monkeypatch.delenv("QUOTE_PREV_DATE", raising=False)
    runner = build_quote_runner()
    assert isinstance(runner, QuoteRunner)
    assert isinstance(runner._source, LiveJsonQuoteSource)


def test_build_quote_runner_csv_when_csv_env_set(monkeypatch):
    """CSV 已设定时应返回回放模式 Runner（CsvReplayQuoteSource）。"""
    monkeypatch.setenv("QUOTE_REPLAY_CSV", str(FIXTURE))
    monkeypatch.delenv("QUOTE_PREV_DATE", raising=False)
    runner = build_quote_runner()
    assert isinstance(runner, QuoteRunner)
    assert isinstance(runner._source, CsvReplayQuoteSource)


def test_build_quote_runner_with_delay(monkeypatch):
    monkeypatch.setenv("QUOTE_REPLAY_CSV", str(FIXTURE))
    monkeypatch.setenv("QUOTE_REPLAY_DELAY", "0.5")
    monkeypatch.delenv("QUOTE_PREV_DATE", raising=False)
    runner = build_quote_runner()
    assert isinstance(runner, QuoteRunner)
    assert runner._source._delay == 0.5  # type: ignore[union-attr]


def test_build_quote_runner_live_host_port(monkeypatch):
    """QUOTE_LIVE_HOST/PORT 应传递给 LiveJsonQuoteSource。"""
    monkeypatch.delenv("QUOTE_REPLAY_CSV", raising=False)
    monkeypatch.setenv("QUOTE_LIVE_HOST", "192.168.1.10")
    monkeypatch.setenv("QUOTE_LIVE_PORT", "9999")
    monkeypatch.delenv("QUOTE_PREV_DATE", raising=False)
    runner = build_quote_runner()
    assert isinstance(runner._source, LiveJsonQuoteSource)
    assert runner._source._host == "192.168.1.10"
    assert runner._source._port == 9999
