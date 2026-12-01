#!/usr/bin/env python3
"""249 列特征取证工具：从**真因子段**读 11 支 `.so` 的字段，打印/统计/出分。

用于回答"哪一列全是 NaN / 哪支信号没加载 / 分数怎么算出来的"。与线上打分走同一套
组装代码（`app.score.pkl249`），所以它打出来的是什么，Runner 喂给模型的就是什么。

> 249 列与 84 列（`tools/pkl84_dump.py`）的区别：**没有日线因子、没有除数、没有
> 截面缩尾**，所以这个工具不需要 `--date` 之外的数据文件，也不需要日线块。

用法::

    # 单票 249 列明细
    service/.venv/bin/python tools/pkl249_dump.py --symbol 600000.SH

    # 全段覆盖率报表（每列非空数 / 缺失数；整列全空会标出来）
    service/.venv/bin/python tools/pkl249_dump.py --report

    # 指定段（默认 /dev/shm/qsg_factors_249，落空则试 qsg_factors_live_step1）
    service/.venv/bin/python tools/pkl249_dump.py --segment /dev/shm/qsg_factors_x --report

    # 顺带出分
    service/.venv/bin/python tools/pkl249_dump.py --symbol 600000.SH --predict

退出码：段不可用 → 2；正常 → 0。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

SERVICE_ROOT = Path(__file__).resolve().parents[1] / "service"
sys.path.insert(0, str(SERVICE_ROOT))

from app.runner.factor_snapshot import FactorSnapshot, FactorSnapshotError  # noqa: E402
from app.runner.pipeline import _group_by_symbol  # noqa: E402
from app.score.pkl249 import (  # noqa: E402
    FEATURE_NAMES,
    SIGNAL_FIELDS,
    SPECS,
    missing_columns,
    missing_signals,
    resolve,
)

DEFAULT_SEGMENTS = ("/dev/shm/qsg_factors_249", "/dev/shm/qsg_factors_live_step1")
DEFAULT_BUNDLE = SERVICE_ROOT / "models" / "limit_up_v3" / "v1" / "model"


def _pick_segment(explicit: str | None) -> str:
    if explicit:
        return explicit
    for candidate in DEFAULT_SEGMENTS:
        if Path(candidate).is_file():
            return candidate
    raise SystemExit(f"找不到因子段（试过 {DEFAULT_SEGMENTS}）；用 --segment 指定")


def _load_rows(segment: str) -> tuple[list[dict], bool]:
    try:
        with FactorSnapshot(segment) as snapshot:
            reading = snapshot.read()
    except FactorSnapshotError as exc:
        raise SystemExit(f"因子段不可用：{exc}") from exc
    grouped = _group_by_symbol(reading)
    rows = [grouped[code] for code in sorted(grouped)]
    return rows, reading.stable


def _fmt(value: float) -> str:
    if value != value:
        return "NaN"
    if value == int(value) and abs(value) < 1e15:
        return f"{int(value)}"
    return f"{value:.6g}"


def _cmd_symbol(rows: list[dict], symbol: str) -> int:
    target = [r for r in rows if str(r.get("ts_code", "")).upper() == symbol.upper()]
    if not target:
        print(f"段内没有 {symbol}（共 {len(rows)} 只）", file=sys.stderr)
        return 2
    row = target[0]
    print(f"symbol={symbol}  段内 {len(rows)} 只")
    print(f"{'idx':>3}  {'huaxin':<12} {'信号':<22} {'字段':<44} {'值':>14}")
    print("-" * 104)
    missing = 0
    for index, (spec, feature) in enumerate(zip(SPECS, FEATURE_NAMES)):
        value = resolve(spec, row)
        if value != value:
            missing += 1
        present = "取到" if spec.row_key in row else "段内无此键"
        print(
            f"{index:>3}  {feature:<12} {spec.signal:<22} {spec.name:<44} "
            f"{_fmt(value):>14}  {present}"
        )
    print("-" * 104)
    print(f"缺失 {missing} / {len(SPECS)}")
    return 0


def _cmd_report(rows: list[dict]) -> int:
    if not rows:
        print("段内没有任何 symbol", file=sys.stderr)
        return 2
    print(f"段内 symbol {len(rows)} 只")
    print(f"{'idx':>3}  {'信号':<22} {'字段':<44} {'非空':>6} {'缺失':>6} {'最小':>12} {'最大':>12}")
    print("-" * 118)
    for index, spec in enumerate(SPECS):
        values = [resolve(spec, row) for row in rows]
        finite = [v for v in values if v == v]
        lo = f"{min(finite):.6g}" if finite else "-"
        hi = f"{max(finite):.6g}" if finite else "-"
        flag = "  ← 整列全空" if not finite else ""
        print(
            f"{index:>3}  {spec.signal:<22} {spec.name:<44} {len(finite):>6} "
            f"{len(values) - len(finite):>6} {lo:>12} {hi:>12}{flag}"
        )
    print("-" * 118)
    empties = missing_columns(rows)
    if empties:
        print(f"整批都取不到的列（{len(empties)}）：{empties}")
    else:
        print(f"{len(SPECS)} 列都有值")
    absent = missing_signals(rows)
    if absent:
        print(f"整段没有任何字段的信号（{len(absent)}）：{absent}")
    print("信号覆盖：" + ", ".join(f"{s}={len(f)}列" for s, f in SIGNAL_FIELDS.items()))
    return 0


def _cmd_predict(rows: list[dict], bundle: str) -> int:
    from app.models.pkl249 import load_model

    model = load_model(bundle)
    out = model.predict(rows, trade_date=0)
    scored = sorted(out, key=lambda item: item.get("seal_prob") or 0.0, reverse=True)
    print(f"出分 {len(scored)} / {len(rows)} 只；Top 10：")
    for item in scored[:10]:
        print(f"  {item['ts_code']:<12} seal_prob={item.get('seal_prob'):.6f}")
    probs = sorted(item["seal_prob"] for item in scored)
    if probs:
        n = len(probs)
        print(
            f"分位：p10={probs[int(n * 0.1)]:.4f} p50={probs[n // 2]:.4f} "
            f"p90={probs[int(n * 0.9)]:.4f} min={probs[0]:.4f} max={probs[-1]:.4f}"
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="249 列特征取证")
    parser.add_argument("--segment", default=None, help="因子段 flink 路径")
    parser.add_argument("--symbol", default=None, help="单票明细（600000.SH）")
    parser.add_argument("--report", action="store_true", help="全段覆盖率报表")
    parser.add_argument("--predict", action="store_true", help="顺带用 pkl 出分")
    parser.add_argument("--bundle", default=str(DEFAULT_BUNDLE), help="模型 bundle 目录")
    args = parser.parse_args(argv)

    segment = _pick_segment(args.segment)
    rows, stable = _load_rows(segment)
    print(f"段={segment}  symbol={len(rows)}  快照稳定={'是' if stable else '否（写入中）'}")
    if args.symbol:
        code = _cmd_symbol(rows, args.symbol)
        if code:
            return code
    if args.report or not args.symbol:
        _cmd_report(rows)
    if args.predict:
        _cmd_predict(rows, args.bundle)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
