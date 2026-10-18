"""后台任务执行循环（P0 编排接入）。

FastAPI 进程只负责控制面，但 12 步的推进需要一个常驻 driver：

- 单活跃任务（`workflow.active_task`），按顺序跑剩余步骤；
- 步骤 handler 自己负责等待（候选验证、确认），driver 只处理异常与取消；
- 任务失败/取消后回到空闲，等下一个任务；
- 进程退出时通过 `stop()` 结束循环（正在 sleep 的 handler 最迟一个轮询周期退出）。

driver 不直接起进程：`start_candidate_*` handler 通过 supervisor HTTP 完成（D6）。
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from dataclasses import dataclass
from typing import Callable, Mapping, Optional

from . import handlers as default_handlers_module
from . import workflow
from .executor import StepCancelled, StepHandler, TaskRunResult, run_task

logger = logging.getLogger(__name__)


@dataclass
class RunnerStatus:
    running: bool
    task_id: Optional[str]
    last_error: Optional[str] = None

    def as_dict(self) -> dict:
        return {
            "running": self.running,
            "task_id": self.task_id,
            "last_error": self.last_error,
        }


class TaskRunner:
    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        handlers: Optional[Mapping[str, StepHandler]] = None,
        options: Optional[dict] = None,
        poll_interval: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.conn = conn
        self.handlers = dict(
            handlers if handlers is not None else default_handlers_module.default_handlers()
        )
        self.options = dict(options or {})
        self.poll_interval = poll_interval
        self._sleep = sleep
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._status = RunnerStatus(running=False, task_id=None)

    # ── 单次推进 ──────────────────────────────────────────────────────────
    def run_once(self) -> Optional[TaskRunResult]:
        task = workflow.active_task(self.conn)
        if task is None:
            return None
        task_id = task["task_id"]
        self._status = RunnerStatus(running=True, task_id=task_id)
        try:
            result = run_task(
                self.conn,
                task_id,
                self.handlers,
                ctx_options=self.options,
                sleep=self._sleep,
            )
            self._status.last_error = None
            return result
        except StepCancelled:
            logger.info("scoring: 任务 %s 已取消/中断，停止推进", task_id)
            self._status.last_error = None
            return None
        except Exception as exc:  # noqa: BLE001 - driver 不能因单任务异常退出
            logger.exception("scoring: 任务 %s 执行异常", task_id)
            self._status.last_error = f"{type(exc).__name__}: {exc}"
            return None
        finally:
            self._status.running = False
            self._status.task_id = None

    # ── 循环/线程 ─────────────────────────────────────────────────────────
    def start(self) -> threading.Thread:
        if self._thread is not None and self._thread.is_alive():
            return self._thread
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="scoring-task-runner", daemon=True
        )
        self._thread.start()
        return self._thread

    def _loop(self) -> None:
        logger.info("scoring: 任务执行器已启动")
        while not self._stop.is_set():
            try:
                result = self.run_once()
            except Exception:  # pragma: no cover - run_once 已兜底
                logger.exception("scoring: 任务执行器异常")
                result = None
            self._stop.wait(self.poll_interval)
        logger.info("scoring: 任务执行器已停止")

    def stop(self, *, timeout: float = 5.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        self._thread = None

    def status(self) -> dict:
        return self._status.as_dict()
