# service/tests/test_quote_startup.py
"""Tests for QuoteRunner assembly via env-var config (Task 9)."""
import os
from pathlib import Path

from app.main import build_quote_runner
from app.quote.runner import QuoteRunner

FIXTURE = Path(__file__).parent / "fixtures" / "quote_ticks_sample.csv"


def test_build_quote_runner_none_without_env(monkeypatch):
    monkeypatch.delenv("QUOTE_REPLAY_CSV", raising=False)
    assert build_quote_runner() is None


def test_build_quote_runner_with_csv_env(monkeypatch):
    monkeypatch.setenv("QUOTE_REPLAY_CSV", str(FIXTURE))
    monkeypatch.delenv("QUOTE_PREV_DATE", raising=False)
    runner = build_quote_runner()
    assert isinstance(runner, QuoteRunner)


def test_build_quote_runner_with_delay(monkeypatch):
    monkeypatch.setenv("QUOTE_REPLAY_CSV", str(FIXTURE))
    monkeypatch.setenv("QUOTE_REPLAY_DELAY", "0.5")
    monkeypatch.delenv("QUOTE_PREV_DATE", raising=False)
    runner = build_quote_runner()
    assert isinstance(runner, QuoteRunner)
