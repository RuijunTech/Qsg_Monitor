#!/usr/bin/env python3
"""喂值给 pkl 模型，打印概率（service 目录下运行）。

用法::

    # 打印模型需要的 84 个特征名与顺序
    .venv/bin/python scripts/pkl_predict.py --model ../pkl/limit_up_b0_clf.pkl --features

    # 按位置传 84 个值（顺序 = --features 输出）
    .venv/bin/python scripts/pkl_predict.py --model ../pkl/limit_up_b0_clf.pkl \
        --values 0.1,0.2,0.3   # 个数必须等于特征数

    # 按名字传（缺的键按 NaN）
    .venv/bin/python scripts/pkl_predict.py --model ../pkl/limit_up_b0_clf.pkl \
        --json '{"huaxin_v1_0": 0.1, "huaxin_v1_1": -0.2}'

    # 从 stdin 读 JSON（对象=单行，数组=多行）
    echo '{"huaxin_v1_0": 0.1}' | .venv/bin/python scripts/pkl_predict.py \
        --model ../pkl/limit_up_b0_clf.pkl --stdin

    # 要原始分（ranking 模型）而不是 sigmoid
    .venv/bin/python scripts/pkl_predict.py --model ../pkl/limit_up_b0_rank.pkl \
        --json '{...}' --raw
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

SERVICE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SERVICE_DIR))

from app.models.pkl_booster import PklBoosterError, load_model  # noqa: E402


def _fail(msg: str) -> "NoReturn":  # type: ignore[name-defined]
    print(f"错误：{msg}", file=sys.stderr)
    raise SystemExit(1)


def _parse_rows(args: argparse.Namespace) -> list:
    if args.stdin:
        try:
            payload = json.load(sys.stdin)
        except ValueError as exc:
            _fail(f"stdin 不是合法 JSON：{exc}")
        return payload if isinstance(payload, list) else [payload]
    if args.json:
        try:
            payload = json.loads(args.json)
        except ValueError as exc:
            _fail(f"--json 不是合法 JSON：{exc}")
        return payload if isinstance(payload, list) else [payload]
    if args.values:
        try:
            return [[float(part) for part in args.values.split(",") if part.strip()]]
        except ValueError as exc:
            _fail(f"--values 含非数字：{exc}")
    _fail("需要 --values / --json / --stdin 之一（或用 --features 只看特征名）")
    raise AssertionError


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="裸 LightGBM pkl 概率推理")
    parser.add_argument("--model", required=True, help="*.pkl 或含 model.pkl 的目录")
    parser.add_argument("--output-name", default="prob", help="输出字段名（默认 prob）")
    parser.add_argument("--raw", action="store_true", help="返回原始分（不套 sigmoid）")
    parser.add_argument("--features", action="store_true", help="只打印特征名/数量后退出")
    parser.add_argument("--values", default=None, help="逗号分隔的数值（按特征顺序）")
    parser.add_argument("--json", default=None, help="JSON 对象 {特征名: 值} 或数组")
    parser.add_argument("--stdin", action="store_true", help="从 stdin 读 JSON")
    args = parser.parse_args(argv)

    try:
        model = load_model(args.model, output_name=args.output_name,
                           transform="raw" if args.raw else "auto")
    except PklBoosterError as exc:
        _fail(str(exc))

    if args.features:
        print(json.dumps({
            "model": str(args.model),
            "objective": model.objective,
            "transform": model.transform,
            "count": len(model.features),
            "features": model.features,
        }, ensure_ascii=False, indent=2))
        return 0

    rows = _parse_rows(args)
    try:
        results = model.predict(rows, trade_date=0)
    except PklBoosterError as exc:
        _fail(str(exc))
    print(json.dumps({
        "model": str(args.model),
        "objective": model.objective,
        "transform": model.transform,
        "results": results,
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
