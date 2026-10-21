"""close_watcher 触发判定（issue #58）：close_seen/15:05 组合、每日一次、覆盖轮、重试、截止。"""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from app.runner.close_watcher import CloseWatcher

CST = ZoneInfo("Asia/Shanghai")
DAY = datetime(2026, 10, 20, tzinfo=CST)


def _at(h, m, s=0):
    return DAY + timedelta(hours=h, minutes=m, seconds=s)


def _watcher(now, tick_ns, calls, *, rc=0, mode="live"):
    w = CloseWatcher(
        now=lambda: now,
        tick_ns=lambda: tick_ns,
        live_mode=lambda: mode,
        run_job=lambda date: (calls.append((now, date)) or rc),
    )
    return w


def test_no_trigger_before_close_tick_or_1505():
    calls = []
    w = _watcher(_at(14, 59), 14 * 3600 * 10**9 + 59 * 60 * 10**9, calls)
    assert w.tick() == "wait"
    # 见到 15:00 tick 但墙钟未到 15:05
    w = _watcher(_at(15, 1), 15 * 3600 * 10**9, calls)
    assert w.tick() == "wait"
    assert calls == []


def test_triggers_once_after_1505_with_close_tick():
    calls = []
    w = _watcher(_at(15, 5), 15 * 3600 * 10**9, calls)
    assert w.tick() == "run:close:rc=0"
    assert w.tick() == "wait"  # 每日一次：不再触发
    assert len(calls) == 1


def test_coverage_run_at_1540_unconditionally():
    calls = []
    w = _watcher(_at(15, 6), 15 * 3600 * 10**9, calls)
    w.tick()  # close
    assert w.tick() == "wait"  # 15:07~15:39 静默
    w._now = lambda: _at(15, 40)
    assert w.tick() == "run:coverage:rc=0"
    w._now = lambda: _at(15, 41)
    assert w.tick() == "wait"  # 覆盖轮也只跑一次
    assert len(calls) == 2


def test_retryable_rc_schedules_retry_until_deadline():
    calls = []
    w = _watcher(_at(15, 5), 15 * 3600 * 10**9, calls, rc=2)
    assert w.tick() == "run:close:rc=2"
    w._now = lambda: _at(15, 10)
    assert w.tick() == "wait"  # 未到重试点（15:15）
    w._now = lambda: _at(15, 15)
    assert w.tick() == "run:retry:rc=2"
    w._now = lambda: _at(15, 50)
    assert w.tick() == "run:coverage:rc=2"
    w._now = lambda: _at(16, 0)
    assert w.tick() == "deadline"  # 截止：不再跑
    w._now = lambda: _at(16, 5)
    assert w.tick() == "deadline"
    assert len(calls) == 3


def test_non_retryable_rc_does_not_retry():
    calls = []
    w = _watcher(_at(15, 5), 15 * 3600 * 10**9, calls, rc=4)
    assert w.tick() == "run:close:rc=4"
    w._now = lambda: _at(15, 30)
    assert w.tick() == "wait"  # 池空/配置错：不重试
    assert len(calls) == 1


def test_no_close_tick_by_deadline_alerts_and_never_runs():
    calls = []
    w = _watcher(_at(15, 6), 14 * 3600 * 10**9, calls)
    assert w.tick() == "wait"
    w._now = lambda: _at(16, 0)
    assert w.tick() == "deadline"
    assert w.state.deadline_alerted and not w.state.close_seen
    assert calls == []  # 从未触发


def test_replay_mode_never_arms_close_seen():
    calls = []
    w = _watcher(_at(15, 6), 15 * 3600 * 10**9, calls, mode="replay")
    assert w.tick() == "guard:mode"
    assert not w.state.close_seen
    assert calls == []


def test_new_day_resets_state():
    calls = []
    w = _watcher(_at(15, 5), 15 * 3600 * 10**9, calls)
    w.tick()
    w._now = lambda: _at(23, 0)
    assert w.tick() == "deadline"  # 过截止：只补终态，不再跑
    # 次日：状态重置（重启允许再触发的同族语义）
    next_day = datetime(2026, 10, 21, 15, 6, tzinfo=CST)
    w._now = lambda: next_day
    assert w.tick() == "run:close:rc=0"
    assert w.state.date == "20261021"
    assert len(calls) == 2
