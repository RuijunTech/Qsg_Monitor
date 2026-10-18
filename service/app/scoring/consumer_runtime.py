"""正式分数消费循环（P4-02 接入常驻进程）。

把 `ScoreSegmentReader + ScoreConsumer` 包成可启动/停止的后台循环：

- 启动时从 `runtime_state` 取当前正式 release/段名；
- 激活事务提交后由命令层/步骤 handler 调 `switch()` 立即换段（D5，内存切换）；
- 兜底每 `sync_interval` 秒对齐一次控制库（例如进程重启或漏调 `switch`）；
- 读段/写库异常只记录，不退出循环。

消费者只按帧内 `release_id` 过滤业务帧；控制库同步仅用于定位段文件。
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from ..supervisor import segment_manager
from . import control_db, runtime_state
from .score_consumer import ScoreConsumer, open_consumer
from .score_reader import ScoreReaderError

logger = logging.getLogger(__name__)


@dataclass
class ConsumerStatus:
    running: bool
    release_id: Optional[str]
    segment: Optional[str]
    written: int = 0
    read: int = 0
    overrun: bool = False
    last_error: Optional[str] = None

    def as_dict(self) -> dict:
        return {
            "running": self.running,
            "release_id": self.release_id,
            "segment": self.segment,
            "written": self.written,
            "read": self.read,
            "overrun": self.overrun,
            "last_error": self.last_error,
        }


class ConsumerRuntime:
    def __init__(
        self,
        control_conn: sqlite3.Connection,
        state_db_path: str | Path,
        *,
        strategy_id: str = "limit_up_runner",
        poll_interval: float = 1.0,
        sync_interval: float = 5.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.conn = control_conn
        self.state_db_path = Path(state_db_path)
        self.strategy_id = strategy_id
        self.poll_interval = poll_interval
        self.sync_interval = sync_interval
        self._sleep = sleep
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._consumer: Optional[ScoreConsumer] = None
        self._segment: Optional[str] = None
        self._release_id: Optional[str] = None
        self._task_id: Optional[str] = None
        self._activation_seq = 0
        self._last_sync = 0.0
        self._status = ConsumerStatus(running=False, release_id=None, segment=None)

    # ── 消费位点 ─────────────────────────────────────────────────────────
    def _read_resume_seq(self, segment: str) -> int:
        try:
            row = self.conn.execute(
                "SELECT last_seq FROM score_consumer_state "
                "WHERE consumer_name = ? AND segment_id = ?",
                ("main", segment),
            ).fetchone()
        except sqlite3.Error as exc:
            logger.warning("scoring: 读取消费位点失败：%s", exc)
            return 0
        return int(row[0]) if row is not None else 0

    def _save_progress(self, consumer: ScoreConsumer, segment: str) -> None:
        try:
            with self.conn:
                self.conn.execute(
                    "INSERT INTO score_consumer_state "
                    "(consumer_name, segment_id, last_seq, last_activation_seq) "
                    "VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(consumer_name, segment_id) DO UPDATE SET "
                    "last_seq=excluded.last_seq, "
                    "last_activation_seq=excluded.last_activation_seq, "
                    "updated_at=strftime('%Y-%m-%dT%H:%M:%fZ', 'now')",
                    (
                        "main",
                        segment,
                        int(consumer.reader.last_seq),
                        int(self._activation_seq),
                    ),
                )
        except sqlite3.Error as exc:
            logger.warning("scoring: 保存消费位点失败：%s", exc)

    def _restore_position(self, consumer: ScoreConsumer, segment: str) -> None:
        """段重启（seq 归零）时忽略过期位点，否则从上次 seq 之后继续。"""
        reader = consumer.reader
        resume = self._read_resume_seq(segment)
        if resume <= 0:
            return
        frames = reader.all_frames()
        latest = frames[-1].seq if frames else 0
        if resume < reader.header.base_seq - 1 or resume > latest:
            logger.info(
                "scoring: 段 %s 位点 %s 与当前范围 [%s, %s] 不符，从头读取",
                segment,
                resume,
                reader.header.base_seq,
                latest,
            )
            return
        reader.last_seq = resume
        reader.mark_seen_through(resume)

    # ── 段/激活切换 ───────────────────────────────────────────────────────
    def _open(
        self,
        segment: str,
        release_id: str,
        *,
        task_id: Optional[str],
        activation_seq: int,
    ) -> bool:
        path = segment_manager.shm_dir() / segment
        if not path.exists():
            return False
        try:
            consumer = open_consumer(
                path,
                self.state_db_path,
                actual_release_id=release_id,
                task_id=task_id,
                activation_seq=activation_seq,
                strategy_id=self.strategy_id,
            )
        except (ScoreReaderError, OSError, FileNotFoundError) as exc:
            logger.warning("scoring: 打开分数段失败 %s：%s", path, exc)
            return False
        self._restore_position(consumer, segment)
        if self._consumer is not None:
            self._consumer.close()
        self._consumer = consumer
        self._segment = segment
        self._release_id = release_id
        self._task_id = task_id
        self._activation_seq = activation_seq
        return True

    def switch(
        self,
        *,
        segment: str,
        release_id: str,
        task_id: Optional[str],
        activation_seq: int,
    ) -> bool:
        """激活提交后立即换段；段文件还没出现时由后续 sync 重试。"""
        opened = self._open(
            segment, release_id, task_id=task_id, activation_seq=activation_seq
        )
        if not opened:
            logger.warning("scoring: 新正式段 %s 暂不可用，等待同步重试", segment)
        return opened

    def _sync(self) -> None:
        state = runtime_state.get_runtime_state(self.conn)
        if not state.actual_release_id or not state.active_score_segment:
            return
        if (
            self._consumer is not None
            and self._segment == state.active_score_segment
            and self._release_id == state.actual_release_id
        ):
            return
        self._open(
            state.active_score_segment,
            state.actual_release_id,
            task_id=state.active_task_id,
            activation_seq=state.activation_seq,
        )

    # ── 循环 ─────────────────────────────────────────────────────────────
    def poll_once(self) -> None:
        now = time.monotonic()
        if now - self._last_sync >= self.sync_interval:
            self._last_sync = now
            try:
                self._sync()
            except Exception as exc:  # noqa: BLE001
                logger.warning("scoring: 消费者同步控制库失败：%s", exc)
        consumer = self._consumer
        if consumer is None:
            return
        try:
            report = consumer.consume()
        except (ScoreReaderError, OSError, sqlite3.Error, FileNotFoundError) as exc:
            self._status.last_error = f"{type(exc).__name__}: {exc}"
            logger.warning("scoring: 消费分数失败：%s", exc)
            consumer.close()
            self._consumer = None
            return
        self._status.read += report.read
        self._status.written += report.written
        self._status.overrun = report.overrun or self._status.overrun
        self._status.last_error = None
        if self._segment:
            self._save_progress(consumer, self._segment)

    def start(self) -> threading.Thread:
        if self._thread is not None and self._thread.is_alive():
            return self._thread
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="scoring-score-consumer", daemon=True
        )
        self._thread.start()
        return self._thread

    def _loop(self) -> None:
        self._status.running = True
        logger.info("scoring: 分数消费者已启动（strategy=%s）", self.strategy_id)
        while not self._stop.is_set():
            try:
                self.poll_once()
            except Exception:  # pragma: no cover - 循环兜底
                logger.exception("scoring: 消费者循环异常")
            self._stop.wait(self.poll_interval)
        self._status.running = False
        logger.info("scoring: 分数消费者已停止")

    def stop(self, *, timeout: float = 5.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        self._thread = None
        if self._consumer is not None:
            self._consumer.close()
            self._consumer = None

    def status(self) -> dict:
        self._status.release_id = self._release_id
        self._status.segment = self._segment
        return self._status.as_dict()


#: 进程内单例，供命令层/激活 handler 调用 `switch()`。
_runtime: Optional[ConsumerRuntime] = None


def set_runtime(runtime: Optional[ConsumerRuntime]) -> None:
    global _runtime
    _runtime = runtime


def get_runtime() -> Optional[ConsumerRuntime]:
    return _runtime


def notify_activation(
    *,
    score_segment: str,
    release_id: str,
    task_id: Optional[str],
    activation_seq: int,
) -> bool:
    runtime = get_runtime()
    if runtime is None:
        return False
    return runtime.switch(
        segment=score_segment,
        release_id=release_id,
        task_id=task_id,
        activation_seq=activation_seq,
    )


def start_from_env() -> Optional[ConsumerRuntime]:
    """生命周期用：按环境变量建消费者并启动；失败返回 None。"""
    if os.getenv("QSG_SCORING_CONSUMER", "1") in {"0", "false", "False", ""}:
        return None
    try:
        conn = control_db.connect()
    except Exception as exc:  # noqa: BLE001
        logger.error("scoring: 消费者无法连接控制库：%s", exc)
        return None
    state_db = os.getenv("IMMUTABLE_DB", "/nas/qsg_monitor/state/immutable.db")
    runtime = ConsumerRuntime(
        conn,
        state_db,
        strategy_id=os.getenv("QSG_SCORING_STRATEGY_ID", "limit_up_runner"),
        poll_interval=float(os.getenv("QSG_SCORING_CONSUMER_POLL", "1.0")),
    )
    runtime.start()
    set_runtime(runtime)
    return runtime
