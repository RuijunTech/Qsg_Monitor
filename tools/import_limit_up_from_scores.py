#!/usr/bin/env python3
"""按「盘中打分门槛」回填 `limit_up_first_log` 的 `first_touch` 行。

适用场景：`live_audit` 未开启（或该日没跑审计），但盘中打分与快照表都还在。
用 `model_score_latest` 里 `limit_up_v3.seal_prob >= 门槛` 的票补一份触板事件行，
把这些「达到盘中入池分数」的票也记进 `limit_up_first_log`。

数据口径（与 `tools/import_limit_up_from_snapshot.py` 保持一致）：

- 候选：`model_score_latest[<date>]`，`model_id='limit_up_v3'`、
  `output_name='seal_prob'`、`value >= --min-seal-prob`。
- 触板证据：`daily_limit` 中**服务 <date> 的下一交易日**的行，`limit_type ∈ {U, Z}`
  （U=收盘涨停，Z=盘中触板后炸板）。该表的 `trade_date` 是“服务日期”，不是涨停发生日。
  没有 U/Z 的票跳过（当天没触板，不能记 `first_touch`）。
- 排除**竞价涨停 ∧ 开盘即涨停**（一字板 / 开盘封板）：涨停在集合竞价就形成，
  不是盘中板，与盘中池口径一致（``--include-auction-open-limit`` 可关闭）。
- `upper_limit` / `pre_close` / 兜底 `tick_time`：`auction_limit[<date>]`。
- `tick_time` / `price`：优先取盘中快照表的首次入池时刻（`first_board_intraday_snapshot`
  / `consecutive_intraday_snapshot`），没有快照行（竞价涨停不入盘中池）时用
  `auction_limit.time`。`price` 一律写涨停价（触板价），与已有回填口径一致。
- `seal_prob` / `model_version` / `feature_ts_event_ns`：`model_score_latest` 的
  **最新一次打分**，`feature_ts_event_ns` 记该次打分的 `input_ts`（不保证等于触板 tick）。
- 因子列留空：`feature_count=0`、`feature_missing=len(SPECS)`、`features_text='null'`
  （库里只留了分，没有当日因子行）。

`write_limit_up_log` 的 `INSERT OR IGNORE` 保证按
`(trade_date, ts_code, event_type)` 幂等，重复跑不会覆盖已有行。

用法::

    service/.venv/bin/python tools/import_limit_up_from_scores.py \
        --date 20261208 --min-seal-prob 0.837383 --dry-run
    service/.venv/bin/python tools/import_limit_up_from_scores.py \
        --date 20261208 --min-seal-prob 0.837383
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
MODEL_ID = "limit_up_v3"
OUTPUT_NAME = "seal_prob"
_TZ = timezone(timedelta(hours=8))


def _connect_ro(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def _next_service_date(conn: sqlite3.Connection, trade_date: str) -> str | None:
    row = conn.execute(
        "SELECT MIN(trade_date) FROM daily_limit WHERE trade_date > ?",
        (trade_date,),
    ).fetchone()
    return str(row[0]) if row and row[0] else None


def _auction_open_limit(conn: sqlite3.Connection, trade_date: str) -> frozenset[str]:
    """竞价涨停 ∧ 开盘即涨停（一字板 / 开盘封板）的代码集合。

    与 ``app.board.sources.load_auction_open_limit`` 同一判据（严格版）：
    09:25 ``bid_p >= upper_limit`` **且** 撮合价 ``open_price >= upper_limit``。
    数据缺失（无 ``upper_limit`` / ``open_price`` NULL）一律不排除（fail-open）。
    """
    excluded: set[str] = set()
    for row in conn.execute(
        "SELECT ts_code, bid_p, upper_limit, open_price FROM auction_limit "
        "WHERE trade_date = ?",
        (trade_date,),
    ):
        upper = row["upper_limit"]
        bid_p = row["bid_p"]
        open_price = row["open_price"]
        if upper is None or float(upper) <= 0:
            continue
        if (
            bid_p is not None
            and float(bid_p) >= float(upper)
            and open_price is not None
            and float(open_price) >= float(upper)
        ):
            excluded.add(str(row["ts_code"]))
    return frozenset(excluded)


def build_records(
    db_path: str,
    trade_date: str,
    min_seal_prob: float,
    include_auction_open_limit: bool = False,
) -> tuple[list[dict], list[dict]]:
    """返回 (待写入记录, 被跳过的候选及原因)。"""
    conn = _connect_ro(db_path)
    try:
        service_date = _next_service_date(conn, trade_date)
        if not service_date:
            raise SystemExit(
                f"daily_limit 中没有 {trade_date} 之后的服务日期，无法判定触板"
            )

        scores = {
            row["ts_code"]: dict(row)
            for row in conn.execute(
                "SELECT ts_code, value, input_ts, model_version FROM model_score_latest "
                "WHERE trade_date = ? AND model_id = ? AND output_name = ? "
                "AND value >= ? ORDER BY value DESC",
                (trade_date, MODEL_ID, OUTPUT_NAME, min_seal_prob),
            )
        }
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
                "SELECT ts_code, upper_limit, pre_close, time FROM auction_limit "
                "WHERE trade_date = ?",
                (trade_date,),
            )
        }
        auction_open_limit = _auction_open_limit(conn, trade_date)
        snapshots: dict[str, dict] = {}
        for table in SNAPSHOT_TABLES:
            for row in conn.execute(
                f'SELECT ts_code, time, price, pct_chg FROM {table} WHERE trade_date = ?',
                (trade_date,),
            ):
                snapshots.setdefault(row["ts_code"], {**dict(row), "table": table})
        names = {
            row["ts_code"]: row["name"]
            for row in conn.execute("SELECT ts_code, name FROM stock_basic")
        }
        registry = conn.execute(
            "SELECT model_version FROM model_registry WHERE model_id = ?", (MODEL_ID,)
        ).fetchone()
        registry_version = str(registry[0]) if registry and registry[0] else "v1"

        records: list[dict] = []
        skipped: list[dict] = []
        for code, score in scores.items():
            limit = limit_rows.get(code)
            if not limit or limit["limit_type"] not in TOUCH_LIMIT_TYPES:
                skipped.append(
                    {
                        "ts_code": code,
                        "score": score["value"],
                        "reason": (
                            f"未触板（服务日 {service_date} daily_limit "
                            f"limit_type={limit['limit_type'] if limit else '缺行'}）"
                        ),
                    }
                )
                continue
            if code in auction_open_limit and not include_auction_open_limit:
                skipped.append(
                    {
                        "ts_code": code,
                        "score": score["value"],
                        "reason": "竞价涨停 ∧ 开盘即涨停（不是盘中板）",
                    }
                )
                continue
            auc = auction.get(code) or {}
            upper = auc.get("upper_limit")
            pre_close = auc.get("pre_close")
            if not upper or not pre_close:
                skipped.append(
                    {
                        "ts_code": code,
                        "score": score["value"],
                        "reason": "缺少涨停价/昨收（auction_limit）",
                    }
                )
                continue
            snap = snapshots.get(code)
            tick_time = str((snap or {}).get("time") or auc.get("time") or "")
            if not tick_time:
                skipped.append(
                    {"ts_code": code, "score": score["value"], "reason": "无可用 tick 时间"}
                )
                continue
            input_ts = score.get("input_ts")
            records.append(
                {
                    "event_type": EVENT_FIRST_TOUCH,
                    "trade_date": trade_date,
                    "ts_code": code,
                    "name": names.get(code) or limit.get("name") or "",
                    "tick_time": tick_time,
                    "price": float(upper),
                    "upper_limit": float(upper),
                    "pre_close": float(pre_close),
                    "pct_chg": round((float(upper) / float(pre_close) - 1.0) * 100.0, 2),
                    "model_id": MODEL_ID,
                    "model_version": score.get("model_version") or registry_version,
                    "score": score.get("value"),
                    "feature_ts_event_ns": (
                        int(round(float(input_ts) * 1_000_000_000)) if input_ts else None
                    ),
                    "feature_count": 0,
                    "feature_missing": len(SPECS),
                    "features": None,
                    "logged_at": datetime.now(_TZ).isoformat(timespec="seconds"),
                    "snapshot_table": (snap or {}).get("table") or "",
                    "tick_time_source": "snapshot" if snap else "auction_limit",
                }
            )
        return records, skipped
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", required=True, help="交易日 YYYYMMDD（事件发生日）")
    parser.add_argument("--min-seal-prob", type=float, required=True, help="seal_prob 门槛")
    parser.add_argument("--db", default=DEFAULT_DB, help="immutable DB")
    parser.add_argument(
        "--include-auction-open-limit",
        action="store_true",
        help="不排除「竞价涨停 ∧ 开盘即涨停」（默认排除，与盘中池口径一致）",
    )
    parser.add_argument("--dry-run", action="store_true", help="只打印，不写库")
    args = parser.parse_args()

    if not Path(args.db).is_file():
        print(f"DB 不存在：{args.db}", file=sys.stderr)
        return 2

    from app.persistence.schema import init_immutable_db

    init_immutable_db(args.db)

    records, skipped = build_records(
        args.db, args.date, args.min_seal_prob, args.include_auction_open_limit
    )
    print(
        f"日期 {args.date}：seal_prob >= {args.min_seal_prob} 候选 {len(records)} 只，"
        f"跳过 {len(skipped)} 只"
    )
    for row in skipped:
        print(f"  跳过 {row['ts_code']} (seal_prob={row['score']}): {row['reason']}")

    existing = 0
    written = 0
    if not args.dry_run:
        conn = sqlite3.connect(args.db, timeout=30)
        conn.execute("PRAGMA busy_timeout=30000")
        try:
            for record in records:
                before = conn.execute(
                    f"SELECT 1 FROM {TABLE} "
                    "WHERE trade_date=? AND ts_code=? AND event_type=?",
                    (record["trade_date"], record["ts_code"], record["event_type"]),
                ).fetchone()
                if before:
                    existing += 1
                    continue
                if write_limit_up_log(args.db, record):
                    written += 1
        finally:
            conn.close()

    for record in records:
        print(
            f"  {record['ts_code']} {record['name']:<8} "
            f"time={record['tick_time']}({record['tick_time_source']}) "
            f"price={record['price']:.2f} pct={record['pct_chg']:.2f}% "
            f"seal_prob={record['score']:.6f}"
        )
    if args.dry_run:
        print(f"dry-run：将写入 {len(records)} 行")
    else:
        print(f"完成：写入 {written} 行，已存在 {existing} 行")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
