"""多模型分数消费：分数段 v2 → ``model_score_latest`` UPSERT（D13）。

单写者；每槽 seq 水位增量读取（重启 = 全表扫描追平，UPSERT 幂等）。
UPSERT 带 ``produced_at`` 新者胜保护（乱序 / 回放旧帧不回退）。
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from .score_segment_v2 import ScoreReaderV2, ScoreFrameV2, SegmentV2Error

logger = logging.getLogger(__name__)

CST = ZoneInfo("Asia/Shanghai")


def default_segment_path() -> Path:
    shm_dir = Path(os.getenv("QSG_SHM_DIR", "").strip() or "/dev/shm")
    name = os.getenv("QSG_SCORES_V2", "qsg_scores_v2")
    return name if Path(name).is_absolute() else shm_dir / name


def _trade_date_hint() -> Optional[int]:
    """当前交易日的 ``YYYYMMDD→int`` 提示（signal_ingest 写的文件）；无/非法返回 None。

    用途：段是按 (trade_date, ts_code, model_id) 建槽的**最新值表**，里面会残留
    历次回放/实盘留下的其它交易日的槽。消费者启动时如果把这些槽全量写库，会花
    几分钟往 ``model_score_latest`` 灌旧日期的行（实测 6 个日期、上万行），期间
    当天分数看起来"根本没出来"。有提示就只写当天那批。
    """
    path = Path(os.getenv("QSG_TRADE_DATE_FILE", "/dev/shm/qsg_trade_date"))
    try:
        value = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return int(value) if len(value) == 8 and value.isdigit() else None


def _segment_identity(path: Path) -> Optional[tuple[int, int]]:
    """段文件身份 ``(st_dev, st_ino)``：用于发现"段被换掉了"。

    消费者 mmap 的是**打开那一刻的 inode**；如果期间 Runner 重建了段
    （rm + 新建 / 改名覆盖），旧 mmap 会一直指向已被 unlink 的旧文件，
    于是永远读不到新帧（表现为"分数段有新帧，但库里一行都不更新"）。
    """
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


class ModelScoreWriter:
    """UPSERT 一批 v2 帧（outputs 展开成行，produced_at 新者胜，D13）。"""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)

    def _connect(self) -> sqlite3.Connection:
        if not self.db_path.is_file():
            raise FileNotFoundError(f"不可变状态库不存在：{self.db_path}")
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def upsert_frames(self, frames: list[ScoreFrameV2]) -> int:
        if not frames:
            return 0
        now = datetime.now(CST).isoformat(timespec="seconds")
        rows = []
        for frame in frames:
            for name, value in frame.outputs:
                rows.append(
                    (
                        str(frame.trade_date), frame.ts_code, frame.model_id, name,
                        frame.model_version, float(value),
                        float(frame.input_ts) / 1000.0, float(frame.produced_at) / 1000.0,
                        now, frame.release_id or None, frame.task_id or None,
                    )
                )
        conn = self._connect()
        try:
            conn.executemany(
                "INSERT INTO model_score_latest "
                "(trade_date, ts_code, model_id, output_name, model_version, value, "
                " input_ts, produced_at, updated_at, release_id, task_id) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(trade_date, ts_code, model_id, output_name) DO UPDATE SET "
                "model_version=excluded.model_version, value=excluded.value, "
                "input_ts=excluded.input_ts, produced_at=excluded.produced_at, "
                "updated_at=excluded.updated_at, release_id=excluded.release_id, "
                "task_id=excluded.task_id "
                "WHERE excluded.produced_at >= model_score_latest.produced_at",
                rows,
            )
            conn.commit()
            # 分数变了也算「看板数据已变」：广播只在快照代次 bump 时重建帧，
            # 而回放暂停/收盘后写分时快照是不动的 —— 不 bump 会让看板的
            # 得分值/封板概率停在旧帧（表现为"明明打了分却看不到"）。
            try:
                from ..board import state as board_state

                board_state.bump()
            except Exception:  # noqa: BLE001 - 看板联动失败不影响落库
                pass
            return len(rows)
        finally:
            conn.close()


@dataclass
class MultiConsumerStatus:
    running: bool = False
    segment: Optional[str] = None
    db_path: Optional[str] = None
    read: int = 0
    written: int = 0
    rounds: int = 0
    last_write_at: Optional[float] = None
    last_error: Optional[str] = None

    def as_dict(self) -> dict:
        return {
            "running": self.running,
            "segment": self.segment,
            "db_path": self.db_path,
            "read": self.read,
            "written": self.written,
            "rounds": self.rounds,
            "last_write_at": self.last_write_at,
            "last_error": self.last_error,
        }


class MultiConsumerRuntime:
    """常驻消费循环：段出现 → poll → UPSERT；异常只记不退出（§7）。"""

    def __init__(
        self,
        db_path: str | Path,
        *,
        segment_path: str | Path | None = None,
        poll_interval: float = 1.0,
        now: Optional[object] = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.segment_path = Path(segment_path) if segment_path else default_segment_path()
        self.poll_interval = poll_interval
        self.status = MultiConsumerStatus(
            running=False, segment=str(self.segment_path), db_path=str(self.db_path)
        )
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._now = now if callable(now) else time.time

    # ── 生命周期 ─────────────────────────────────────────────────────────

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="qsg-multi-consumer", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None
        self.status.running = False

    def _loop(self) -> None:
        self.status.running = True
        reader: Optional[ScoreReaderV2] = None
        identity: Optional[tuple[int, int]] = None
        first_poll = True
        writer = ModelScoreWriter(self.db_path)
        while not self._stop.is_set():
            try:
                # 段被重建（新 inode）→ 关掉旧 mmap 重开，否则会对着已删除的
                # 旧文件空转（实测：Runner 重建分数段后，消费者一直读旧 inode，
                # 当天分数永远不落库）。
                current = _segment_identity(self.segment_path)
                if reader is not None and current != identity:
                    logger.warning(
                        "multi-consumer: 分数段已更换（%s → %s），重新打开",
                        identity, current,
                    )
                    reader.close()
                    reader = None
                    first_poll = True
                if reader is None:
                    reader = ScoreReaderV2(self.segment_path)
                    identity = current
                    first_poll = True
                frames = reader.poll()
                if first_poll:
                    # 首次 poll 会把整张表的非空槽都当成"新帧"。只保留当前
                    # 交易日的，避免重启时把历史日期的槽全量重写一遍。
                    first_poll = False
                    hint = _trade_date_hint()
                    if hint is not None:
                        keep = [f for f in frames if int(f.trade_date) == hint]
                        if len(keep) != len(frames):
                            logger.info(
                                "multi-consumer: 首次扫描跳过 %d 个非当日槽（当日 %d）",
                                len(frames) - len(keep), len(keep),
                            )
                        frames = keep
                written = writer.upsert_frames(frames)
                self.status.read += len(frames)
                self.status.written += written
                self.status.rounds += 1
                if frames:
                    self.status.last_write_at = self._now()
                    self.status.last_error = None
            except (SegmentV2Error, FileNotFoundError) as exc:
                # 段尚未创建 / 被换：等下一轮重开（Runner 负责建段）。
                if reader is not None:
                    reader.close()
                    reader = None
                identity = None
                first_poll = True
                self.status.last_error = str(exc)
            except sqlite3.Error as exc:
                self.status.last_error = f"db: {exc}"
                logger.warning("multi-consumer: 落库失败：%s", exc)
            except Exception as exc:  # noqa: BLE001
                self.status.last_error = f"{type(exc).__name__}: {exc}"
                logger.exception("multi-consumer: 轮异常")
            finally:
                self._stop.wait(self.poll_interval)
        if reader is not None:
            reader.close()
