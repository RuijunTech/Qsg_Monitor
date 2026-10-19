"""MDBX 实时行情源：启动 Rust quote_live 子进程，从其 stdout 消费 tick。

替代 socket(51567) JSON 流——socket 缺 bid/ask 字段，而 MDBX 落地的 tick
记录含完整 10 档买卖盘。quote_live 从 MDBX 增量读 tick，输出 JSON Lines
(字段名与 CSV 回放一致)，本模块解析为 QuoteTick，并持久化消费游标(RecvIdx)，
支持服务重启后断点续读 / 当日快速回放。

架构:
  quote_server(写) -> /srv/quote/data/<YYYYMMDD>/mdbx.dat
    -> [Rust quote_live 子进程] --stdout JSON Lines-->
    -> MdbxQuoteSource.stream() --QuoteTick--> QuoteControl._consume
"""

import asyncio
import logging
import os
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import AsyncIterator, Optional
from zoneinfo import ZoneInfo

from . import trade_calendar
from .csv_replay import MAX_GAP_SECONDS, ReplayControl, parse_tick_time_ms
from .gate import (
    CLEAN,
    GATE_RETRY_INTERVAL,
    GAVE_UP,
    MDBX_ROOT,
    NOT_READY,
    OPEN,
    RetryBudget,
    StderrTail,
    classify_exit,
    gate_status,
    mdbx_gate,
    mdbx_ready,
)
from .models import QuoteTick
from .source import QuoteSource, parse_mdbx_line

logger = logging.getLogger(__name__)

# Rust reader 二进制路径（可用环境变量覆盖）
QUOTE_LIVE_BIN = os.getenv(
    "QUOTE_LIVE_BIN",
    "/home/huajun/ai_projects/Qsg_Monitor/service/bin/quote_live",
)
# MDBX 数据根目录由 gate 模块统一持有，这里 re-export（既有引用/测试依赖此名字）

# 游标持久化文件（SQLite，独立于 quote_state，避免语义混淆）
CURSOR_DB = os.getenv(
    "QUOTE_CURSOR_DB",
    "/nas/qsg_monitor/state/mdbx_cursor.db",
)

# 每消费多少条持久化一次游标（避免每条都写 SQLite）
PERSIST_EVERY = 1000


async def _drain_stderr(proc: asyncio.subprocess.Process, tail: StderrTail) -> None:
    """持续读取 Rust 子进程 stderr：转发日志 + 留尾部若干行用于退出归因（Q8）。"""
    try:
        while True:
            line = await proc.stderr.readline()
            if not line:
                break
            text = line.decode("utf-8", "replace").strip()
            if text:
                tail.add(text)
                logger.info("[quote_live] %s", text)
    except Exception:  # noqa: BLE001
        pass


