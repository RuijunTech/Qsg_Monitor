#!/usr/bin/env python
"""P6-01 双跑对照日报：比较 `strategy_score` 中不同 release 的分数。

用法：
  python service/scripts/scoring_dual_run_report.py \
    --db /nas/qsg_monitor/state/immutable.db \
    --date 20261018 --release-a OLD --release-b NEW

输出 JSON：compared / consistent / missing_* / diff 明细（最多 20 条）。
只有两边都带 `release_id` 的行可比较；旧链路行 release_id 为空时按整表最新值取。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

SCORE_TOL = 0.01
SEAL_TOL = 0.02


def _rows(
    conn: sqlite3.Connection,
    date: str,
    release_id: str | None,
    strategy_id: str | None,
) -> dict[tuple[str, str], tuple[float, float]]:
    sql = (
        "SELECT trade_date, ts_code, score, seal_prob FROM strategy_score "
        "WHERE trade_date = ?"
    )
    params: list[object] = [date]
    if release_id:
        sql += " AND release_id = ?"
        params.append(release_id)
    if strategy_id:
        sql += " AND strategy_id = ?"
        params.append(strategy_id)
    result = {}
    for trade_date, ts_code, score, seal_prob in conn.execute(sql, params):
        if score is None:
            continue
        result[(trade_date, ts_code)] = (float(score), float(seal_prob or 0.0))
    return result


def build_report(
    db: str,
    date: str,
    release_a: str | None,
    release_b: str | None,
    strategy_a: str | None = None,
    strategy_b: str | None = None,
) -> dict:
    conn = sqlite3.connect(f"file:{Path(db)}?mode=ro", uri=True)
    try:
        old = _rows(conn, date, release_a, strategy_a)
        new = _rows(conn, date, release_b, strategy_b)
    finally:
        conn.close()
    common = sorted(set(old) & set(new))
    consistent = 0
    diffs = []
    for key in common:
        score_old, seal_old = old[key]
        score_new, seal_new = new[key]
        if abs(score_new - score_old) <= SCORE_TOL and abs(seal_new - seal_old) <= SEAL_TOL:
            consistent += 1
        elif len(diffs) < 20:
            diffs.append(
                {
                    "trade_date": key[0],
                    "ts_code": key[1],
                    "score_old": score_old,
                    "score_new": score_new,
                    "seal_old": seal_old,
                    "seal_new": seal_new,
                }
            )
    compared = len(common)
    return {
        "trade_date": date,
        "release_a": release_a,
        "release_b": release_b,
        "strategy_a": strategy_a,
        "strategy_b": strategy_b,
        "compared": compared,
        "consistent": consistent,
        "consistency": (consistent / compared) if compared else None,
        "missing_new": len(set(old) - set(new)),
        "missing_old": len(set(new) - set(old)),
        "diff": diffs,
        "alert": compared > 0 and consistent / compared < 0.98,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="scoring_dual_run_report")
    parser.add_argument("--db", required=True)
    parser.add_argument("--date", required=True, help="trade_date，如 20261018")
    parser.add_argument("--release-a", default=None, help="旧 release_id（省略=不带 release 过滤）")
    parser.add_argument("--release-b", default=None, help="新 release_id")
    parser.add_argument("--strategy-a", default=None, help="旧 strategy_id（双跑建议 limit_up）")
    parser.add_argument("--strategy-b", default=None, help="新 strategy_id（双跑建议 limit_up_runner）")
    args = parser.parse_args(argv)
    report = build_report(
        args.db,
        args.date,
        args.release_a,
        args.release_b,
        args.strategy_a,
        args.strategy_b,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
