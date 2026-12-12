"""收盘从盘中快照表导入首次触板日志（`limit_up_first_log`，只建 ``first_touch`` 行）。

## 口径（2026-12-12 产品确认）

| 项 | 口径 |
|---|---|
| 触发 | **收盘后**由 `close_main` 调用（阶段 1.2），盘中不再逐 tick 写这张表 |
| 源 | `first_board_intraday_snapshot` ∪ `consecutive_intraday_snapshot` 当日行；同一票出现在两张表时取 `time` 最早的一行 |
| `tick_time` | 快照 `time`（首次入池时刻，`time` 在入池后冻结） |
| `price` / `pct_chg` | 快照表的**最新值**（收盘时即收盘口径；不再回填"入池当刻价"） |
| 阈值 | 只导入 `model_score_latest` 里 `limit_up_v3.seal_prob >= 阈值` 的票（默认 `0.837383`，即页面/邮件同口径门槛，可用 `QSG_LIMIT_UP_LOG_MIN_SEAL_PROB` 覆盖）；无分或低于阈值的不建行 |
| `upper_limit` / `pre_close` | 留空（盘中快照表没有这两列） |
| `event_type` | 固定 `first_touch`；**暂不生成** `first_break`（盘中表没有炸板时刻） |
| 249 参数 / 收盘分 | 本模块只**建行**；随后 `close_main` 阶段 1.5（`app.audit.close_fill`）用收盘因子段 UPDATE 补齐并改成收盘口径分数 |
| 幂等 | `write_limit_up_log` 的 `INSERT OR IGNORE` 按 `(trade_date, ts_code, event_type)`；重跑只补缺行 |

## 为什么不在盘中写

盘中事件触发（旧的 `live_audit` 路径）要求当刻因子行已发布、且逐 tick 判定，
存在漏事件（服务重启/进程卡顿）、口径不一致（触板当刻分 vs 收盘分）、以及
`QSG_SCORE_AUDIT` 忘记开启就整天无行的问题。收盘一次性从快照表定行 + 收盘因子段
补分，口径稳定、可复现，也便于重跑。

## 不做的事

- 不做触板校验（快照表入池是「触板 ∪ 分数驱动」的并集，含"预测将封板"的票）；
- 不写炸板行；
- 不改快照表与 `limit_up_first_log` 的表结构。
"""

from __future__ import annotations

import logging
import os
import sqlite3
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

from ..persistence.limit_up_log import EVENT_FIRST_TOUCH, write_limit_up_log

logger = logging.getLogger(__name__)

_TZ = timezone(timedelta(hours=8))

#: 盘中快照表（只考虑这两张；竞价表不参与）。
SNAPSHOT_TABLES: tuple[str, ...] = (
    "first_board_intraday_snapshot",
    "consecutive_intraday_snapshot",
)

DEFAULT_MODEL_ID = "limit_up_v3"

#: 阈值默认值与页面/邮件门槛一致（`min_seal_prob=0.837383`）。
THRESHOLD_ENV = "QSG_LIMIT_UP_LOG_MIN_SEAL_PROB"
DEFAULT_MIN_SEAL_PROB = 0.837383

TOUCH_LIMIT_TYPES = ("U", "Z")

#: 跳过原因（统计用）。
SKIP_BELOW_THRESHOLD = "below_threshold"
SKIP_NO_SCORE = "no_score"
SKIP_UNTOUCH = "untouch"
SKIP_NO_LIMIT_PRICE = "no_limit_price"


def default_min_seal_prob() -> float:
    """阈值：``QSG_LIMIT_UP_LOG_MIN_SEAL_PROB``，非法值回落 0.837383。"""
    raw = os.getenv(THRESHOLD_ENV, "").strip()
    if not raw:
        return DEFAULT_MIN_SEAL_PROB
    try:
        return float(raw)
    except ValueError:
        logger.warning("snapshot import: %s 非法（%r），回落 %s",
                       THRESHOLD_ENV, raw, DEFAULT_MIN_SEAL_PROB)
        return DEFAULT_MIN_SEAL_PROB


# ── 读快照表 ────────────────────────────────────────────────────────────────

