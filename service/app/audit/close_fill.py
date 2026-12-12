"""收盘快照批量填充：把当日每只票的**分数 + 249 个参数值**写进 `limit_up_first_log`。

## 为什么要单独一个收盘任务

行本身由 `app.audit.snapshot_import`（close_main 阶段 1.2）从盘中快照表建出，
此时只有入池时刻与 `model_score_latest` 的分；249 参数要等收盘因子段冻结后才齐全
（实测 2026-12-08 002086 在 09:38:33 只有 43/249 列有值）。收盘时因子段已冻结、
覆盖完整，因此把 249 参数与分数统一改成**收盘快照**，口径稳定、可复现。

一行的两套时间语义（由 ``eval_mode`` 区分）：

- 事件元数据（``tick_time`` / ``tick_ns``）= 入池/触板那一刻；``price`` / ``pct_chg``
  按产品口径取**快照最新值**（收盘即收盘口径）；
- ``features_text`` / ``seal_prob`` / ``feature_count`` = **收盘快照**（``eval_mode='close'``）。

## 并发约束（收盘填充与其它写者）

1. **只 UPDATE、不 INSERT** —— 行由阶段 1.2 的快照导入（``INSERT OR IGNORE``）创建；
   填充不会凭空造行。
2. **快照只读一次** —— 整市场一次性 `FactorSnapshot.read()`，不逐票重复扫段。
3. **单事务 + ``BEGIN IMMEDIATE`` + ``busy_timeout``** —— 与 backend 进程的写入
   串行化，天然幂等（watcher 失败重跑也安全）。
4. **调用时机** —— 必须在「当日事件已落库」之后（``saw_close`` 成立、且当天不会
   再有新 tick）。若个别票未命中（事件行还没写），返回的 ``missing`` 会 > 0，
   调用方延后重试即可。
"""

from __future__ import annotations

import json
import logging
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from ..persistence.limit_up_log import update_limit_up_log_close

logger = logging.getLogger(__name__)

_TZ = timezone(timedelta(hours=8))

DEFAULT_SEGMENT = "/dev/shm/qsg_factors_close.flink"
DEFAULT_MODEL_ID = "limit_up_v3"
DEFAULT_MODEL_VERSION = "v1"


def _num(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def features_from_row(row: Optional[Mapping[str, Any]]) -> tuple[dict[str, Any], int]:
    """按模型输入顺序（``SPECS``）生成 249 参数的宽表，并统计非空列数。

    与 `live_audit._feature_payload` / `tools/backfill_limit_up_log.py` 同一口径：
    key = ``spec.row_key``（= ``signal.field``），缺失为 ``None``。
    """
    from ..score.pkl249.feature_map import SPECS

    features: dict[str, Any] = {}
    present = 0
    if isinstance(row, Mapping):
        for spec in SPECS:
            value = None
            for key in spec.row_keys:
                if key in row:
                    value = _num(row[key])
                    break
            features[spec.row_key] = value
            if value is not None:
                present += 1
    else:
        for spec in SPECS:
            features[spec.row_key] = None
    return features, present


def _load_codes(db_path: Path, trade_date: str) -> list[str]:
    import sqlite3

    from ..persistence.limit_up_log import TABLE

    conn = sqlite3.connect(str(db_path), timeout=30)
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        rows = conn.execute(
            f"SELECT DISTINCT ts_code FROM {TABLE} WHERE trade_date = ? ORDER BY ts_code",
            (trade_date,),
        ).fetchall()
    finally:
        conn.close()
    return [str(row[0]) for row in rows if row and row[0]]


def _scores(model: Any, rows: Sequence[Mapping[str, Any]], trade_date: int) -> dict[str, float]:
    """批量出分（一次 predict 整批，避免逐票重复加载/推理）。"""
    if not rows:
        return {}
    try:
        out = model.predict(list(rows), trade_date)
    except Exception as exc:  # noqa: BLE001 - 出分失败不阻断填充
        logger.warning("close fill: 批量出分失败：%s", exc)
        return {}
    scores: dict[str, float] = {}
    for item in out:
        code = str(item.get("ts_code") or "")
        value = _num(item.get("seal_prob"))
        if code and value is not None:
            scores[code] = value
    return scores


def fill_limit_up_log_from_snapshot(
    *,
    db_path: str | Path,
    trade_date: str,
    segment: str | Path = DEFAULT_SEGMENT,
    model_dir: str | Path,
    model_id: str = DEFAULT_MODEL_ID,
    dry_run: bool = False,
) -> dict[str, int]:
    """用**收盘因子段**覆盖当日 `limit_up_first_log` 的 249 参数与分数。

    返回统计：``codes``（表里的票数）/ ``filled``（段里有行的票）/
    ``no_row``（段里没这只票）/ ``no_score``（低于覆盖阈值、模型不出分）/
    ``updated``（实际更新的表行数，同票两行算 2）/ ``missing``（表中行未命中）。
    """
    from ..models.pkl249 import load_model
    from ..runner.factor_snapshot import FactorSnapshot
    from ..runner.pipeline import _group_by_symbol

    db_file = Path(db_path)
    codes = _load_codes(db_file, trade_date)
    stats = {
        "codes": len(codes),
        "filled": 0,
        "no_row": 0,
        "no_score": 0,
        "updated": 0,
        "missing": 0,
    }
    if not codes:
        return stats

    # ① 因子段只读一次（收盘后已冻结；增量读取器在这里用不上）
    snapshot = FactorSnapshot(str(segment))
    try:
        reading = snapshot.read()
    finally:
        snapshot.close()
    grouped = _group_by_symbol(reading)

    model = load_model(str(model_dir))
    model_version = Path(model_dir).parent.name or DEFAULT_MODEL_VERSION

    # ② 组装可出分的票（缺行/缺列的照常写，分数为 None）
    targets: list[tuple[str, Mapping[str, Any]]] = []
    for code in codes:
        row = grouped.get(code)
        if not isinstance(row, Mapping):
            stats["no_row"] += 1
            continue
        targets.append((code, row))

    score_map = _scores(model, [row for _, row in targets], int(trade_date))

    payloads: list[dict[str, Any]] = []
    for code, row in targets:
        features, present = features_from_row(row)
        score = score_map.get(code)
        if score is None:
            stats["no_score"] += 1
        try:
            features_text = json.dumps(
                features, ensure_ascii=False, allow_nan=False, separators=(",", ":")
            )
        except (TypeError, ValueError) as exc:
            logger.warning("close fill: %s 参数序列化失败：%s", code, exc)
            continue
        payloads.append(
            {
                "ts_code": code,
                "score": score,
                "feature_count": present,
                "feature_missing": len(features) - present,
                "feature_ts_event_ns": int(row.get("ts_event") or 0) or None,
                "features": features,
                "features_text": features_text,
                "model_id": model_id,
                "model_version": model_version,
            }
        )

    stats["filled"] = len(payloads)
    if dry_run or not payloads:
        return stats

    updated, missing = update_limit_up_log_close(db_file, trade_date, payloads)
    stats["updated"] = updated
    stats["missing"] = missing
    logger.info(
        "close fill: %s 收盘填充完成 codes=%s filled=%s no_row=%s no_score=%s updated=%s missing=%s",
        trade_date,
        stats["codes"],
        stats["filled"],
        stats["no_row"],
        stats["no_score"],
        stats["updated"],
        stats["missing"],
    )
    return stats
