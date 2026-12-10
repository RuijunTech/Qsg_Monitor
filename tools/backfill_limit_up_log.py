#!/usr/bin/env python3
"""按**收盘快照**回填 `limit_up_first_log`（首次触板 / 首次炸板）的 249 参数与模型分。

盘中 `live_audit` 只写事件元数据（触板/炸板那一刻的 tick），249 参数与分数在
**收盘后**用冻结的因子段统一填充——同一口径也由 `close_main` 阶段 1.5 自动执行
（``app.audit.close_fill``）。本工具是同一实现的手动入口，用于：

- 收盘流程失败/漏跑后的补救；
- 只想在某个历史日期上重跑一次填充（需要该日的收盘因子段）。

用法::

    service/.venv/bin/python tools/backfill_limit_up_log.py --date 20261204
    service/.venv/bin/python tools/backfill_limit_up_log.py --date 20261204 \
        --segment /dev/shm/qsg_factors_close.flink \
        --model-dir service/models/limit_up_v3/v1/model

注意：填的是**收盘快照**，不是触板时刻的值；事件时刻看行内 ``tick_time``/``tick_ns``，
本次评估时刻看 ``eval_at``、口径看 ``eval_mode``（``close``）。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

SERVICE_ROOT = Path(__file__).resolve().parents[1] / "service"
sys.path.insert(0, str(SERVICE_ROOT))

from app.audit.close_fill import (  # noqa: E402
    DEFAULT_MODEL_ID,
    DEFAULT_SEGMENT,
    fill_limit_up_log_from_snapshot,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", required=True, help="交易日 YYYYMMDD")
    parser.add_argument(
        "--segment", default=os.getenv("QSG_CLOSE_FACTOR_SEGMENT", DEFAULT_SEGMENT),
        help="收盘因子段（flink 或段文件）",
    )
    parser.add_argument(
        "--model-dir",
        default=str(SERVICE_ROOT / "models" / DEFAULT_MODEL_ID / "v1" / "model"),
        help="limit_up_v3 bundle 目录",
    )
    parser.add_argument(
        "--model-id", default=DEFAULT_MODEL_ID, help="模型 id（写库用）"
    )
    parser.add_argument("--db", default=os.getenv("IMMUTABLE_DB", ""), help="immutable DB")
    parser.add_argument("--dry-run", action="store_true", help="只统计不写库")
    args = parser.parse_args()

    db_path = args.db or str(SERVICE_ROOT / "data" / "immutablev2.db")
    if not Path(db_path).is_file():
        print(f"库不存在：{db_path}", file=sys.stderr)
        return 2
    if not Path(args.model_dir).is_dir():
        print(f"模型目录不存在：{args.model_dir}", file=sys.stderr)
        return 2

    stats = fill_limit_up_log_from_snapshot(
        db_path=db_path,
        trade_date=args.date,
        segment=args.segment,
        model_dir=args.model_dir,
        model_id=args.model_id,
        dry_run=args.dry_run,
    )
    print(
        "完成："
        f"表内 {stats['codes']} 票，段内命中 {stats['filled']}，"
        f"段内无行 {stats['no_row']}，未出分 {stats['no_score']}，"
        f"更新行 {stats['updated']}，未命中 {stats['missing']}"
        + ("（dry-run）" if args.dry_run else "")
    )
    if stats["missing"]:
        print(
            "提示：有票未命中（事件行还没落库），可稍后重跑本工具。",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
