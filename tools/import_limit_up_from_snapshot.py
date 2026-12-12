#!/usr/bin/env python3
"""按**盘中快照表**导入 `limit_up_first_log`（首次触板日志，`first_touch` 行）。

收盘链路里同一实现由 `close_main` 阶段 1.2 自动执行（``app.audit.snapshot_import``），
249 参数与收盘分再由阶段 1.5（``app.audit.close_fill``）补齐。本工具是手动入口，用于：

- 收盘流程失败/漏跑后的补救；
- 只想在某个历史日期上重跑一次导入（需要该日的盘中快照表仍在库里）。

## 口径

| `limit_up_first_log` | 来源 |
|---|---|
| `tick_time` | 快照 `time`（首次入池时刻） |
| `price` / `pct_chg` | 快照表**最新值**（收盘即收盘口径） |
| `name` | `stock_basic` |
| `seal_prob` / `model_version` | `model_score_latest` 的 `limit_up_v3.seal_prob`（可缺） |
| `upper_limit` / `pre_close` | 留空（快照表没有这两列；`--touch-check` 时才从 `auction_limit` 取） |
| `event_type` | 固定 `first_touch`（暂不生成炸板行） |

阈值：默认只导入 `seal_prob >= 0.837383` 的票（与页面/邮件门槛一致，
`QSG_LIMIT_UP_LOG_MIN_SEAL_PROB` 可覆盖）；`--min-seal-prob` 可显式指定，
`--no-threshold` 关闭阈值。

**不做触板校验**：快照表里同时包含「分数驱动入池」的票（首次入池时价格还没到
涨停价），这些行也会写进去；需要旧口径（只留 `daily_limit` 里 U/Z 的票、price
写涨停价）时加 `--touch-check`。

候选表：`first_board_intraday_snapshot` + `consecutive_intraday_snapshot`
（同一票出现在两张表时取 `time` 最早的一行）。

`write_limit_up_log` 的 `INSERT OR IGNORE` 保证按
`(trade_date, ts_code, event_type)` 幂等，重复跑不会覆盖已有行。

## 用法

    service/.venv/bin/python tools/import_limit_up_from_snapshot.py --date 20261211 --dry-run
    service/.venv/bin/python tools/import_limit_up_from_snapshot.py --date 20261211
    # 指定阈值 / 关闭阈值
    ... --date 20261211 --min-seal-prob 0.5
    ... --date 20261211 --no-threshold
    # 旧口径：只写确实触过板的票（需要次日 daily_limit）
    service/.venv/bin/python tools/import_limit_up_from_snapshot.py --date 20261207 --touch-check
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

SERVICE_ROOT = Path(__file__).resolve().parents[1] / "service"
sys.path.insert(0, str(SERVICE_ROOT))

from app.audit.snapshot_import import (  # noqa: E402
    DEFAULT_MIN_SEAL_PROB,
    build_records,
    default_min_seal_prob,
    import_limit_up_log_from_snapshots,
)

DEFAULT_DB = os.getenv(
    "IMMUTABLE_DB",
    str(SERVICE_ROOT / "data" / "immutablev2.db"),
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", required=True, help="交易日 YYYYMMDD（事件发生日）")
    parser.add_argument("--db", default=DEFAULT_DB, help="immutable DB")
    parser.add_argument(
        "--touch-check",
        action="store_true",
        help="旧口径：只写次日 daily_limit 里 U/Z 的票，price 用涨停价（需要次日名单）",
    )
    parser.add_argument(
        "--min-seal-prob",
        type=float,
        default=None,
        help=f"seal_prob 阈值（默认 {DEFAULT_MIN_SEAL_PROB}，或 QSG_LIMIT_UP_LOG_MIN_SEAL_PROB）",
    )
    parser.add_argument(
        "--no-threshold", action="store_true", help="关闭阈值（全部快照行都导入）"
    )
    parser.add_argument("--dry-run", action="store_true", help="只打印，不写库")
    args = parser.parse_args()

    db_path = args.db
    if not Path(db_path).is_file():
        print(f"DB 不存在：{db_path}", file=sys.stderr)
        return 2

    threshold = None
    if not args.no_threshold:
        threshold = args.min_seal_prob if args.min_seal_prob is not None else default_min_seal_prob()

    # 表不存在时先建表（幂等）。
    from app.persistence.schema import init_immutable_db

    init_immutable_db(db_path)

    records, skipped = build_records(
        db_path,
        args.date,
        min_seal_prob=threshold,
        touch_check=args.touch_check,
    )
    print(
        f"日期 {args.date}：候选 {len(records)} 只，跳过 {len(skipped)} 只"
        + (f"（阈值 {threshold}）" if threshold is not None else "（无阈值）")
    )
    for row in skipped:
        print(f"  跳过 {row['ts_code']}: {row['reason']}")

    stats = import_limit_up_log_from_snapshots(
        db_path=db_path,
        trade_date=args.date,
        min_seal_prob=threshold,
        touch_check=args.touch_check,
        dry_run=args.dry_run,
    )

    for record in records:
        print(
            f"  {record['ts_code']} {record['name']:<8} "
            f"time={record['tick_time']} price={record['price']} "
            f"pct={record['pct_chg']} seal_prob={record['score']}"
        )
    if args.dry_run:
        print(f"dry-run：将写入 {stats['candidates']} 行")
    else:
        print(f"完成：写入 {stats['written']} 行，已存在 {stats['existing']} 行")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
