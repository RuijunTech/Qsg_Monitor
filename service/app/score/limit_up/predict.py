"""涨停预测 —— 对外高层推理 API。

用法：

    import limit_up

    # 原始因子表（factors_*.csv 的 schema，或直接给 csv 路径）
    out = limit_up.predict("factors_20251009_20260630.csv")
    # out 含 date/symbol（若输入有）+ prob_limit_close + next_open_to_limit_gain
    #        + next_open_to_limit_rank（每日截面排名分）

    # 或显式指定打包件目录
    model = limit_up.load_model("model")
    out = model.predict(factors_df, skip_invalid=True)

打包件目录（含 manifest.json 与原生模型）默认按以下顺序解析：
1. 环境变量 `LIMIT_UP_MODEL_DIR`；
2. 与本包同级的 `model/` 目录（发布件布局）；
3. 仓库内 `models/limit_up_xgb/`（开发布局）。
"""

from __future__ import annotations

import os
from typing import Optional, Union

import pandas as pd

from .model import LimitUpModel, load_model
from .preprocess import load_factors

ModelDir = Optional[str]
FactorsLike = Union[pd.DataFrame, str, os.PathLike]


def default_model_dir() -> str:
    """解析默认打包件目录。"""
    env = os.environ.get("LIMIT_UP_MODEL_DIR")
    if env:
        return env
    here = os.path.dirname(os.path.abspath(__file__))
    sibling = os.path.join(os.path.dirname(here), "model")
    if os.path.exists(os.path.join(sibling, "manifest.json")):
        return sibling
    dev = os.path.abspath(os.path.join(here, "..", "..", "models", "limit_up_xgb"))
    if os.path.exists(os.path.join(dev, "manifest.json")):
        return dev
    raise FileNotFoundError(
        "找不到打包件：请设置 LIMIT_UP_MODEL_DIR，或把 model/ 放在包同级目录。")


_MODEL_CACHE = {}


def get_model(model_dir: ModelDir = None) -> LimitUpModel:
    """加载（并缓存）模型。"""
    model_dir = os.path.abspath(model_dir or default_model_dir())
    if model_dir not in _MODEL_CACHE:
        _MODEL_CACHE[model_dir] = load_model(model_dir)
    return _MODEL_CACHE[model_dir]


def _as_factors(factors: FactorsLike) -> pd.DataFrame:
    if isinstance(factors, pd.DataFrame):
        return factors
    return load_factors(os.fspath(factors))


def predict(factors: FactorsLike, model_dir: ModelDir = None,
            skip_invalid: bool = False) -> pd.DataFrame:
    """对原始因子表做预测。

    `factors` 可以是 DataFrame，也可以是 csv/parquet? 这里支持 csv 路径（及含
    factors_*.csv 的目录）。返回含 `prob_limit_close`、`next_open_to_limit_gain`
    与 `next_open_to_limit_rank`（每日截面排名分）三列的 DataFrame（若输入带 date/symbol
    则前置回填）。
    """
    model = get_model(model_dir)
    return model.predict(_as_factors(factors), skip_invalid=skip_invalid)


def predict_file(path: str, out_path: Optional[str] = None, model_dir: ModelDir = None,
                 skip_invalid: bool = False) -> pd.DataFrame:
    """读取因子表文件并预测，可选写出 CSV。"""
    out = predict(path, model_dir=model_dir, skip_invalid=skip_invalid)
    if out_path:
        out.to_csv(out_path, index=False)
    return out
