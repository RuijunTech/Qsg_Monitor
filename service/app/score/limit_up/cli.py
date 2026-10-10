"""涨停预测 —— 命令行入口。

    python -m limit_up.cli --input factors_20251009_20260630.csv --output preds.csv
    python -m limit_up.cli --show-contract

打包为 zipapp 后（dist/limit_up.pyz）：

    python limit_up.pyz --input factors.csv --output preds.csv
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Optional, Sequence

import pandas as pd

from .predict import get_model


def _read_table(path: str) -> pd.DataFrame:
    lower = path.lower()
    if lower.endswith(".parquet"):
        return pd.read_parquet(path)
    if lower.endswith(".csv"):
        return pd.read_csv(path, low_memory=False)
    raise ValueError("不支持的输入格式（仅 .csv / .parquet）：%s" % path)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="limit_up",
        description="涨停封板概率 + 次日涨幅分预测（原始因子表 -> 两列输出）")
    p.add_argument("--input", "-i", help="原始因子表（factors_*.csv schema）路径")
    p.add_argument("--output", "-o", help="预测结果写出路径（csv）")
    p.add_argument("--model-dir", default=None, help="打包件目录（含 manifest.json）")
    p.add_argument("--skip-invalid", action="store_true",
                   help="跳过因子不完整（含 NaN）的行，而不是报错")
    p.add_argument("--fold-probs", action="store_true",
                   help="额外输出 5 折各自的封板概率（诊断用）")
    p.add_argument("--show-contract", action="store_true",
                   help="打印模型的输入/输出契约与推荐阈值后退出")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    model = get_model(args.model_dir)

    if args.show_contract or not args.input:
        print(json.dumps(model.contract(), ensure_ascii=False, indent=2))
        if not args.input:
            return 0

    factors = _read_table(args.input)
    out, info = model.predict_with_info(
        factors, skip_invalid=args.skip_invalid, return_fold_probs=args.fold_probs)

    print("输入 %d 行，跳过 %d 行，预测 %d 行"
          % (info["n_input"], info["n_skipped"], info["n_predicted"]))
    head = out.head(20) if len(out) > 20 else out
    print(head.to_string(index=False))
    print("输出列：%s" % list(out.columns))
    if model.recommended_threshold is not None:
        print("推荐筛选阈值（覆盖率≈60%%）：prob_limit_close >= %.4f"
              % model.recommended_threshold)

    if args.output:
        out.to_csv(args.output, index=False)
        print("written: %s" % args.output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
