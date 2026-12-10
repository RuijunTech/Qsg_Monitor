#!/usr/bin/env python3
"""从盘中快照表回填 `limit_up_first_log` 的 `first_touch` 行。

用途：`live_audit` 未开启（或回放时因子段尚未就绪）导致
`limit_up_first_log` 为空时，用「盘中快照表 + 次日 `daily_limit`」补一份
**触板名单**。只写触板事件，不写炸板事件（快照表不保留首次炸板时刻）。

数据口径：

- 候选：`first_board_intraday_snapshot` / `consecutive_intraday_snapshot`
  中 `trade_date=<date>` 的行（`time` = 首次入池时刻）。
- 是否触板：`daily_limit` 中**服务于 <date> 的下一交易日**的行，
  `limit_type ∈ {U, Z}`（U=收盘涨停，Z=炸板；两者都代表盘中曾触及涨停）。
  该表的 `trade_date` 是“服务日期”，不是涨停发生日。
- `upper_limit` / `pre_close`：`auction_limit[<date>]`。
- `seal_prob` / `model_version` / `feature_ts_event_ns`：`model_score_latest[<date>]`
  的 `limit_up_v3.seal_prob`。注意这是**库中最新一次打分**，不一定在触板那个 tick；
  它的时间记在 `feature_ts_event_ns`。
- `price` 写涨停价（触板价）；`tick_time` 暂用快照 `time`。快照首次入池可能是
  “分数驱动”通道（早于真实触板），后续可用整日 tick 扫描修正。

`write_limit_up_log` 的 `INSERT OR IGNORE` 保证按
`(trade_date, ts_code, event_type)` 幂等，重复跑不会覆盖已有行。

用法::

    service/.venv/bin/python tools/import_limit_up_from_snapshot.py \
        --date 20261207 --dry-run
    service/.venv/bin/python tools/import_limit_up_from_snapshot.py \
        --date 20261207
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

SERVICE_ROOT = Path(__file__).resolve().parents[1] / "service"
sys.path.insert(0, str(SERVICE_ROOT))

from app.persistence.limit_up_log import (  # noqa: E402
    EVENT_FIRST_TOUCH,
    TABLE,
    write_limit_up_log,
)
from app.score.pkl249.feature_map import SPECS  # noqa: E402

DEFAULT_DB = os.getenv(
    "IMMUTABLE_DB",
    str(SERVICE_ROOT / "data" / "immutablev2.db"),
)
SNAPSHOT_TABLES = (
    "first_board_intraday_snapshot",
    "consecutive_intraday_snapshot",
)
TOUCH_LIMIT_TYPES = ("U", "Z")
_TZ = timezone(timedelta(hours=8))


def _connect_ro(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def _next_service_date(conn: sqlite3.Connection, trade_date: str) -> str | None:
    """`daily_limit` 里服务于下一个交易日的键（即该日涨停名单所在行）。"""
    row = conn.execute(
        "SELECT MIN(trade_date) FROM daily_limit WHERE trade_date > ?",
        (trade_date,),
    ).fetchone()
    return str(row[0]) if row and row[0] else None


def _snapshot_rows(conn: sqlite3.Connection, trade_date: str) -> list[dict]:
    rows: list[dict] = []
    for table in SNAPSHOT_TABLES:
        for row in conn.execute(
            f'SELECT ts_code, time, price, pct_chg, "close" '
            f"FROM {table} WHERE trade_date = ?",
            (trade_date,),
        ):
            rows.append({**dict(row), "snapshot_table": table})
    return rows


def build_records(db_path: str, trade_date: str) -> tuple[list[dict], list[dict]]:
    """返回 (待写入记录, 被跳过的行及原因)。"""
    conn = _connect_ro(db_path)
    try:
        service_date = _next_service_date(conn, trade_date)
        if not service_date:
            raise SystemExit(
                f"daily_limit 中没有 {trade_date} 之后的服务日期，无法判定触板"
            )

        limit_rows = {
            row["ts_code"]: dict(row)
            for row in conn.execute(
                "SELECT ts_code, limit_type, limit_times, close, name "
                "FROM daily_limit WHERE trade_date = ?",
                (service_date,),
            )
        }
        auction = {
            row["ts_code"]: dict(row)
            for row in conn.execute(
                'SELECT ts_code, upper_limit, pre_close FROM auction_limit '
                "WHERE trade_date = ?",
                (trade_date,),
            )
        }
        scores = {
            row["ts_code"]: dict(row)
            for row in conn.execute(
                "SELECT ts_code, value, input_ts, model_version "
                "FROM model_score_latest "
                "WHERE trade_date = ? AND model_id = 'limit_up_v3' "
                "AND output_name = 'seal_prob'",
                (trade_date,),
            )
        }
        names = {
            row["ts_code"]: row["name"]
            for row in conn.execute("SELECT ts_code, name FROM stock_basic")
        }
        registry = conn.execute(
            "SELECT model_version FROM model_registry WHERE model_id = 'limit_up_v3'"
        ).fetchone()
        registry_version = str(registry[0]) if registry and registry[0] else "v1"

        records: list[dict] = []
        skipped: list[dict] = []
        for snap in _snapshot_rows(conn, trade_date):
            code = snap["ts_code"]
            limit = limit_rows.get(code)
            if not limit or limit["limit_type"] not in TOUCH_LIMIT_TYPES:
                skipped.append(
                    {
                        **snap,
                        "reason": "未触板（daily_limit 无 U/Z）"
                        if limit
                        else "未触板（次日 daily_limit 无该票）",
                    }
                )
                continue
            auc = auction.get(code) or {}
            upper = auc.get("upper_limit")
            pre_close = auc.get("pre_close")
            if not upper or not pre_close:
                skipped.append({**snap, "reason": "缺少涨停价/昨收（auction_limit）"})
                continue
            score = scores.get(code) or {}
            input_ts = score.get("input_ts")
            feature_ts_ns = (
                int(round(float(input_ts) * 1_000_000_000)) if input_ts else None
            )
            pct = round((float(upper) / float(pre_close) - 1.0) * 100.0, 2)
            records.append(
                {
                    "event_type": EVENT_FIRST_TOUCH,
                    "trade_date": trade_date,
                    "ts_code": code,
                    "name": names.get(code) or limit.get("name") or "",
                    "tick_time": snap["time"],
                    "price": float(upper),
                    "upper_limit": float(upper),
                    "pre_close": float(pre_close),
                    "pct_chg": pct,
                    "model_id": "limit_up_v3",
                    "model_version": score.get("model_version")
                    or registry_version,
                    "score": score.get("value"),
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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", required=True, help="交易日 YYYYMMDD（事件发生日）")
    parser.add_argument("--db", default=DEFAULT_DB, help="immutable DB")
    parser.add_argument("--dry-run", action="store_true", help="只打印，不写库")
    args = parser.parse_args()

    if not Path(args.db).is_file():
        print(f"DB 不存在：{args.db}", file=sys.stderr)
        return 2

    # 表不存在时先建表（幂等）。
    from app.persistence.schema import init_immutable_db

    init_immutable_db(args.db)

    records, skipped = build_records(args.db, args.date)
    print(f"日期 {args.date}：候选触板 {len(records)} 只，跳过 {len(skipped)} 只")
    for row in skipped:
        print(f"  跳过 {row['ts_code']}: {row['reason']}")

    existing = 0
    written = 0
    if not args.dry_run:
        conn = sqlite3.connect(args.db, timeout=30)
        conn.execute("PRAGMA busy_timeout=30000")
        for record in records:
            before = conn.execute(
                f"SELECT 1 FROM {TABLE} WHERE trade_date=? AND ts_code=? AND event_type=?",
                (record["trade_date"], record["ts_code"], EVENT_FIRST_TOUCH),
            ).fetchone()
            if before:
                existing += 1
                continue
            if write_limit_up_log(args.db, record):
                written += 1
        conn.close()

    for record in records:
        print(
            f"  {record['ts_code']} {record['name']:<8} "
            f"time={record['tick_time']} price={record['price']:.2f} "
            f"pct={record['pct_chg']:.2f}% seal_prob={record['score']}"
        )
    if args.dry_run:
        print(f"dry-run：将写入 {len(records)} 行")
    else:
        print(f"完成：写入 {written} 行，已存在 {existing} 行")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
