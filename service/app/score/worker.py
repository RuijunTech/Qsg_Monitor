"""打分 worker（独立进程）：读因子共享内存段 → 模型预测 → UPSERT strategy_score。

设计（见与会话讨论）：
- **独立进程**：不依赖 Qsg_Monitor service 进程内的 factor_store，直接按自己的游标读
  因子共享内存段（`/dev/shm/qsg_factors_*`，SeqSegment 布局）。
- **模型来自 limit_up.pyz 的解包缓存**：把 `~/.cache/limit_up_pyz/<sha16>/` 插到
  `sys.path` 前部，pandas/numpy/xgboost 与 `limit_up` 包都从缓存取，**不污染 service venv**。
- 每 `--interval` 秒一轮：增量读段 → 维护 latest`{(signal, symbol) → frame}` →
  选出 65 个建模数值列齐全的行（即已涨停且竞价/委托因子也有值的股票）→ 预测 →
  UPSERT（strategy_id 写空串，按 `(trade_date, ts_code, '')` 主键幂等）。
- 检测段被重建（flink unique_id 变化）→ 关旧 mmap、重置游标、清空 latest。

输出映射：`score ← next_open_to_limit_gain`、`seal_prob ← prob_limit_close`。
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import os
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo

logger = logging.getLogger("score_worker")

CST = ZoneInfo("Asia/Shanghai")


# --------------------------------------------------------------------------- #
# pyz 解包与模型加载
# --------------------------------------------------------------------------- #
def model_cache_dir(pyz: Path) -> Path:
    """与 limit_up.pyz 的 __main__.py 同算法：sha256(pyz)[:16] 作缓存目录名。"""
    key = hashlib.sha256(pyz.read_bytes()).hexdigest()[:16]
    return Path.home() / ".cache" / "limit_up_pyz" / key


def ensure_extracted(pyz: Path) -> Path:
    """确保 pyz 已解包（缺 .ready 时跑一次 --show-contract 触发自解包）。"""
    cache = model_cache_dir(pyz)
    if not (cache / ".ready").exists():
        logger.info("首次运行：解包 %s → %s", pyz, cache)
        subprocess.run([sys.executable, str(pyz), "--show-contract"], check=True)
    return cache


def load_model_and_required(pyz: Path) -> tuple[Any, list[str]]:
    """加载模型（进程内缓存）并返回「原始因子表必须提供的数值列」（= 77 特征 − 12 交叉）。

    这些列齐全的行才可能预测成功；缺失的行由模型 skip。
    """
    cache = ensure_extracted(pyz)
    sys.path.insert(0, str(cache))
    os.environ.setdefault("LIMIT_UP_MODEL_DIR", str(cache / "model"))
    from limit_up.predict import get_model  # noqa: PLC0415
    from limit_up.preprocess import CROSS_FEATURE_NAMES  # noqa: PLC0415

    model = get_model()
    cross = set(CROSS_FEATURE_NAMES)
    required = [c for c in model.feature_names if c not in cross]
    return model, required


def make_predict_fn(model: Any) -> Callable[[list[dict]], list[tuple[str, float, float]]]:
    """把模型包成 `rows(list[dict]) → [(symbol, score, seal_prob)]`（内部用 pandas）。"""
    import pandas as pd  # noqa: PLC0415  （来自 pyz 缓存）

    def _predict(rows: list[dict]) -> list[tuple[str, float, float]]:
        df = pd.DataFrame(rows)
        out = model.predict(df, skip_invalid=True)
        if len(out) != len(df):
            logger.warning("预测行数与输入不符：in=%d out=%d（模型 skip 了缺失行）", len(df), len(out))
        return [
            (str(r["symbol"]), float(r["next_open_to_limit_gain"]), float(r["prob_limit_close"]))
            for _, r in out.iterrows()
        ]

    return _predict


# --------------------------------------------------------------------------- #
# 纯函数（可单测，不依赖 pandas/模型）
# --------------------------------------------------------------------------- #
def update_latest(latest: dict[tuple[str, str], dict], frames: Iterable[dict]) -> int:
    """把一批帧并入 latest（同键覆盖），返回帧数。"""
    n = 0
    for f in frames:
        name = f.get("name")
        symbol = f.get("symbol")
        if not name or not symbol:
            continue
        latest[(name, symbol)] = f
        n += 1
    return n


def _field(frame: dict, field: str) -> float | None:
    for k, v in frame.get("values", []):
        if k == field:
            try:
                return float(v)
            except (TypeError, ValueError):
                return None
    return None


def build_rows(
    latest: dict[tuple[str, str], dict], trade_date: str, required_cols: Iterable[str]
) -> tuple[list[dict], int]:
    """按 symbol 汇总 latest，输出 `date/symbol + 全部必需数值列` 齐全的行。

    返回 `(rows, incomplete_symbols)`；缺任一必需列的 symbol 计入 incomplete（会被模型 skip）。
    """
    per_symbol: dict[str, dict[str, dict]] = {}
    for (name, symbol), frame in latest.items():
        per_symbol.setdefault(symbol, {})[name] = frame

    req = list(required_cols)
    parsed = [(c, *c.split(".", 1)) for c in req]  # (列名, 信号名, 字段名)
    rows: list[dict] = []
    incomplete = 0
    for symbol, signals in per_symbol.items():
        row: dict[str, Any] = {"date": int(trade_date), "symbol": symbol}
        ok = True
        for col, name, field in parsed:
            frame = signals.get(name)
            value = _field(frame, field) if frame else None
            if value is None:
                ok = False
                break
            row[col] = value
        if ok:
            rows.append(row)
        else:
            incomplete += 1
    return rows, incomplete


def upsert_scores(
    db_path: str,
    trade_date: str,
    strategy_id: str,
    preds: Iterable[tuple[str, float, float]],
) -> int:
    """UPSERT 到 strategy_score（主键 trade_date/ts_code/strategy_id，幂等）。

    `preds` = [(ts_code, score, seal_prob)]；`strategy_id` 用**空串**（不能用 NULL：
    SQLite 唯一索引里 NULL 互不相等，会插重复行）。
    """
    now = datetime.now(CST).isoformat(timespec="seconds")
    rows = [(trade_date, ts, strategy_id, score, seal_prob, now) for ts, score, seal_prob in preds]
    if not rows:
        return 0
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        conn.executemany(
            "INSERT INTO strategy_score "
            "(trade_date, ts_code, strategy_id, score, seal_prob, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(trade_date, ts_code, strategy_id) DO UPDATE SET "
            "score=excluded.score, seal_prob=excluded.seal_prob, updated_at=excluded.updated_at",
            rows,
        )
        conn.commit()
    finally:
        conn.close()
    return len(rows)


def segment_uid(flink: str) -> str | None:
    """读 flink 文件内容（真正的段 unique_id）；不存在返回 None。"""
    try:
        with open(flink) as f:
            return f.read().strip()
    except (FileNotFoundError, OSError):
        return None


def process_cycle(
    latest: dict[tuple[str, str], dict],
    trade_date: str,
    required_cols: Iterable[str],
    predict_fn: Callable[[list[dict]], list[tuple[str, float, float]]],
    db_path: str,
    strategy_id: str = "",
) -> dict[str, int]:
    """一轮：组行 → 预测 → 落库；返回统计（便于日志/测试）。"""
    rows, incomplete = build_rows(latest, trade_date, required_cols)
    if not rows:
        return {"rows": 0, "incomplete": incomplete, "written": 0}
    preds = predict_fn(rows)
    written = upsert_scores(db_path, trade_date, strategy_id, preds)
    return {"rows": len(rows), "incomplete": incomplete, "written": written}


# --------------------------------------------------------------------------- #
# 主循环
# --------------------------------------------------------------------------- #
def run(
    segment: str,
    trade_date: str,
    db_path: str,
    pyz: Path,
    interval: float,
    strategy_id: str = "",
    once: bool = False,
    cursor_db: str | None = None,
) -> None:
    # worker 独立游标库（不复用 service 的，避免互相推进）
    if cursor_db:
        os.environ["SHM_CURSOR_DB"] = cursor_db
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # service/ → import app.*
    from app.persistence.shm_reader import ShmSignalReader  # noqa: PLC0415

    model, required_cols = load_model_and_required(pyz)
    predict_fn = make_predict_fn(model)
    logger.info(
        "打分 worker 启动 segment=%s trade_date=%s db=%s interval=%ss 必需列=%d",
        segment, trade_date, db_path, interval, len(required_cols),
    )

    reader = ShmSignalReader(segment)
    latest: dict[tuple[str, str], dict] = {}
    last_uid: str | None = None
    opened = False
    while True:
        uid = segment_uid(segment)
        if uid is None:
            logger.info("段未就绪：%s", segment)
            time.sleep(interval)
            continue
        if uid != last_uid:
            # 段被重建（宿主 live↔replay 切换/重启）：重置游标与内存表
            if opened:
                reader.close()
            reader.reset_cursor()
            latest.clear()
            opened = reader.open()
            last_uid = uid
            logger.info("段（重）打开 uid=%s ok=%s", uid, opened)
        try:
            frames = reader.read_signals(200000)
            if frames:
                update_latest(latest, frames)
                stats = process_cycle(latest, trade_date, required_cols, predict_fn, db_path, strategy_id)
                # 即使可打分=0 也打日志（能看到「不完整」计数，避免误以为 worker 没工作）
                logger.info(
                    "因子帧=%d latest=%d 可打分=%d 不完整=%d 写入=%d",
                    len(frames), len(latest), stats["rows"], stats["incomplete"], stats["written"],
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("一轮失败：%s", exc)
        if once:
            return
        time.sleep(interval)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="score_worker", description="因子→得分/封板概率 worker")
    p.add_argument("--segment", default=os.getenv("QSG_FACTOR_SEGMENT", "/dev/shm/qsg_factors"))
    p.add_argument("--trade-date", required=True, help="交易日 YYYYMMDD（写入与预测的 date）")
    p.add_argument("--db", default=os.getenv("IMMUTABLE_DB", "/nas/qsg_monitor/state/immutable.db"))
    p.add_argument("--pyz", default=os.getenv("QSG_SCORE_PYZ", "/home/liuhong/download/limit_up.pyz"))
    p.add_argument("--interval", type=float, default=float(os.getenv("QSG_SCORE_INTERVAL", "5")))
    p.add_argument("--strategy-id", default="", help="写入 strategy_score.strategy_id（默认空串）")
    p.add_argument("--cursor-db", default=os.getenv("QSG_SCORE_CURSOR_DB"))
    p.add_argument("--once", action="store_true", help="只跑一轮后退出（测试/调试）")
    args = p.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO, stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    run(
        segment=args.segment, trade_date=args.trade_date, db_path=args.db,
        pyz=Path(args.pyz), interval=args.interval, strategy_id=args.strategy_id,
        once=args.once, cursor_db=args.cursor_db,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
