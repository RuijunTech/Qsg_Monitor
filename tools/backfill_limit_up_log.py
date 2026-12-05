#!/usr/bin/env python3
"""回填 `limit_up_first_log` 的 249 参数与模型分。

用途：全速回放时 `live_audit` 可能在因子段写入前就读事件，导致日志表里
`feature_count=0` / `seal_prob=NULL`。回放结束后因子段已冻结，用本工具按
`(trade_date, ts_code)` 补一次：从因子段取该票的行，按模型输入顺序生成 249
参数的大文本，并用 `limit_up_v3` 现算 seal_prob。

用法::

    service/.venv/bin/python tools/backfill_limit_up_log.py --date 20261204
    service/.venv/bin/python tools/backfill_limit_up_log.py --date 20261204 \
        --segment /dev/shm/qsg_factors_live_step1 \
        --model-dir service/models/limit_up_v3/v1/model
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import sys
from pathlib import Path

SERVICE_ROOT = Path(__file__).resolve().parents[1] / "service"
sys.path.insert(0, str(SERVICE_ROOT))

from app.models.pkl249 import load_model  # noqa: E402
from app.persistence.limit_up_log import TABLE  # noqa: E402
from app.runner.factor_snapshot import FactorSnapshot  # noqa: E402
from app.runner.pipeline import _group_by_symbol  # noqa: E402
from app.score.pkl249.feature_map import SPECS  # noqa: E402


def _num(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _features(row: dict) -> tuple[dict, int]:
    features: dict[str, float | None] = {}
    present = 0
    for spec in SPECS:
        value = None
        for key in spec.row_keys:
            if key in row:
                value = _num(row[key])
                break
        features[spec.row_key] = value
        if value is not None:
            present += 1
    return features, present


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", required=True, help="交易日 YYYYMMDD")
    parser.add_argument(
        "--segment", default="/dev/shm/qsg_factors_live_step1", help="因子段"
    )
    parser.add_argument(
        "--model-dir",
        default=str(SERVICE_ROOT / "models" / "limit_up_v3" / "v1" / "model"),
        help="limit_up_v3 bundle 目录",
    )
    parser.add_argument("--db", default=os.getenv("IMMUTABLE_DB", ""), help="immutable DB")
    parser.add_argument("--dry-run", action="store_true", help="只统计不写库")
    args = parser.parse_args()

    db_path = args.db or str(SERVICE_ROOT / "data" / "immutablev2.db")
    if not Path(db_path).is_file():
        print(f"DB 不存在：{db_path}", file=sys.stderr)
        return 2

    conn = sqlite3.connect(db_path, timeout=30)
    conn.execute("PRAGMA busy_timeout=30000")
    targets = conn.execute(
        f"SELECT ts_code FROM {TABLE} "
        "WHERE trade_date = ? AND (feature_count = 0 OR seal_prob IS NULL)",
        (args.date,),
    ).fetchall()
    if not targets:
        print("没有需要回填的行")
        conn.close()
        return 0

    snapshot = FactorSnapshot(args.segment)
    reading = snapshot.read()
    grouped = _group_by_symbol(reading)
    snapshot.close()
    model = load_model(args.model_dir)
    model_version = Path(args.model_dir).parent.name or ""

    filled = no_row = no_score = 0
    for (ts_code,) in targets:
        row = grouped.get(ts_code)
        if not row:
            no_row += 1
            print(f"  {ts_code}: 因子段没有该票，跳过")
            continue
        features, present = _features(row)
        try:
            payload = json.dumps(
                features, ensure_ascii=False, allow_nan=False, separators=(",", ":")
            )
        except (TypeError, ValueError) as exc:
            print(f"  {ts_code}: 参数序列化失败 {exc}", file=sys.stderr)
            continue
        score = None
        try:
            for item in model.predict([row], int(args.date)):
                if str(item.get("ts_code") or "") == ts_code:
                    score = _num(item.get("seal_prob"))
                    break
        except Exception as exc:  # noqa: BLE001
            print(f"  {ts_code}: 模型出分失败 {exc}", file=sys.stderr)
        if score is None:
            no_score += 1
        if not args.dry_run:
            conn.execute(
                f"UPDATE {TABLE} SET feature_ts_event_ns = ?, feature_count = ?, "
                " feature_missing = ?, features_text = ?, seal_prob = ?, "
                " model_version = COALESCE(NULLIF(model_version, ''), ?) "
                "WHERE trade_date = ? AND ts_code = ?",
                (
                    int(row.get("ts_event") or 0) or None,
                    present,
                    len(SPECS) - present,
                    payload,
                    score,
                    model_version,
                    args.date,
                    ts_code,
                ),
            )
        filled += 1
        print(f"  {ts_code}: features={present}/{len(SPECS)} score={score}")

    if not args.dry_run:
        conn.commit()
    conn.close()
    print(
        f"完成：候选 {len(targets)}，回填 {filled}，因子段无行 {no_row}，无分 {no_score}"
        + ("（dry-run）" if args.dry_run else "")
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
