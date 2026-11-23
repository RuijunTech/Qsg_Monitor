"""维护 ``stock_last_limit``（最近实际交易日是否涨停）。

用法（在 service 目录下）：

    # 首次/按指定日期重建（会清空该表后重写）
    .venv/bin/python -m scripts.build_limit_state --date 20261109 --rebuild

    # 增量维护到指定日期（已有状态时逐日补跑）
    .venv/bin/python -m scripts.build_limit_state --date 20261110

    # 指定库路径
    .venv/bin/python -m scripts.build_limit_state --date 20261109 \
        --db /path/to/immutable.db --rebuild

数据口径见 ``app/market/limit_state.py``。
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from app.market import limit_state


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="维护 stock_last_limit：最近实际交易日是否涨停（跳过停牌）"
    )
    parser.add_argument(
        "--date",
        required=True,
        help="目标日期 YYYYMMDD；状态维护到该日（含）",
    )
    parser.add_argument(
        "--db",
        default=os.getenv("IMMUTABLE_DB", limit_state.DEFAULT_DB_PATH),
        help="immutable.db 路径（默认 IMMUTABLE_DB）",
    )
    parser.add_argument(
        "--lookback-days",
        type=int,
        default=limit_state.DEFAULT_LOOKBACK_DAYS,
        help=f"初始化回看交易日数（默认 {limit_state.DEFAULT_LOOKBACK_DAYS}）",
    )
    parser.add_argument(
        "--rebuild",
        action="store_true",
        help="强制全量重建（清空 stock_last_limit 后重写）",
    )
    parser.add_argument(
        "--show",
        nargs="*",
        default=[],
        help="额外打印指定股票状态，如 --show 002623.SZ 000520.SZ",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        stats = limit_state.maintain_as_of(
            args.date, args.db, args.lookback_days, rebuild=args.rebuild
        )
    except Exception as exc:  # noqa: BLE001
        print(f"❌ 维护失败: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(stats, ensure_ascii=False, indent=2))
    print(json.dumps(limit_state.summary(args.db), ensure_ascii=False, indent=2))
    for code in args.show:
        print(json.dumps(limit_state.load_state(code, args.db), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