class MdbxCursorStore:
    """MDBX 消费游标持久化（按交易日记录 next_recv_idx）。"""

    def __init__(self, db_path: str = CURSOR_DB) -> None:
        self.db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30)
        return conn

    def _init_db(self) -> None:
        with self._conn() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS mdbx_cursor (
                    date TEXT PRIMARY KEY,
                    next_recv_idx INTEGER NOT NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            conn.commit()

    def load(self, date: str) -> int:
        """读取某交易日的游标；无记录返回 1（从头开始）。"""
        try:
            with self._conn() as conn:
                row = conn.execute(
                    "SELECT next_recv_idx FROM mdbx_cursor WHERE date = ?", (date,)
                ).fetchone()
            if row:
                return int(row[0])
            return 1
        except Exception as exc:  # noqa: BLE001
            logger.warning("mdbx cursor: 读取游标失败(%s)，默认从 1 开始", exc)
            return 1

    def save(self, date: str, next_recv_idx: int) -> None:
        """保存某交易日的游标。"""
        try:
            with self._conn() as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO mdbx_cursor (date, next_recv_idx, updated_at)
                    VALUES (?, ?, ?)
                    """,
                    (date, next_recv_idx, datetime.now(ZoneInfo("Asia/Shanghai")).isoformat()),
                )
                conn.commit()
        except Exception as exc:  # noqa: BLE001
            logger.warning("mdbx cursor: 保存游标失败(%s)", exc)


class MdbxQuoteSource(QuoteSource):
    """从 MDBX 增量消费 tick 的实时行情源。

    启动 Rust quote_live 子进程，读其 stdout JSON Lines，解析为 QuoteTick。
    消费游标(RecvIdx)持久化到 SQLite，重启后断点续读。
    """

    def __init__(
        self,
        date: str,
        poll_ms: int = 200,
        cursor_store: Optional[MdbxCursorStore] = None,
    ) -> None:
        self._date = date
        self._db_dir = os.path.join(MDBX_ROOT, date)
        self._poll_ms = poll_ms
        self._cursor_store = cursor_store or MdbxCursorStore()

    @property
    def db_dir(self) -> str:
        return self._db_dir

    async def stream(self) -> AsyncIterator[QuoteTick]:  # type: ignore[override]
        """等当日 MDBX 门闩，然后增量消费 tick。

        决定 2/3：09:00 启动不硬闯，先等 ``mdbx.dat``（09:15 由 quote_server 创建）。
        决定 5：进程异常退出时按退出归因决定「退回等待」还是「退避重启」。
        """
        date = self._date
        if trade_calendar.cached_verdict(date) is False:
            logger.info("mdbx source: %s 非交易日，live 不启动", date)
            return

        start = self._cursor_store.load(date)
        gen = mdbx_gate.arm(date)
        outcome = await mdbx_gate.wait(gen)
        if outcome != OPEN:
            logger.warning(
                "mdbx source: 门闩未打开（%s），live 不启动 db=%s", outcome, self._db_dir
            )
            return
        if not os.path.isdir(self._db_dir):
            # 门闩只认 mdbx.dat；目录凭空消失属异常状态，留给下次模式切换重试。
            logger.error("mdbx source: 门闩已开但当日数据目录不存在 %s", self._db_dir)
            return

        logger.info(
            "mdbx source: 启动 reader db=%s start_recv_idx=%d poll_ms=%d",
            self._db_dir, start, self._poll_ms,
        )
        budget = RetryBudget()
        while True:
            tail = StderrTail()
            proc = await asyncio.create_subprocess_exec(
                QUOTE_LIVE_BIN,
                self._db_dir,
                "--start", str(start),
                "--poll-ms", str(self._poll_ms),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )

            # 异步读 stderr，避免 pipe 满阻塞 Rust 进程，同时保留诊断日志
            stderr_task = asyncio.create_task(_drain_stderr(proc, tail))

            cursor = start
            emitted = 0
            try:
                while True:
                    raw = await proc.stdout.readline()
                    if not raw:
                        break
                    tick = parse_mdbx_line(raw)  # bytes 直传：jiter 免一次 decode
                    if tick is None:
                        continue
                    cursor = tick.recv_idx + 1
                    emitted += 1
                    # 节流持久化游标
                    if emitted % PERSIST_EVERY == 0:
                        self._cursor_store.save(self._date, cursor)
                    yield tick
            finally:
                # 结束前保存最终游标（正常退出/取消时都尽力落盘）
                if cursor > start:
                    self._cursor_store.save(self._date, cursor)
                stderr_task.cancel()
                try:
                    await stderr_task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
                if proc.returncode is None:
                    proc.terminate()
                    try:
                        await proc.wait()
                    except Exception:  # noqa: BLE001
                        pass
                logger.info("mdbx source: reader 退出，累计消费 %d 条，游标=%d", emitted, cursor)

            rc = proc.returncode
            kind = classify_exit(rc, tail.text())
            if kind == CLEAN:
                return

            now = time.monotonic()
            if kind == NOT_READY and not mdbx_ready(date):
                # 等数据：1s 一轮，不消耗崩溃预算（决定 5 / Q7）
                if gate_status(date) == GAVE_UP:
                    logger.error(
                        "mdbx source: 当日行情迟迟未就绪且已过等待截止，放弃 live db=%s",
                        self._db_dir,
                    )
                    return
                logger.warning("mdbx source: 当日行情未就绪（rc=%s），%.0fs 后重试", rc, GATE_RETRY_INTERVAL)
                await asyncio.sleep(GATE_RETRY_INTERVAL)
                start = cursor
                continue

            delay = budget.record(now)
            reason = budget.exhausted_reason(now)
            if reason:
                logger.error(
                    "mdbx source: live 读取 %s，放弃自动重启 db=%s（等待人工处置）",
                    reason, self._db_dir,
                )
                return
            logger.warning(
                "mdbx source: reader 异常退出（rc=%s rc_kind=%s），%.0fs 后重启", rc, kind, delay
            )
            await asyncio.sleep(delay)
            start = cursor


class MdbxReplaySource(QuoteSource):
    """从 MDBX 回放某交易日 tick（替代 CSV 回放，与 live 同源）。

    启动 Rust quote_live --catchup（从 RecvIdx=1 全速读到底，靠 stdout pipe 背压），
    Python 侧按 tick 时间差/speed 控制节奏，复用 ReplayControl 的暂停/快进。
    与 CsvReplayQuoteSource 的节奏控制逻辑完全一致，仅数据来源从 CSV 换成 MDBX。
    """

    def __init__(
        self,
        date: str,
        delay: float = 0.0,
        speed: float = 0.0,
        control: "ReplayControl | None" = None,
    ) -> None:
        self._date = date
        self._db_dir = os.path.join(MDBX_ROOT, date)
        self._delay = delay
        self._speed = speed
        self._control = control

    @property
    def db_dir(self) -> str:
        return self._db_dir

    async def stream(self) -> AsyncIterator[QuoteTick]:  # type: ignore[override]
        if not os.path.isdir(self._db_dir):
            logger.error("mdbx replay: 回放数据目录不存在 %s", self._db_dir)
            return
        logger.info(
            "mdbx replay: 启动回放 db=%s speed=%s delay=%s",
            self._db_dir, self._speed, self._delay,
        )

        proc = await asyncio.create_subprocess_exec(
            QUOTE_LIVE_BIN,
            self._db_dir,
            "--catchup",  # 从 RecvIdx=1 全速读到底，靠 stdout pipe 背压
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stderr_task = asyncio.create_task(_drain_stderr(proc, StderrTail()))

        prev_ms: int | None = None
        emitted = 0
        try:
            while True:
                raw = await proc.stdout.readline()
                if not raw:
                    break
                tick = parse_mdbx_line(raw)  # bytes 直传：jiter 免一次 decode
                if tick is None:
                    continue
                cur_ms = parse_tick_time_ms(tick.time)
                if self._control is not None:
                    await self._control.wait_if_paused()
                await self._pace(prev_ms, cur_ms)
                if cur_ms is not None:
                    prev_ms = cur_ms
                emitted += 1
                yield tick
                if self._control is not None:
                    self._control.reached_seek(cur_ms)
        finally:
            stderr_task.cancel()
            try:
                await stderr_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            if proc.returncode is None:
                proc.terminate()
                try:
                    await proc.wait()
                except Exception:  # noqa: BLE001
                    pass
            logger.info("mdbx replay: 回放结束，累计 %d 条", emitted)

    async def _pace(self, prev_ms: int | None, cur_ms: int | None) -> None:
        """按配置节奏 sleep；快进（seeking）时不 sleep（极速）。与 CSV 回放一致。"""
        if self._control is not None and self._control.is_seeking():
            return
        if self._speed > 0:
            if prev_ms is not None and cur_ms is not None and cur_ms > prev_ms:
                gap = (cur_ms - prev_ms) / 1000.0 / self._speed
                await asyncio.sleep(min(gap, MAX_GAP_SECONDS))
        elif self._delay > 0:
            await asyncio.sleep(self._delay)
