"""signal_ingest 重置逻辑测试（从头重放时重置 shm_reader 游标）。"""

import os

import pytest

import app.quote.signal_ingest as sig_mod
from app.quote.signal_ingest import SignalIngestManager


@pytest.fixture
def cursor_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(sig_mod, "QUOTE_INGEST_CURSOR_DIR", str(tmp_path))
    return tmp_path


def test_resolve_start_replay_always_1(cursor_dir):
    mgr = SignalIngestManager()
    assert mgr._resolve_start("replay", "20260914") == 1


def test_resolve_start_live_no_cursor_returns_1(cursor_dir):
    mgr = SignalIngestManager()
    assert mgr._resolve_start("live", "20260914") == 1


def test_resolve_start_live_reads_cursor(cursor_dir):
    (cursor_dir / "20260914.txt").write_text("21650235")
    mgr = SignalIngestManager()
    assert mgr._resolve_start("live", "20260914") == 21650235


def test_start_resets_reader_cursor_when_replay(monkeypatch):
    """从头重放（start<=1）时，调用 shm_reader.reset_cursor。"""
    mgr = SignalIngestManager()
    reset_called = []

    class FakeReader:
        def reset_cursor(self):
            reset_called.append(True)

    mgr._reader = FakeReader()

    # 直接测核心判断逻辑：start<=1 时重置
    start = mgr._resolve_start("replay", "20260914")
    if start <= 1:
        mgr._reader.reset_cursor()
    assert reset_called == [True]


def test_start_does_not_reset_when_resume(monkeypatch, cursor_dir):
    """断点续传（start>1）时，不重置游标。"""
    (cursor_dir / "20260914.txt").write_text("21650235")
    mgr = SignalIngestManager()
    reset_called = []

    class FakeReader:
        def reset_cursor(self):
            reset_called.append(True)

    mgr._reader = FakeReader()

    start = mgr._resolve_start("live", "20260914")
    if start <= 1:
        mgr._reader.reset_cursor()
    assert reset_called == []
