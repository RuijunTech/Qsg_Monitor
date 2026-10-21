"""盘后日终打分常驻 watcher（issue #58）：``python -m app.runner.close_watcher``。

B 方案触发（已确认）：

- 轮询实时快照段的全市场最新 tick 时间；``close_seen = tick >= 15:00:00``（含等于）；
- ``close_seen && 墙钟 >= 15:05`` → 拉起一次 ``close_main``（子进程）并等它结束；
- 进程内每日一次；**重启允许再触发**（无持久化去重，任务本身幂等覆盖）；
- 仅 live 模式 + 当日生效（读 quote_state；回放/联调不触发）；
- 15:05 仍无 close_seen → 不触发；到 16:00 截止仍无 → 告警一次。

重试调度（Q14）：

- 上次 rc ∈ {2,3}（数据不完整/推理异常）→ 每 10 分钟重试至 16:00；
- 15:40 无条件覆盖跑一轮（防部分标的缺行，Q3=a 下唯一自动兜底）；
- 16:00 后不再跑，写终态状态。

告警 = 日志 + 状态 JSON（``<status_dir>/close_watcher.json``），无外部推送。
"""

from __future__ import annotations

import json
import logging
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from ..persistence.snapshot_reader import MarketSnapshotReader

logger = logging.getLogger("qsg.runner.close_watcher")

CST = ZoneInfo("Asia/Shanghai")
SNAPSHOT_SEGMENT = os.getenv("MARKET_SNAPSHOT_SEGMENT", "/dev/shm/qsg_aggregation_snapshot")
QUOTE_STATE_DB = os.getenv("QUOTE_STATE_DB", "/nas/qsg_monitor/state/quote_state.db")


def _hms_ns(text: str) -> int:
    """``HH:MM[:SS[.fff]]`` → 当日内纳秒。"""
    parts = text.split(":")
    h = int(parts[0]) if len(parts) > 0 else 0
    m = int(parts[1]) if len(parts) > 1 else 0
    rest = parts[2] if len(parts) > 2 else "0"
    if "." in rest:
        s_text, frac = rest.split(".", 1)
        ms = int((frac + "00")[:3])
    else:
        s_text, ms = rest, 0
    return (h * 3600 + m * 60 + int(s_text)) * 1_000_000_000 + ms * 1_000_000


@dataclass
class WatcherState:
    """每日重置的内存态（重启即丢 = 允许再触发）。"""

    date: str = ""
    close_seen: bool = False
    triggered: bool = False
    coverage_done: bool = False
    deadline_alerted: bool = False
    final_logged: bool = False
    last_rc: Optional[int] = None
    last_run_at: Optional[str] = None
    runs: int = 0
    next_retry_at: Optional[str] = None  # ISO（序列化用）；判定用内存字段
    _next_retry: Optional[datetime] = None

    def reset(self, date: str) -> None:
        self.date = date
        self.close_seen = False
        self.triggered = False
        self.coverage_done = False
        self.deadline_alerted = False
        self.final_logged = False
        self.last_rc = None
        self.last_run_at = None
        self.runs = 0
        self.next_retry_at = None
        self._next_retry = None


