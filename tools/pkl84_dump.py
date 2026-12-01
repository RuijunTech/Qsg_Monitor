#!/usr/bin/env python3
"""84 列特征取证工具：从**真因子段**读 71 列 + 从 `data/` 算 13 列，打印/统计。

用于回答"哪一列错位了 / 哪一列全空"。与线上打分走同一套组装代码
（`app.score.pkl84`），所以它打出来的是什么，Runner 喂给模型的就是什么。

用法::

    # 单票 84 列明细
    service/.venv/bin/python tools/pkl84_dump.py --date 20261124 --symbol 600000.SH

    # 全段覆盖率报表（每列非空数 / 缺失数，用于发现"整列全空"）
    service/.venv/bin/python tools/pkl84_dump.py --date 20261124 --report

    # 指定段（默认自动找 /dev/shm/qsg_factors_step1）
    service/.venv/bin/python tools/pkl84_dump.py --segment /dev/shm/qsg_factors_v2 --date ... --report

    # 顺带出分（需要 pkl 与 bundle）
    service/.venv/bin/python tools/pkl84_dump.py --date 20261124 --symbol 600000.SH --predict

退出码：段不可用 / 数据文件缺失 → 2；正常 → 0。
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

SERVICE_ROOT = Path(__file__).resolve().parents[1] / "service"
sys.path.insert(0, str(SERVICE_ROOT))

from app.runner.factor_snapshot import FactorSnapshot, FactorSnapshotError  # noqa: E402
from app.runner.pipeline import _group_by_symbol  # noqa: E402
from app.score.pkl84 import (  # noqa: E402
    FEATURE_NAMES,
    SPECS,
    DailyBlockError,
    build_block,
    missing_columns,
    resolve,
    to_qlib_code,
)

DEFAULT_SEGMENT = "/dev/shm/qsg_factors_step1"


def _load_rows(segment: str) -> list[dict]:
    """读因子段 → Runner 同款 `rows`（`pipeline._group_by_symbol`）。"""
    try:
        with FactorSnapshot(segment) as snapshot:
            reading = snapshot.read()
    except FactorSnapshotError as exc:
        raise SystemExit(f"因子段不可用：{exc}") from exc
    if not reading.stable:
        print("警告：快照不稳定（段正在被写入），数值可能跨越两个时点", file=sys.stderr)
    grouped = _group_by_symbol(reading)
    return [grouped[code] for code in sorted(grouped)]


def _fmt(value: float) -> str:
    if value != value:
        return "NaN"
    if value == int(value) and abs(value) < 1e15:
        return f"{int(value)}"
    return f"{value:.6g}"


def _cmd_symbol(rows: list[dict], daily: dict, symbol: str) -> int:
    target = [r for r in rows if str(r.get("ts_code", "")).upper() == symbol.upper()]
    if not target:
        print(f"段内没有 {symbol}（共 {len(rows)} 只）", file=sys.stderr)
        return 2
    row = target[0]
    qlib = to_qlib_code(symbol)
    symbol_daily = daily.get(qlib) or {}

    print(f"symbol={symbol}  qlib={qlib}  日线块命中={'是' if symbol_daily else '否'}")
    print(f"{'idx':>3}  {'huaxin':<12} {'列名':<38} {'来源':<5} {'值':>14}  备注")
    print("-" * 100)
    missing = 0
    for index, (spec, feature) in enumerate(zip(SPECS, FEATURE_NAMES)):
        value = resolve(spec, row, symbol_daily)
        if value != value:
            missing += 1
        note = ""
        if spec.source == "shm":
            present = [k for k in spec.row_keys if k in row]
            note = "取:" + present[0].split(".", 1)[1] if present else "段内无此键"
            if spec.divisor:  # 该列 = 分子 ÷ 日线分母
                numerator = row.get(present[0]) if present else None
                denominator = symbol_daily.get(spec.divisor)
                note += f"  分子={numerator} ÷ {spec.divisor}={denominator}"
        elif not symbol_daily:
            note = "日线块无此票"
        print(f"{index:>3}  {feature:<12} {spec.name:<38} {spec.source:<5} "
              f"{_fmt(value):>14}  {note}")
    print("-" * 100)
    print(f"缺失 {missing} / {len(SPECS)}")
    return 0


def _cmd_report(rows: list[dict], daily: dict, trade_date: str) -> int:
    if not rows:
        print("段内没有任何 symbol", file=sys.stderr)
        return 2
    print(f"交易日 {trade_date}  段内 symbol {len(rows)} 只  日线块 {len(daily)} 只")
    print(f"{'idx':>3}  {'列名':<38} {'来源':<5} {'非空':>6} {'缺失':>6} {'最小':>12} {'最大':>12}")
    print("-" * 100)
    for index, spec in enumerate(SPECS):
        values = [resolve(spec, row, daily.get(to_qlib_code(row.get("ts_code"))))
                  for row in rows]
        finite = [v for v in values if v == v]
        missing = len(values) - len(finite)
        lo = f"{min(finite):.6g}" if finite else "-"
        hi = f"{max(finite):.6g}" if finite else "-"
        flag = "  ← 整列全空" if not finite else ""
        print(f"{index:>3}  {spec.name:<38} {spec.source:<5} {len(finite):>6} "
              f"{missing:>6} {lo:>12} {hi:>12}{flag}")
    print("-" * 100)
    empties = missing_columns(rows, trade_date)
    if empties:
        print(f"整批都取不到的列（{len(empties)}）：{empties}")
    else:
        print("84 列都有值")
    return 0


def _cmd_predict(rows: list[dict], trade_date: str, bundle: str | None) -> int:
    from app.models.pkl_v2 import load_model

    model = load_model(bundle)
    out = model.predict(rows, trade_date=trade_date)
    scored = sorted(out, key=lambda item: item.get("seal_prob") or 0.0, reverse=True)
    print(f"出分 {len(scored)} / {len(rows)} 只；Top 10：")
    for item in scored[:10]:
        print(f"  {item['ts_code']:<12} seal_prob={item.get('seal_prob'):.6f} "
              f"score={item.get('score'):.2f}")
    probs = [item["seal_prob"] for item in scored if item.get("seal_prob") is not None]
    if probs:
        probs.sort()
        n = len(probs)
        print(f"分位：p10={probs[int(n*0.1)]:.4f} p50={probs[n//2]:.4f} "
              f"p90={probs[int(n*0.9)]:.4f} min={probs[0]:.4f} max={probs[-1]:.4f}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--segment", default=DEFAULT_SEGMENT, help="因子段/flink 路径")
    parser.add_argument("--date", required=True, help="交易日 YYYYMMDD")
    parser.add_argument("--symbol", help="单票明细（Tushare 形式 600000.SH）")
    parser.add_argument("--report", action="store_true", help="全段 84 列覆盖率报表")
    parser.add_argument("--predict", action="store_true", help="顺带用 pkl 出分")
    parser.add_argument("--bundle", default=None, help="模型 bundle 目录（含 model/）")
    parser.add_argument("--json", action="store_true", help="单票明细以 JSON 输出")
    args = parser.parse_args(argv)

    rows = _load_rows(args.segment)
    try:
        daily = build_block(args.date)
    except (DailyBlockError, FileNotFoundError, ValueError) as exc:
        print(f"日线块不可用：{exc}", file=sys.stderr)
        return 2

    if args.symbol:
        if args.json:
            target = [r for r in rows if str(r.get("ts_code", "")).upper()
                      == args.symbol.upper()]
            if not target:
                print(json.dumps({"error": f"段内没有 {args.symbol}"}, ensure_ascii=False))
                return 2
            qlib = to_qlib_code(args.symbol)
            symbol_daily = daily.get(qlib) or {}
            payload = {
                "symbol": args.symbol,
                "date": args.date,
                "features": {
                    feature: resolve(spec, target[0], symbol_daily)
                    for spec, feature in zip(SPECS, FEATURE_NAMES)
                },
            }
            print(json.dumps(payload, ensure_ascii=False, indent=2, default=float))
        else:
            code = _cmd_symbol(rows, daily, args.symbol)
            if code:
                return code
    if args.report:
        _cmd_report(rows, daily, args.date)
    if args.predict:
        return _cmd_predict(rows, args.date, args.bundle)
    if not (args.symbol or args.report or args.predict):
        parser.error("至少给一个 --symbol / --report / --predict")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
