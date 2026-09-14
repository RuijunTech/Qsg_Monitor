"""SignalIngestManager：管理 quote-ingest（Rust）子进程 + 共享内存信号轮询。

整合改造后，Python 侧不再逐条消费 tick，而是：
1. 启动 quote-ingest 子进程（Rust 从 MDBX 读 tick → .so 信号 → 写共享内存）
2. 定期从共享内存读信号（shm_reader），更新 market 快照（signal_update）

支持 live（实时轮询）与 replay（回放后退出）两种模式。
"""

import asyncio
import logging
import os
from datetime import datetime
from zoneinfo import ZoneInfo

from ..market.signal_update import apply_signals
from ..persistence.shm_reader import ShmSignalReader

logger = logging.getLogger(__name__)

# 配置（环境变量覆盖）
QUOTE_INGEST_BIN = os.getenv(
    "QUOTE_INGEST_BIN",
    "/home/huajun/ai_projects/qsg-aggregation/target/release/quote-ingest",
)
QUOTE_INGEST_SIGNALS = os.getenv(
    "QUOTE_INGEST_SIGNALS",
    "/home/huajun/ai_projects/qsg-aggregation/target/release/libkline_signal.so,"
    "/home/huajun/ai_projects/qsg-aggregation/target/release/libseal_signal.so",
)
QUOTE_INGEST_SEGMENT = os.getenv("QUOTE_INGEST_SEGMENT", "/dev/shm/qsg_aggregation")
MDBX_ROOT = os.getenv("QUOTE_MDBX_ROOT", "/srv/quote/data")
# 信号轮询间隔（秒）
POLL_INTERVAL = float(os.getenv("QUOTE_INGEST_POLL", "0.5"))


class SignalIngestManager:
    """管理 quote-ingest 子进程与共享内存信号轮询。"""

    def __init__(self) -> None:
        self._proc: asyncio.subprocess.Process | None = None
        self._poll_task: asyncio.Task | None = None
        self._reader = ShmSignalReader(QUOTE_INGEST_SEGMENT)
        self._signals = [s.strip() for s in QUOTE_INGEST_SIGNALS.split(",") if s.strip()]

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    @staticmethod
    def _today() -> str:
        return datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d")

    def _build_cmd(self, mode: str, date: str) -> list[str]:
        """构建 quote-ingest 启动命令。"""
        db_dir = os.path.join(MDBX_ROOT, date or self._today())
        cmd = [QUOTE_INGEST_BIN, db_dir]
        for so in self._signals:
            cmd += ["--signal", so]
        cmd += ["--segment", QUOTE_INGEST_SEGMENT]
        if mode == "replay":
            cmd += ["--start", "1", "--catchup"]
        return cmd

    async def start(self, mode: str, date: str = "") -> None:
        """启动 quote-ingest 子进程 + 信号轮询。"""
        await self.stop()
        cmd = self._build_cmd(mode, date)
        logger.info("signal ingest: 启动 quote-ingest mode=%s date=%s cmd=%s", mode, date, cmd)
        self._proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        # 异步排空 stderr（避免 pipe 满阻塞），转发到日志
        asyncio.create_task(self._drain_stderr())
        # 启动信号轮询
        self._poll_task = asyncio.create_task(self._poll_loop())

    async def _drain_stderr(self) -> None:
        if self._proc is None:
            return
        try:
            while True:
                line = await self._proc.stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", "replace").strip()
                if text:
                    logger.info("[quote-ingest] %s", text)
        except Exception:  # noqa: BLE001
            pass

    async def _poll_loop(self) -> None:
        """定期读共享内存信号，更新快照。"""
        # 等子进程创建共享内存段
        for _ in range(20):
            if self._reader.open():
                break
            await asyncio.sleep(0.1)
        else:
            logger.warning("signal ingest: 共享内存段未就绪")
            return

        while self.running:
            try:
                signals = await asyncio.to_thread(self._reader.read_signals)
                if signals:
                    stats = apply_signals(signals)
                    logger.info("signal ingest: 消费 %d 条信号 %s", len(signals), stats)
            except Exception as exc:  # noqa: BLE001
                logger.warning("signal ingest: 读信号失败 %s", exc)
            await asyncio.sleep(POLL_INTERVAL)

        # 子进程退出后，最后读一次剩余信号
        try:
            signals = await asyncio.to_thread(self._reader.read_signals)
            if signals:
                apply_signals(signals)
        except Exception:  # noqa: BLE001
            pass
        self._reader.close()

    async def stop(self) -> None:
        """停止信号轮询 + 终止子进程。"""
        if self._poll_task is not None:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._poll_task = None
        if self._proc is not None and self._proc.returncode is None:
            self._proc.terminate()
            try:
                await self._proc.wait()
            except Exception:  # noqa: BLE001
                pass
        self._proc = None