class CloseWatcher:
    """触发判定与重试调度（时钟/tick/模式/任务全部可注入）。"""

    def __init__(
        self,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(CST),
        tick_ns: Callable[[], int] = None,  # type: ignore[assignment]
        live_mode: Callable[[], str] = None,  # type: ignore[assignment]
        run_job: Callable[[str], int] = None,  # type: ignore[assignment]
        close_ns: int = None,  # type: ignore[assignment]
        trigger_ns: int = None,  # type: ignore[assignment]
        coverage_ns: int = None,  # type: ignore[assignment]
        deadline_ns: int = None,  # type: ignore[assignment]
        retry_interval: timedelta = None,  # type: ignore[assignment]
        status_path: Optional[Path] = None,
    ) -> None:
        self._now = now
        self._tick_ns = tick_ns or _default_tick_ns
        self._live_mode = live_mode or _default_live_mode
        self._run_job = run_job or _default_run_job
        self.close_ns = close_ns if close_ns is not None else _hms_ns(
            os.getenv("QSG_CLOSE_TICK_TIME", "15:00:00"))
        self.trigger_ns = trigger_ns if trigger_ns is not None else _hms_ns(
            os.getenv("QSG_CLOSE_TRIGGER", "15:05"))
        self.coverage_ns = coverage_ns if coverage_ns is not None else _hms_ns(
            os.getenv("QSG_CLOSE_COVERAGE", "15:40"))
        self.deadline_ns = deadline_ns if deadline_ns is not None else _hms_ns(
            os.getenv("QSG_CLOSE_DEADLINE", "16:00"))
        self.retry_interval = retry_interval or timedelta(
            minutes=float(os.getenv("QSG_CLOSE_RETRY_MIN", "10")))
        self.status_path = status_path
        self.state = WatcherState()

    # ── 判定（每轮调用；返回动作描述便于日志/测试）──────────────────────

    def tick(self) -> str:
        now = self._now()
        today = now.strftime("%Y%m%d")
        if self.state.date != today:
            logger.info("watcher: 新交易日 %s（状态重置）", today)
            self.state.reset(today)

        mode = self._live_mode()
        if mode and mode != "live":
            return "guard:mode"  # 回放/联调：不更新 close_seen，不触发
        if not self.state.close_seen:
            ns = self._tick_ns()
            if ns >= self.close_ns:
                self.state.close_seen = True
                logger.info("watcher: 见到收盘 tick（%d ns >= %d），等 %s 触发",
                            ns, self.close_ns, _fmt_hms(self.trigger_ns))
                self._write_status()

        day_ns = _day_ns(now)
        # 截止后：不再跑；补一次终态/告警。
        if day_ns >= self.deadline_ns:
            if self.state._next_retry is not None or not self.state.final_logged:
                self.state._next_retry = None
                self.state.next_retry_at = None
                self.state.final_logged = True
                if self.state.close_seen:
                    logger.info("watcher: 到截止 %s（runs=%d last_rc=%s）",
                                _fmt_hms(self.deadline_ns), self.state.runs, self.state.last_rc)
                elif not self.state.deadline_alerted:
                    self.state.deadline_alerted = True
                    logger.error("watcher: 到截止 %s 仍未见收盘 tick，当日不产生终值（告警）",
                                 _fmt_hms(self.deadline_ns))
                self._write_status()
            return "deadline"

        reason = self._should_run(now, day_ns)
        if reason is None:
            return "wait"
        return self._run(today, now, reason)

    def _should_run(self, now: datetime, day_ns: int) -> Optional[str]:
        st = self.state
        if not st.close_seen:
            return None
        if not st.triggered and day_ns >= self.trigger_ns:
            return "close"
        if st.triggered and not st.coverage_done and day_ns >= self.coverage_ns:
            return "coverage"
        if st._next_retry is not None and now >= st._next_retry:
            return "retry"
        return None

    def _run(self, date: str, now: datetime, reason: str) -> str:
        st = self.state
        logger.info("watcher: 触发日终任务（%s）", reason)
        rc = self._run_job(date)
        st.runs += 1
        st.last_rc = rc
        st.last_run_at = now.isoformat(timespec="seconds")
        if reason == "close":
            st.triggered = True
        elif reason == "coverage":
            st.coverage_done = True
        if rc in (2, 3):  # RETRYABLE_RCS（close_main 契约）
            nxt = now + self.retry_interval
            if _day_ns(nxt) >= self.deadline_ns:
                st._next_retry = None
                st.next_retry_at = None
                logger.warning("watcher: rc=%s，但下次重试已过截止，不再重试", rc)
            else:
                st._next_retry = nxt
                st.next_retry_at = nxt.isoformat(timespec="seconds")
                logger.warning("watcher: rc=%s（%s），%s 后重试", rc, reason, st.next_retry_at)
        else:
            st._next_retry = None
            st.next_retry_at = None
            logger.info("watcher: 日终任务结束 rc=%s（%s）", rc, reason)
        self._write_status()
        return f"run:{reason}:rc={rc}"

    def _write_status(self) -> None:
        if self.status_path is None:
            return
        try:
            self.status_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "updated_at": datetime.now(CST).isoformat(timespec="seconds"),
                "params": {
                    "close": self.close_ns, "trigger": self.trigger_ns,
                    "coverage": self.coverage_ns, "deadline": self.deadline_ns,
                    "retry_min": self.retry_interval.total_seconds() / 60,
                },
                **asdict(self.state),
            }
            payload.pop("_next_retry", None)
            tmp = self.status_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(self.status_path)
        except OSError as exc:
            logger.warning("watcher: 写状态失败：%s", exc)


def _day_ns(now: datetime) -> int:
    return (
        now.hour * 3600 + now.minute * 60 + now.second
    ) * 1_000_000_000 + now.microsecond * 1000


def _fmt_hms(ns: int) -> str:
    secs, ms = divmod(ns // 1_000_000, 1000)
    h, r = divmod(secs, 3600)
    m, s = divmod(r, 60)
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def _default_tick_ns() -> int:
    reader = MarketSnapshotReader(SNAPSHOT_SEGMENT)
    if not reader.open():
        return 0
    try:
        return reader.market_time_ns()
    finally:
        reader.close()


def _default_live_mode() -> str:
    try:
        conn = sqlite3.connect(f"file:{QUOTE_STATE_DB}?mode=ro", uri=True, timeout=5)
        try:
            row = conn.execute("SELECT mode FROM quote_state WHERE id = 1").fetchone()
            return str(row[0]) if row else ""
        finally:
            conn.close()
    except sqlite3.Error:
        return ""  # 状态库不可读：不阻塞（仅缺守卫），日志里能看出来


def _default_run_job(date: str) -> int:
    service_root = Path(__file__).resolve().parents[2]
    proc = subprocess.run(
        [sys.executable, "-m", "app.runner.close_main", "--date", date],
        cwd=service_root, check=False,
    )
    return proc.returncode


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    status_dir = Path(os.getenv("QSG_CLOSE_STATUS_DIR", "").strip() or "/nas/qsg_monitor/status")
    watcher = CloseWatcher(status_path=status_dir / "close_watcher.json")
    stop = threading.Event()

    def _term(signum, _frame):  # pragma: no cover - 信号路径
        logger.info("watcher: 收到信号 %s，退出", signum)
        stop.set()

    signal.signal(signal.SIGTERM, _term)
    signal.signal(signal.SIGINT, _term)
    logger.info(
        "watcher: 启动（close=%s trigger=%s coverage=%s deadline=%s）",
        _fmt_hms(watcher.close_ns), _fmt_hms(watcher.trigger_ns),
        _fmt_hms(watcher.coverage_ns), _fmt_hms(watcher.deadline_ns),
    )
    poll = float(os.getenv("QSG_CLOSE_POLL_S", "5"))
    while not stop.wait(poll):
        try:
            watcher.tick()
        except Exception:  # noqa: BLE001 - 常驻进程不可死
            logger.exception("watcher: tick 异常（继续）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
