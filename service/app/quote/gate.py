"""当日 MDBX 门闩（gate）+ 子进程监督原语。

背景：quote_server 在 09:15 才创建当日 MDBX 库
(``<MDBX_ROOT>/<YYYYMMDD>/mdbx.dat``)，而后端 09:00 就启动。为此：

- 决定 2：live 不再立即 spawn Rust reader，先等门闩（``mdbx.dat`` 出现）
- 决定 3：门闩打开后各链路一起启动 —— 消费者 ``await`` 同一个 gate
- 决定 5：盘中「数据未就绪」类失败退回等待，而不是判死
- Q3：等待有效期至 ``QUOTE_DATA_WAIT_UNTIL``（默认 16:00），超时终态 ``gave_up``
- Q4：固定间隔轮询（默认 1s）
- Q6：不新增接口字段，状态只落日志
- Q7：快速失败限流（60s/10 次）+ 退避重启（10/30/120s，1h 内 5 次）

不变量：``MdbxDataGate.arm`` 幂等 —— QuoteControl 与 SignalIngestManager
各自调用不会互相顶掉（同一天已在等待中则复用当前 generation）。
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections import deque
from datetime import datetime, time as dtime
from typing import Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

_TZ = ZoneInfo("Asia/Shanghai")

# MDBX 数据根目录（本模块是唯一 owner，其余模块 re-export）
MDBX_ROOT = os.getenv("QUOTE_MDBX_ROOT", "/srv/quote/data")
MDBX_FILENAME = "mdbx.dat"

# 门闩轮询间隔（Q4：固定间隔，默认 1s）
GATE_POLL_MS = int(os.getenv("QUOTE_GATE_POLL_MS", "1000"))
# 等待截止时刻（Q3：默认 16:00，HH:MM，Asia/Shanghai）
GATE_WAIT_UNTIL = os.getenv("QUOTE_DATA_WAIT_UNTIL", "16:00").strip() or "16:00"
# 「等数据」场景的重试节奏：不消耗崩溃预算
GATE_RETRY_INTERVAL = GATE_POLL_MS / 1000.0

# 子进程 stderr 环形缓冲行数（Q8：用于退出归因）
STDERR_TAIL_LINES = 20

# ── 门闩结果 ────────────────────────────────────────────────────────────
OPEN = "open"              # mdbx.dat 已出现
GAVE_UP = "gave_up"        # 超过等待截止时刻仍无数据
SUPERSEDED = "superseded"  # 被取消 / 被新的布防顶掉
WAITING = "waiting"        # 尚未就绪、仍在等待（非阻塞查询用）

# ── 退出归因 ────────────────────────────────────────────────────────────
CLEAN = "clean"          # rc == 0：正常退出（如回放读到底）
NOT_READY = "not_ready"  # 数据未就绪 / 环境恢复中：退回门闩等待
CRASHED = "crashed"      # 其他非 0 退出：走退避重启预算

# 「数据未就绪 / 环境恢复中」类 stderr 特征：退回门闩等待，不判崩溃。
# 来源：quotedb("dir not found")、factor-live("MDBX 日期目录不存在")、
#       MDBX 崩溃恢复("WANNA_RECOVERY"/"needs recovery")。
NOT_READY_PATTERNS = (
    "dir not found",
    "mdbx 日期目录不存在",
    "date dir not found",
    "wanna_recovery",
    "needs recovery",
)

# 退避重启口径：与因子宿主（_FACTOR_RESTART_*）一致，见决定 4
RESTART_BACKOFF = (10.0, 30.0, 120.0)
RESTART_WINDOW = 3600.0
RESTART_MAX = 5
FAST_FAIL_WINDOW = 60.0
FAST_FAIL_MAX = 10


def _parse_hhmm(value: str) -> tuple[int, int]:
    """解析 ``HH:MM`` / ``HH:MM:SS``；非法值回落到 16:00 并告警。"""
    try:
        parts = value.split(":")
        hour, minute = int(parts[0]), int(parts[1])
        if 0 <= hour < 24 and 0 <= minute < 60:
            return hour, minute
    except (IndexError, ValueError):
        pass
    logger.warning("mdbx gate: QUOTE_DATA_WAIT_UNTIL 非法（%r），回落 16:00", value)
    return 16, 0


def db_dir(date: str, root: Optional[str] = None) -> str:
    """当日 MDBX 库目录 ``<root>/<YYYYMMDD>``。"""
    return os.path.join(root or MDBX_ROOT, date)


def mdbx_ready(date: str, root: Optional[str] = None) -> bool:
    """当日 MDBX 库是否已就绪（``mdbx.dat`` 存在）。

    只认 ``mdbx.dat``（与 replay / list_replay_dates 口径一致）：目录可能先建、
    MDBX env 尚未初始化。
    """
    return os.path.isfile(os.path.join(db_dir(date, root), MDBX_FILENAME))


def wait_deadline(now: Optional[datetime] = None) -> datetime:
    """等待截止时刻：**现实当天**的 ``QUOTE_DATA_WAIT_UNTIL``。

    用现实日期而非交易日（QUOTE_TRADE_DATE 覆盖只影响「今天是不是交易日」的
    判定，不搬动墙钟）。
    """
    hour, minute = _parse_hhmm(GATE_WAIT_UNTIL)
    base = now or datetime.now(_TZ)
    return datetime.combine(base.date(), dtime(hour, minute), tzinfo=_TZ)


def gate_status(date: str) -> str:
    """非阻塞查询门闩状态（供轮询循环用）：open / gave_up / waiting。"""
    if mdbx_ready(date):
        return OPEN
    if datetime.now(_TZ) >= wait_deadline():
        return GAVE_UP
    return WAITING


class MdbxDataGate:
    """当日 MDBX 门闩：轮询 ``mdbx.dat``，把结果广播给所有等待者。

    等待者通过 ``arm()`` 拿 generation，再 ``await wait(gen)``：

    - ``open``：门闩打开，可以启动链路
    - ``gave_up``：到截止时刻仍无数据（当日无行情）
    - ``superseded``：被取消 / 被新的布防顶掉（模式切换、服务停止）
    """

    def __init__(self) -> None:
        self._gen = 0
        self._date = ""
        self._task: asyncio.Task | None = None
        self._outcome: str | None = None
        self._event = asyncio.Event()

    @property
    def generation(self) -> int:
        return self._gen

    @property
    def date(self) -> str:
        return self._date

    @property
    def outcome(self) -> str | None:
        return self._outcome

    def arm(self, date: str) -> int:
        """布防：开始等待 ``date`` 当日 MDBX。

        幂等：同一天已在等待中（未出结果）则直接复用当前 generation，
        这样 QuoteControl 与 SignalIngestManager 各自 arm 不会互相顶掉。
        """
        if (
            self._date == date
            and self._outcome is None
            and self._task is not None
            and not self._task.done()
        ):
            return self._gen

        self.cancel()
        self._gen += 1
        self._date = date
        self._outcome = None
        self._event = asyncio.Event()
        self._task = asyncio.create_task(self._poll(self._gen, date), name="mdbx-gate")
        if mdbx_ready(date):
            logger.info("mdbx gate: 当日行情已就绪，门闩立即可开 db=%s", db_dir(date))
        else:
            logger.info(
                "mdbx gate: 开始等待当日行情 db=%s poll=%dms 截止=%s",
                db_dir(date),
                GATE_POLL_MS,
                wait_deadline().strftime("%H:%M"),
            )
        return self._gen

    async def wait(self, gen: int) -> str:
        """等待门闩结果；返回 OPEN / GAVE_UP / SUPERSEDED。"""
        if gen != self._gen:
            return SUPERSEDED
        await self._event.wait()
        if gen != self._gen:
            return SUPERSEDED
        return self._outcome or GAVE_UP

    def cancel(self) -> None:
        """作废当前布防（模式切换 / 服务停止）：等待者收到 SUPERSEDED。"""
        if self._task is not None:
            self._task.cancel()
            self._task = None
        self._gen += 1
        self._outcome = SUPERSEDED
        self._event.set()

    async def _poll(self, gen: int, date: str) -> None:
        try:
            while gen == self._gen:
                if mdbx_ready(date):
                    self._settle(gen, OPEN)
                    logger.info("mdbx gate: 门闩打开 db=%s", db_dir(date))
                    return
                if datetime.now(_TZ) >= wait_deadline():
                    self._settle(gen, GAVE_UP)
                    logger.error(
                        "mdbx gate: 等待超时（截止 %s）仍无当日行情 db=%s，放弃 live 启动",
                        GATE_WAIT_UNTIL,
                        db_dir(date),
                    )
                    return
                await asyncio.sleep(GATE_POLL_MS / 1000.0)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("mdbx gate: 轮询异常 db=%s", db_dir(date))

    def _settle(self, gen: int, outcome: str) -> None:
        if gen != self._gen:
            return
        self._outcome = outcome
        self._event.set()


# 进程内单例：三条链路共享同一个门闩
mdbx_gate = MdbxDataGate()


class StderrTail:
    """环形缓冲最近 N 行 stderr（Q8）：仍转发日志，同时保留尾部用于退出归因。"""

    def __init__(self, maxlen: int = STDERR_TAIL_LINES) -> None:
        self._lines: deque[str] = deque(maxlen=maxlen)

    def add(self, text: str) -> None:
        self._lines.append(text)

    def clear(self) -> None:
        self._lines.clear()

    def text(self) -> str:
        return "\n".join(self._lines)


def classify_exit(rc: int | None, stderr_text: str) -> str:
    """退出归因（决定 4 / 决定 5 的分类口径）。

    - ``clean``：rc == 0，正常退出（回放读到底 / 收盘收尾）
    - ``waiting``：MDBX 未就绪或环境恢复中 —— 退回门闩等待，不判崩溃
    - ``crashed``：其他非 0 退出 —— 走退避重启预算
    """
    if rc == 0:
        return CLEAN
    low = (stderr_text or "").lower()
    if any(pattern in low for pattern in NOT_READY_PATTERNS):
        return NOT_READY
    return CRASHED


class RetryBudget:
    """退避重启预算：窗口内次数上限 + 快速失败限流。

    与因子宿主 ``_FACTOR_RESTART_*`` 口径一致（决定 4）：退避序列
    10/30/120s，1 小时内最多 5 次；额外限流 60s 内最多 10 次，防止
    「门闩已开但 spawn 立刻失败」造成无界重启。
    """

    def __init__(
        self,
        backoff: tuple[float, ...] = RESTART_BACKOFF,
        window: float = RESTART_WINDOW,
        max_restarts: int = RESTART_MAX,
        fast_window: float = FAST_FAIL_WINDOW,
        fast_max: int = FAST_FAIL_MAX,
    ) -> None:
        self.backoff = tuple(backoff)
        self.window = window
        self.max_restarts = max_restarts
        self.fast_window = fast_window
        self.fast_max = fast_max
        self._hits: list[float] = []
        self.next_retry = 0.0

    def reset(self) -> None:
        self._hits.clear()
        self.next_retry = 0.0

    @property
    def failures(self) -> int:
        """窗口内已登记的失败次数（仅用于日志）。"""
        return len(self._hits)

    def exhausted_reason(self, now: float) -> str | None:
        """超限原因文案；None = 仍允许重试。"""
        self._hits = [t for t in self._hits if now - t < self.window]
        if len(self._hits) >= self.max_restarts:
            return f"重启超限（{self.max_restarts} 次/{int(self.window / 3600)}小时）"
        recent = [t for t in self._hits if now - t < self.fast_window]
        if len(recent) >= self.fast_max:
            return f"快速失败限流（{self.fast_max} 次/{int(self.fast_window)}秒）"
        return None

    def due(self, now: float) -> bool:
        """是否已到下次重试时间。"""
        return now >= self.next_retry

    def record(self, now: float) -> float:
        """登记一次失败，返回本次退避延迟（秒）并更新 ``next_retry``。"""
        self._hits.append(now)
        idx = min(len(self._hits) - 1, len(self.backoff) - 1)
        delay = self.backoff[idx]
        self.next_retry = now + delay
        return delay
