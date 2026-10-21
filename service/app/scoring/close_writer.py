"""盘后日终打分落表（issue #58）：分数段 v2 帧 → ``model_score_close``。

与实时 consumer（``model_score_latest`` 逐行 UPSERT、produced_at 新者胜）不同：

- **按模型整块事务替换**：每个 model_id 一个事务，先 ``DELETE`` 当日该模型全部行
  再批量 INSERT——保证每个模型的截面类输出（如 next_open_to_limit_rank）永远
  来自同一轮完整截面，绝不混两次运行的结果；
- 失败模型不在此出现（帧缺席）：该模型当日旧结果保留（若前一轮成功过），
  属于同日早前完整一轮，仍可用；
- 同日重跑安全（幂等覆盖）。
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .score_segment_v2 import ScoreFrameV2

logger = logging.getLogger("qsg.scoring.close_writer")

CST = ZoneInfo("Asia/Shanghai")

_INSERT_SQL = (
    "INSERT INTO model_score_close "
    "(trade_date, ts_code, model_id, output_name, model_version, value, "
    " input_ts, produced_at, updated_at, release_id, task_id) "
    "VALUES (?,?,?,?,?,?,?,?,?,?,?)"
)


class CloseScoreWriter:
    """分数帧批 → ``model_score_close`` 按模型整块事务替换。"""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)

    def _connect(self) -> sqlite3.Connection:
        if not self.db_path.is_file():
            raise FileNotFoundError(f"不可变状态库不存在：{self.db_path}")
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    @staticmethod
    def _rows_for(
        frames: list[ScoreFrameV2], *, task_id_override: str = "",
    ) -> dict[str, list[tuple]]:
        """帧展开成行，按 model_id 分组（组内即该模型当日完整截面）。"""
        now = datetime.now(CST).isoformat(timespec="seconds")
        by_model: dict[str, list[tuple]] = {}
        for frame in frames:
            trade_date = str(frame.trade_date)
            task_id = task_id_override or frame.task_id or None
            for name, value in frame.outputs:
                row = (
                    trade_date, frame.ts_code, frame.model_id, name,
                    frame.model_version, float(value),
                    float(frame.input_ts) / 1000.0, float(frame.produced_at) / 1000.0,
                    now, frame.release_id or None, task_id,
                )
                by_model.setdefault(frame.model_id, []).append(row)
        return by_model

    def replace_frames(
        self, frames: list[ScoreFrameV2], *, task_id_override: str = "",
    ) -> dict[str, int]:
        """按模型整块替换；返回 ``{model_id: 写入行数}``。

        ``task_id_override``：段内 task_id 是确定性 UUID（编码约束），落表时
        换回可读名（如 ``close_20261020``）。
        """
        if not frames:
            return {}
        by_model = self._rows_for(frames, task_id_override=task_id_override)
        written: dict[str, int] = {}
        conn = self._connect()
        try:
            for model_id, rows in by_model.items():
                trade_date = rows[0][0]
                try:
                    conn.execute(
                        "DELETE FROM model_score_close WHERE trade_date=? AND model_id=?",
                        (trade_date, model_id),
                    )
                    conn.executemany(_INSERT_SQL, rows)
                    conn.commit()
                except sqlite3.Error:
                    conn.rollback()
                    logger.exception(
                        "close_writer: 模型 %s 当日（%s）整块替换失败，跳过", model_id, trade_date,
                    )
                    continue
                written[model_id] = len(rows)
                logger.info(
                    "close_writer: %s %s 替换 %d 行", trade_date, model_id, len(rows),
                )
        finally:
            conn.close()
        return written
