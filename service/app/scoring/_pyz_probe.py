"""`.pyz` 校验探针（P2-05）：由 supervisor 以一次性子进程运行。

**不要在 FastAPI 进程里 import 这个模块的逻辑**。它会把 `expanded/` 加入
`sys.path` 并导入不可信算法包，因此必须隔离在独立解释器里（决策 D7）。

输出：最后一行 JSON（父进程只解析最后一行，前面的 print 来自被测包）。
退出码：0 校验通过；1 校验失败；2 探针自身参数错误。
"""

from __future__ import annotations

import argparse
import importlib
import json
import sys
import traceback


def _emit(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--expanded", required=True)
    parser.add_argument("--entry", default="limit_up:load_model")
    parser.add_argument("--model-path", default="model")
    parser.add_argument("--columns", default="[]", help="JSON 数组：输入 DataFrame 列名")
    parser.add_argument("--rows", type=int, default=2)
    parser.add_argument("--skip-invalid", action="store_true", default=True)
    args = parser.parse_args(argv)

    errors: list[str] = []
    result: dict = {
        "ok": False,
        "entry": args.entry,
        "expanded": args.expanded,
        "contract": None,
        "output_rows": 0,
        "output_columns": [],
        "errors": errors,
    }

    try:
        columns = json.loads(args.columns)
    except json.JSONDecodeError:
        _emit({**result, "errors": ["--columns 不是合法 JSON"]})
        return 2

    sys.path.insert(0, args.expanded)
    module_name, _, attr = args.entry.partition(":")
    if not module_name or not attr:
        errors.append(f"入口格式应为 module:attr，实际 {args.entry!r}")
        _emit(result)
        return 1

    try:
        module = importlib.import_module(module_name)
    except Exception as exc:
        errors.append(f"导入 {module_name} 失败：{type(exc).__name__}: {exc}")
        result["traceback"] = traceback.format_exc(limit=5)
        _emit(result)
        return 1

    factory = getattr(module, attr, None)
    if factory is None or not callable(factory):
        errors.append(f"{module_name} 缺少可调用入口 {attr}")
        _emit(result)
        return 1

    try:
        model = factory(args.model_path)
    except Exception as exc:
        errors.append(f"{args.entry}({args.model_path!r}) 失败：{type(exc).__name__}: {exc}")
        result["traceback"] = traceback.format_exc(limit=5)
        _emit(result)
        return 1

    contract_getter = getattr(model, "contract", None)
    if callable(contract_getter):
        try:
            contract = contract_getter()
            if isinstance(contract, dict):
                result["contract"] = contract
                for key, expected in (
                    ("input_schema_version", 4),
                    ("output_schema_version", 1),
                ):
                    actual = contract.get(key)
                    if actual is not None and actual != expected:
                        errors.append(f"contract.{key}={actual}，要求 {expected}")
                # 真实模型声明 77 个工程特征；其中 12 个 x_* 交叉特征由算法
                # 内部构造，探针应传其余原始因子列，而不是硬编码的 8 个信号名。
                input_spec = contract.get("input")
                features = (
                    input_spec.get("feature_names")
                    if isinstance(input_spec, dict)
                    else None
                )
                if isinstance(features, list):
                    raw = [
                        str(name)
                        for name in features
                        if not str(name).startswith("x_")
                    ]
                    if raw:
                        columns = raw
        except Exception as exc:
            errors.append(f"contract() 失败：{type(exc).__name__}: {exc}")

    if not hasattr(model, "predict"):
        errors.append("模型缺少 predict()")
        _emit(result)
        return 1

    try:
        import pandas as pd

        frame = pd.DataFrame({name: [0.0] * args.rows for name in columns})
        output = model.predict(frame, skip_invalid=args.skip_invalid)
    except Exception as exc:
        errors.append(f"predict() 失败：{type(exc).__name__}: {exc}")
        result["traceback"] = traceback.format_exc(limit=5)
        _emit(result)
        return 1

    try:
        out_columns = [str(c) for c in getattr(output, "columns", [])]
        out_rows = int(len(output))
    except Exception as exc:
        errors.append(f"predict() 返回值不可解析：{exc}")
        _emit(result)
        return 1

    result["output_columns"] = out_columns
    result["output_rows"] = out_rows
    if out_rows <= 0:
        errors.append("predict() 输出为空（0 行）")
    if not out_columns:
        errors.append("predict() 输出没有列")

    result["ok"] = not errors
    result["errors"] = errors
    _emit(result)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
