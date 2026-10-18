"""`python -m app.runner --config <runner-config.json>`。

阶段三骨架行为：

1. 加载并校验不可变配置；
2. 启动时向 supervisor 登记（`POST /start`）并周期性心跳（`POST /heartbeat`）；
3. 主循环心跳 + 因子快照推理（`--no-inference` 时只心跳）；
4. `SIGTERM`/`SIGINT` 优雅退出，退出前向 supervisor 报 `STOPPED`。

supervisor 地址/令牌由启动命令传入（环境变量 `QSG_SUPERVISOR_URL` /
`QSG_SUPERVISOR_TOKEN`），Runner 不读 SQLite。
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Callable, Optional

from .config import ConfigError, RunnerConfig, load_config
from .model_runtime import ModelRuntimeError
from .pipeline import InferencePipeline, PipelineError

logger = logging.getLogger("qsg.runner")

ENV_SUPERVISOR_URL = "QSG_SUPERVISOR_URL"
ENV_SUPERVISOR_TOKEN = "QSG_SUPERVISOR_TOKEN"


class HeartbeatError(RuntimeError):
    """心跳通道暂时不可用（网络/5xx）；调用方只记录，不退出。"""


@dataclass
class RunnerStats:
    iterations: int = 0
    heartbeats: int = 0
    heartbeat_failures: int = 0


def supervisor_process_name(config: RunnerConfig) -> str:
    return f"runner_{config.role}_{config.task_id}"


class HttpControlClient:
    """supervisor 控制面最小客户端（register/heartbeat/stop）。"""

    def __init__(self, base_url: str, token: str, *, timeout: float = 3.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def _post(self, path: str, payload: dict) -> dict:
        request = urllib.request.Request(
            f"{self.base_url}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.token}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as resp:
                body = resp.read().decode("utf-8")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise HeartbeatError(f"{path} 失败：{exc}") from exc
        try:
            return json.loads(body) if body else {}
        except json.JSONDecodeError:
            return {}

    def start(self, *, name: str, pid: int, role: str, release_id: str, task_id: str) -> dict:
        return self._post(
            "/start",
            {
                "name": name,
                "pid": pid,
                "role": role,
                "release_id": release_id,
                "task_id": task_id,
            },
        )

    def heartbeat(self, *, name: str) -> dict:
        return self._post("/heartbeat", {"name": name})

    def stop(self, *, name: str, reason: str) -> dict:
        return self._post("/stop", {"name": name, "reason": reason})

    def rotate_score(self, *, task_id: str, role: str) -> dict:
        return self._post(
            "/chains/rotate-score", {"task_id": task_id, "role": role}
        )


class Runner:
    """主循环骨架：可注入心跳发送器与 sleep，便于单测。"""

    def __init__(
        self,
        config: RunnerConfig,
        *,
        send_heartbeat: Callable[[], None],
        stop_event: Optional[threading.Event] = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        pipeline: Optional[InferencePipeline] = None,
        rotate_score: Optional[Callable[[], Optional[str]]] = None,
    ) -> None:
        self.config = config
        self._send_heartbeat = send_heartbeat
        self.pipeline = pipeline
        self._rotate_score = rotate_score
        self.stop_event = stop_event or threading.Event()
        self._sleep = sleep
        self._clock = clock
        self.stats = RunnerStats()
        self.exit_reason: Optional[str] = None

    def request_stop(self, reason: str = "signal") -> None:
        self.exit_reason = reason
        self.stop_event.set()

    def _log_pipeline_stats(self) -> None:
        stats = getattr(self.pipeline, "stats", None)
        if stats is None:
            return
        logger.info(
            "推理统计 计算轮=%s 跳过(输入未变)=%s 跳过(段不稳定)=%s 全量重建=%s "
            "输入行=%s 输出行=%s 缺失率=%.4f 错误=%s",
            stats.rounds,
            stats.skipped_unchanged,
            stats.skipped_unstable,
            stats.rebuilds,
            stats.input_rows,
            stats.output_rows,
            stats.last_missing_ratio,
            stats.errors,
        )

    def run(
        self,
        *,
        max_iterations: Optional[int] = None,
        iterations_log: int = 0,
    ) -> RunnerStats:
        logger.info(
            "runner 启动 task=%s release=%s role=%s strategy=%s",
            self.config.task_id,
            self.config.release_id,
            self.config.role,
            self.config.strategy_id,
        )
        last_heartbeat = 0.0
        interval = self.config.heartbeat_interval_seconds
        while not self.stop_event.is_set():
            now = self._clock()
            if now - last_heartbeat >= interval:
                try:
                    self._send_heartbeat()
                    self.stats.heartbeats += 1
                except HeartbeatError as exc:
                    self.stats.heartbeat_failures += 1
                    logger.warning("心跳失败：%s", exc)
                last_heartbeat = now

            if self.pipeline is not None:
                try:
                    self.pipeline.step()
                    if self.pipeline.should_rotate() and self._rotate_score is not None:
                        segment = self._rotate_score()
                        if segment:
                            self.pipeline.rotate(segment)
                except (PipelineError, ModelRuntimeError):
                    raise
                except Exception as exc:  # noqa: BLE001
                    logger.warning("推理轮次失败：%s", exc, exc_info=True)
            self.stats.iterations += 1
            if iterations_log and self.stats.iterations % iterations_log == 0:
                self._log_pipeline_stats()
            if max_iterations is not None and self.stats.iterations >= max_iterations:
                self.exit_reason = self.exit_reason or "max_iterations"
                break
            self._sleep(interval)

        logger.info(
            "runner 退出 reason=%s iterations=%s heartbeats=%s failures=%s",
            self.exit_reason,
            self.stats.iterations,
            self.stats.heartbeats,
            self.stats.heartbeat_failures,
        )
        return self.stats


def _configure_logging(config: RunnerConfig, *, level: str = "INFO") -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    try:
        config.log_path.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(config.log_path, encoding="utf-8"))
    except OSError:
        pass
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=handlers,
        force=True,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.runner")
    parser.add_argument("--config", required=True, help="runner-config.json 路径")
    parser.add_argument("--supervisor-url", default=os.getenv(ENV_SUPERVISOR_URL, "http://127.0.0.1:8765"))
    parser.add_argument("--supervisor-token", default=os.getenv(ENV_SUPERVISOR_TOKEN, ""))
    parser.add_argument("--dry-run", action="store_true", help="不向 supervisor 登记/心跳")
    parser.add_argument(
        "--no-inference", action="store_true", help="只维持心跳，不读因子/推理/写分数"
    )
    parser.add_argument("--max-iterations", type=int, default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        return 2

    _configure_logging(config)
    name = supervisor_process_name(config)
    client: Optional[HttpControlClient] = None
    if not args.dry_run:
        if not args.supervisor_token:
            print(f"缺少 supervisor 令牌（--supervisor-token / {ENV_SUPERVISOR_TOKEN}）", file=sys.stderr)
            return 2
        client = HttpControlClient(args.supervisor_url, args.supervisor_token)
        try:
            client.start(
                name=name,
                pid=os.getpid(),
                role=config.role,
                release_id=config.release_id,
                task_id=config.task_id,
            )
        except HeartbeatError as exc:
            logger.error("向 supervisor 登记失败：%s", exc)
            return 3

    def _send() -> None:
        assert client is not None
        client.heartbeat(name=name)

    pipeline = None
    if not args.no_inference:
        try:
            pipeline = InferencePipeline(config)
        except (PipelineError, OSError, Exception) as exc:  # noqa: BLE001
            logger.error("推理管线初始化失败：%s", exc)
            return 4
    def _rotate() -> Optional[str]:
        assert client is not None
        try:
            return client.rotate_score(
                task_id=config.task_id, role=config.role
            ).get("score_segment")
        except HeartbeatError as exc:
            logger.warning("申请分数切段失败：%s", exc)
            return None

    runner = Runner(
        config,
        send_heartbeat=_send,
        pipeline=pipeline,
        rotate_score=_rotate if pipeline is not None and client is not None else None,
    )

    def _handle_signal(signum: int, _frame: object) -> None:
        logger.info("收到信号 %s，准备退出", signum)
        runner.request_stop(f"signal:{signum}")

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    code = 0
    try:
        runner.run(
            max_iterations=args.max_iterations,
            # 每 5 分钟（2s 一轮 → 150 轮）打一次统计，便于线上确认增量/跳过是否生效
            iterations_log=150,
        )
    except (PipelineError, ModelRuntimeError) as exc:
        logger.error("推理不可恢复，退出：%s", exc)
        code = 4
    finally:
        if client is not None:
            try:
                client.stop(name=name, reason=runner.exit_reason or "exit")
            except HeartbeatError:
                logger.warning("退出时未能向 supervisor 报备", exc_info=True)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
