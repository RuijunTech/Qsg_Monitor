"""SignalIngestManager：管理 quote-ingest（Rust）子进程 + 共享内存信号轮询。

整合改造后，Python 侧不再逐条消费 tick，而是：
1. 启动 quote-ingest 子进程（Rust 从 MDBX 读 tick → .so 信号 → 写共享内存）
2. 定期从共享内存读信号（shm_reader），更新 market 快照（signal_update）

支持 live（实时轮询）与 replay（回放后退出）两种模式。
"""

import asyncio
import logging
import os
import signal
from datetime import datetime
from zoneinfo import ZoneInfo

from ..market.signal_update import apply_signals
from ..persistence.persist_signals import persist_signals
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
# quote-ingest 的 MDBX 消费游标目录（对应 Rust quote-ingest 的 CURSOR_DIR）
QUOTE_INGEST_CURSOR_DIR = os.getenv(
    "QUOTE_INGEST_CURSOR_DIR", "/nas/qsg_monitor/state/quote_ingest_cursor"
)
# 信号轮询间隔（秒）
POLL_INTERVAL = float(os.getenv("QUOTE_INGEST_POLL", "0.5"))


class SignalIngestManager:
    """管理 quote-ingest 子进程与共享内存信号轮询。"""

    def __init__(self) -> None:
        self._proc: asyncio.subprocess.Process | None = None
        self._poll_task: asyncio.Task | None = None
        self._reader = ShmSignalReader(QUOTE_INGEST_SEGMENT)
        self._signals = [s.strip() for s in QUOTE_INGEST_SIGNALS.split(",") if s.strip()]
        self._mode = "live"  # 当前模式（供前端查询）
        self._date = ""      # 当前交易日（落 SQLite 用）
        self._speed = 0.0    # 回放倍速（0=极速）
        self._paused = False  # 暂停状态（SIGSTOP/SIGCONT）
        self._degraded = ""   # 非空 = 信号链路降级原因（如二进制缺失）

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def date(self) -> str:
        return self._date

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def speed(self) -> float:
        return self._speed

    @property
    def degraded(self) -> str:
        """信号链路降级原因；空串表示未降级。"""
        return self._degraded

    @staticmethod
    def _binary_ready() -> bool:
        """quote-ingest 二进制是否可用（本机可能没有 Rust 工具链）。"""
        return os.path.isfile(QUOTE_INGEST_BIN) and os.access(QUOTE_INGEST_BIN, os.X_OK)

    @staticmethod
    def _today() -> str:
        return datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d")

    def _build_cmd(self, mode: str, date: str, speed: float = 0.0) -> list[str]:
        """构建 quote-ingest 启动命令。"""
        db_dir = os.path.join(MDBX_ROOT, date or self._today())
        cmd = [QUOTE_INGEST_BIN, db_dir]
        for so in self._signals:
            cmd += ["--signal", so]
        cmd += ["--segment", QUOTE_INGEST_SEGMENT]
        if mode == "replay":
            cmd += ["--start", "1", "--catchup"]
            if speed > 0:
                cmd += ["--speed", str(speed)]
        return cmd

    def _resolve_start(self, mode: str, date: str) -> int:
        """解析 quote-ingest 实际使用的起始 RecvIdx。

        - replay 模式：总是 1（从头重放）
        - live 模式：读 quote-ingest 游标文件（无则 1）

        用于判断是否「从头重放」——若是，需重置 shm_reader 游标，
        否则 send_seq 重新从 1 开始，而 shm_reader 游标残留会读不到新信号。
        """
        if mode == "replay":
            return 1
        cursor_file = os.path.join(QUOTE_INGEST_CURSOR_DIR, f"{date or self._today()}.txt")
        try:
            with open(cursor_file) as f:
                return int(f.read().strip())
        except (FileNotFoundError, ValueError):
            return 1

    def _reset_segment(self) -> None:
        """删除旧共享内存段（flink + shmem），让 quote-ingest 重新创建空段。

        避免模式切换时信号累积爆满：replay 从头重放会向旧段追加，
        多次切换后超过段容量（payload too large）。
        """
        try:
            with open(QUOTE_INGEST_SEGMENT, "r") as f:
                unique_id = f.read().strip()
            shmem_path = "/dev/shm/" + unique_id.lstrip("/")
            if os.path.exists(shmem_path):
                os.remove(shmem_path)
        except (FileNotFoundError, OSError):
            pass
        try:
            os.remove(QUOTE_INGEST_SEGMENT)
        except (FileNotFoundError, OSError):
            pass

    async def start(self, mode: str, date: str = "", speed: float = 0.0) -> None:
        """启动 quote-ingest 子进程 + 信号轮询。"""
        await self.stop()
        self._mode = mode
        self._date = date or self._today()
        self._speed = speed
        # 二进制缺失（未构建/路径不对）时降级：不拉起子进程，也不碰共享内存段，
        # 其余链路（tick 消费、看板、回放控制）继续可用。
        if not self._binary_ready():
            self._degraded = f"quote-ingest 不可用: {QUOTE_INGEST_BIN}"
            logger.warning(
                "signal ingest: %s，信号链路降级（封板/K线信号不可用）", self._degraded
            )
            return
        self._degraded = ""
        # 重置共享内存段（避免模式切换时信号累积爆满）
        self._reset_segment()
        # 段被删除后 quote-ingest 必然重建，send_seq 从 1 重新计数；因此
        # shm_reader 游标必须无条件重置（旧游标会超前 → 直接跳过新区间的信号）。
        # 注意不能用「MDBX start<=1」判断：段序号与 MDBX 游标是两个独立空间。
        start = self._resolve_start(mode, date)
        self._reader.reset_cursor()
        cmd = self._build_cmd(mode, date, speed)
        logger.info("signal ingest: 启动 quote-ingest mode=%s date=%s start=%d cmd=%s", mode, date, start, cmd)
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
        try:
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
                    signals = await asyncio.to_thread(self._reader.read_signals, 5000)
                    if signals:
                        # 统一流程：增量信号 → 落 SQLite（K线/封板/最新状态）
                        stats = await asyncio.to_thread(
                            persist_signals, signals, self._date
                        )
                        # 过渡：同步更新内存快照（前端暂读快照，后续改读 SQLite）
                        apply_signals(signals)
                        logger.info("signal ingest: 消费 %d 条信号 %s", len(signals), stats)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("signal ingest: 读信号失败 %s", exc)
                # 策略表快照：读一次 shm 行情快照，更新各快照表（复用同一 0.5s 心跳）
                try:
                    from ..board import (
                        capacity_mode,
                        consecutive_auction,
                        consecutive_intraday,
                        first_board_auction,
                        first_board_intraday,
                    )
                    from ..board._snapshot_common import read_snapshots

                    snapshots = await asyncio.to_thread(read_snapshots)
                    if snapshots:
                        for updater in (
                            first_board_auction.update_snapshot,
                            first_board_intraday.update_snapshot,
                            consecutive_auction.update_snapshot,
                            consecutive_intraday.update_snapshot,
                            capacity_mode.update_snapshot,
                        ):
                            await asyncio.to_thread(updater, self._date, snapshots)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("signal ingest: 策略表快照更新失败 %s", exc)
                await asyncio.sleep(POLL_INTERVAL)

            # 子进程退出后，最后读一次剩余信号
            try:
                signals = await asyncio.to_thread(self._reader.read_signals, 5000)
                if signals:
                    await asyncio.to_thread(persist_signals, signals, self._date)
                    apply_signals(signals)
            except Exception:  # noqa: BLE001
                pass
        finally:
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
                await asyncio.wait_for(self._proc.wait(), timeout=5)
            except (asyncio.TimeoutError, Exception):  # noqa: BLE001
                # terminate 超时（回放子进程 CPU 密集不响应），强制 kill
                try:
                    self._proc.kill()
                    await self._proc.wait()
                except Exception:  # noqa: BLE001
                    pass
        self._proc = None

    def pause(self) -> None:
        """暂停回放：SIGSTOP 冻结 quote-ingest 进程（保留内存状态，SIGCONT 恢复）。"""
        if self._proc is not None and self._proc.returncode is None:
            try:
                os.kill(self._proc.pid, signal.SIGSTOP)
                self._paused = True
                logger.info("signal ingest: 暂停回放 pid=%d", self._proc.pid)
            except (ProcessLookupError, PermissionError) as exc:
                logger.warning("signal ingest: 暂停失败 %s", exc)

    def resume(self) -> None:
        """继续回放：SIGCONT 解冻 quote-ingest 进程。"""
        if self._proc is not None and self._proc.returncode is None:
            try:
                os.kill(self._proc.pid, signal.SIGCONT)
                self._paused = False
                logger.info("signal ingest: 继续回放 pid=%d", self._proc.pid)
            except (ProcessLookupError, PermissionError) as exc:
                logger.warning("signal ingest: 继续失败 %s", exc)