def _connect_ro(db_path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def _num(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number


def _next_service_date(conn: sqlite3.Connection, trade_date: str) -> Optional[str]:
    """`daily_limit` 里服务于下一个交易日的键（即该日涨停名单所在行）。"""
    row = conn.execute(
        "SELECT MIN(trade_date) FROM daily_limit WHERE trade_date > ?",
        (trade_date,),
    ).fetchone()
    return str(row[0]) if row and row[0] else None


def snapshot_rows(conn: sqlite3.Connection, trade_date: str) -> list[dict]:
    """两张盘中快照表当日行；同一票取 `time` 最早的一行，按 (time, ts_code) 排序。"""
    best: dict[str, dict] = {}
    for table in SNAPSHOT_TABLES:
        rows = conn.execute(
            f'SELECT ts_code, time, price, pct_chg, "close" '
            f"FROM {table} WHERE trade_date = ?",
            (trade_date,),
        )
        for row in rows:
            item = {**dict(row), "snapshot_table": table}
            code = str(item["ts_code"])
            prev = best.get(code)
            if prev is None or str(item["time"] or "") < str(prev["time"] or ""):
                best[code] = item
    return sorted(best.values(), key=lambda r: (str(r["time"] or ""), str(r["ts_code"])))


# ── 组装记录 ────────────────────────────────────────────────────────────────

def build_records(
    db_path: str | Path,
    trade_date: str,
    *,
    min_seal_prob: Optional[float] = None,
    model_id: str = DEFAULT_MODEL_ID,
    touch_check: bool = False,
) -> tuple[list[dict], list[dict]]:
    """返回 ``(待写入记录, 被跳过的行)``；跳过行带 ``kind`` / ``reason``。

    ``min_seal_prob`` 为 ``None`` 时不套阈值（手工工具/排障用）；
    ``close_main`` 调用时传 :func:`default_min_seal_prob`。
    """
    from ..score.pkl249.feature_map import SPECS

    conn = _connect_ro(db_path)
    try:
        names = {
            str(row["ts_code"]): str(row["name"])
            for row in conn.execute(
                "SELECT ts_code, name FROM stock_basic WHERE name IS NOT NULL AND name != ''"
            )
        }
        scores = {
            str(row["ts_code"]): dict(row)
            for row in conn.execute(
                "SELECT ts_code, value, input_ts, model_version FROM model_score_latest "
                "WHERE trade_date = ? AND model_id = ? AND output_name = 'seal_prob'",
                (trade_date, model_id),
            )
        }
        registry = conn.execute(
            "SELECT model_version FROM model_registry WHERE model_id = ?", (model_id,)
        ).fetchone()
        registry_version = (
            str(registry["model_version"]) if registry and registry["model_version"] else "v1"
        )

        limit_rows: dict[str, dict] = {}
        auction: dict[str, dict] = {}
        if touch_check:
            service_date = _next_service_date(conn, trade_date)
            if not service_date:
                raise SystemExit(
                    f"daily_limit 中没有 {trade_date} 之后的服务日期，无法判定触板"
                )
            limit_rows = {
                str(row["ts_code"]): dict(row)
                for row in conn.execute(
                    "SELECT ts_code, limit_type, limit_times, close, name "
                    "FROM daily_limit WHERE trade_date = ?",
                    (service_date,),
                )
            }
            auction = {
                str(row["ts_code"]): dict(row)
                for row in conn.execute(
                    "SELECT ts_code, upper_limit, pre_close FROM auction_limit "
                    "WHERE trade_date = ?",
                    (trade_date,),
                )
            }

        records: list[dict] = []
        skipped: list[dict] = []
        for snap in snapshot_rows(conn, trade_date):
            code = str(snap["ts_code"])
            price = _num(snap["price"])
            pct_chg = _num(snap["pct_chg"])
            upper = None
            pre_close = None
            if touch_check:
                limit = limit_rows.get(code)
                if not limit or str(limit.get("limit_type")) not in TOUCH_LIMIT_TYPES:
                    skipped.append({
                        **snap,
                        "kind": SKIP_UNTOUCH,
                        "reason": "未触板（次日 daily_limit 无 U/Z）"
                        if limit else "未触板（次日 daily_limit 无该票）",
                    })
                    continue
                auc = auction.get(code) or {}
                upper = _num(auc.get("upper_limit"))
                pre_close = _num(auc.get("pre_close"))
                if not upper or not pre_close:
                    skipped.append({
                        **snap, "kind": SKIP_NO_LIMIT_PRICE,
                        "reason": "缺少涨停价/昨收（auction_limit）",
                    })
                    continue
                price, pct_chg = upper, round((upper / pre_close - 1.0) * 100.0, 2)

            score = scores.get(code) or {}
            score_value = _num(score.get("value"))
            if min_seal_prob is not None:
                if score_value is None:
                    skipped.append({
                        **snap, "kind": SKIP_NO_SCORE,
                        "reason": f"无 {model_id}.seal_prob，过不了阈值",
                    })
                    continue
                if score_value < min_seal_prob:
                    skipped.append({
                        **snap, "kind": SKIP_BELOW_THRESHOLD,
                        "reason": f"seal_prob {score_value:.4f} < 阈值 {min_seal_prob}",
                    })
                    continue

            input_ts = score.get("input_ts")
            feature_ts_ns = (
                int(round(float(input_ts) * 1_000_000_000)) if input_ts else None
            )
            records.append(
                {
                    "event_type": EVENT_FIRST_TOUCH,
                    "trade_date": trade_date,
                    "ts_code": code,
                    "name": names.get(code) or "",
                    "tick_time": str(snap["time"] or ""),
                    "price": price,
                    "upper_limit": upper,
                    "pre_close": pre_close,
                    "pct_chg": pct_chg,
                    "model_id": model_id,
                    "model_version": score.get("model_version") or registry_version,
                    "score": score_value,
                    "feature_ts_event_ns": feature_ts_ns,
                    "feature_count": 0,
                    "feature_missing": len(SPECS),
                    "features": None,
                    "logged_at": datetime.now(_TZ).isoformat(timespec="seconds"),
                }
            )
        return records, skipped
    finally:
        conn.close()


# ── 写库 ────────────────────────────────────────────────────────────────────

def import_limit_up_log_from_snapshots(
    *,
    db_path: str | Path,
    trade_date: str,
    min_seal_prob: Optional[float] = None,
    model_id: str = DEFAULT_MODEL_ID,
    touch_check: bool = False,
    dry_run: bool = False,
) -> dict[str, int]:
    """把盘中快照表当日行按阈值导入 `limit_up_first_log`（只建 ``first_touch`` 行）。

    返回统计：``candidates``（建行候选）/ ``written``（新写入）/
    ``existing``（已存在跳过）/ ``skipped``（跳过总数）/
    ``below_threshold`` / ``no_score`` / ``untouch`` / ``no_limit_price``。
    """
    records, skipped = build_records(
        db_path,
        trade_date,
        min_seal_prob=min_seal_prob,
        model_id=model_id,
        touch_check=touch_check,
    )
    kinds = Counter(str(item.get("kind") or "") for item in skipped)
    stats = {
        "candidates": len(records),
        "written": 0,
        "existing": 0,
        "skipped": len(skipped),
        SKIP_BELOW_THRESHOLD: kinds.get(SKIP_BELOW_THRESHOLD, 0),
        SKIP_NO_SCORE: kinds.get(SKIP_NO_SCORE, 0),
        SKIP_UNTOUCH: kinds.get(SKIP_UNTOUCH, 0),
        SKIP_NO_LIMIT_PRICE: kinds.get(SKIP_NO_LIMIT_PRICE, 0),
    }
    if dry_run or not records:
        return stats

    db_file = str(db_path)
    conn = sqlite3.connect(db_file, timeout=30)
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        for record in records:
            exists = conn.execute(
                "SELECT 1 FROM limit_up_first_log "
                "WHERE trade_date=? AND ts_code=? AND event_type=?",
                (record["trade_date"], record["ts_code"], record["event_type"]),
            ).fetchone()
            if exists:
                stats["existing"] += 1
                continue
            if write_limit_up_log(db_file, record):
                stats["written"] += 1
    finally:
        conn.close()

    logger.info(
        "snapshot import: %s 快照导入完成 %s",
        trade_date,
        " ".join(f"{k}={v}" for k, v in stats.items()),
    )
    return stats
