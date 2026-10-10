"""limit_up —— 涨停封板概率 / 次日涨幅分预测（可复用推理库）。

对外 API：

    import limit_up
    out = limit_up.predict("factors_20251009_20260630.csv", skip_invalid=True)
    model = limit_up.load_model("model")
    model.contract()

输出三列：`prob_limit_close`（[0,1] 封板概率）、`next_open_to_limit_gain`（[0,100] 涨幅分）、
`next_open_to_limit_rank`（[0,100] 每日截面排名分，是涨幅分的单调变换，仅改刻度）。
"""

from __future__ import annotations

from .model import LimitUpModel, load_model
from .predict import default_model_dir, get_model, predict, predict_file

__all__ = [
    "LimitUpModel",
    "load_model",
    "predict",
    "predict_file",
    "get_model",
    "default_model_dir",
]

__version__ = "0.1.0"
