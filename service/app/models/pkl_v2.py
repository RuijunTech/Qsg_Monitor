"""84 特征 pkl 模型（替换旧的 77 特征 XGBoost 打分）。

**接入方式**：走 `runner/multi.py` 的"新式入口" ——
``import 模块 → load_model(dir) → predict(rows, trade_date)``，与 `qn_cancel_v1`
用的 `app.models.qlib_pipeline` 同一套契约。因此不需要改 `ModelRuntime` /
`FeatureBuilder`，也**不需要自己读共享内存**：`multi.py::_group_by_symbol()`
已经把因子段展开成 ``{symbol: {"signal.field": 值, "ts_code": ...}}`` 传进来。

**bundle 形态**（部署放置，不入 git）::

    service/models/limit_up_v2/v1/model/
    ├── limit_up_b0_clf.pkl        # LightGBM 分类模型（84 特征）
    └── feature_sources.json       # 三个日线数据文件路径

`load_model()` 收到的是 ``<expanded_path>/model``，所以 bundle 自包含、不依赖
仓库内相对路径；`feature_sources.json` 里的相对路径按仓库根解析。

**输出口径**：只接分类模型，``seal_prob`` = 概率（原样）、``score`` = 概率×100
（保持看板 0–100 的显示语义）。``limit_up_b0_rank.pkl`` 暂不接 —— lambdarank 的
原始分跨日不可比，等阈值标定后再决定。

**缺失口径**：取不到的列一律 NaN，不填 0（见 `pkl84.assemble`）。注意与
`qlib_pipeline` 的"列级缺失即抛错"刻意不同：`auction_cancel` 的 7 列对绝大多数
票本就不触发，抛错会让整轮作废。

**symbol 口径**：`rows` 的 `ts_code` 是 `600000.SH`（Tushare 形式，与
immutable.db 的池一致），原样回传；只有查日线块时才转成 qlib 码 `SH600000`。
"""
from __future__ import annotations

import json
import logging
import math
from pathlib import Path
from typing import Any, Iterable, Mapping

import numpy as np

from ..models.pkl_booster import PklBoosterError, load_model as load_booster
from ..score.pkl84 import FEATURE_NAMES, SPECS, feature_matrix
from ..score.pkl84.daily_block import DailyBlockError

logger = logging.getLogger(__name__)

#: 输出字段名（与 `board_model_column.output_name` 对应）。
OUT_SEAL_PROB = "seal_prob"
OUT_SCORE = "score"

#: bundle 内的权重文件名（`load_model` 找不到时按 `*.pkl` 兜底）。
MODEL_FILENAME = "limit_up_b0_clf.pkl"
SOURCES_FILENAME = "feature_sources.json"

DEFAULT_SOURCES: dict[str, str] = {
    "daily_k": "data/daily_k_150d.parquet",
    "st_status": "data/st_status.csv",
    "amount_0925": "data/amount_0925_last30.csv",
}


class PklV2Error(RuntimeError):
    """加载/预测失败（由 MultiRunner 捕获 → 仅该模型本轮作废）。"""


def _read_sources(bundle: Path) -> dict[str, str]:
    path = bundle / SOURCES_FILENAME
    if not path.is_file():
        logger.info("pkl_v2: 无 %s，日线数据文件用默认路径", SOURCES_FILENAME)
        return dict(DEFAULT_SOURCES)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PklV2Error(f"读取 {path} 失败：{exc}") from exc
    if not isinstance(payload, dict):
        raise PklV2Error(f"{path} 顶层必须是映射")
    merged = dict(DEFAULT_SOURCES)
    merged.update({str(k): str(v) for k, v in payload.items() if v})
    return merged


def _find_pkl(bundle: Path) -> Path:
    preferred = bundle / MODEL_FILENAME
    if preferred.is_file():
        return preferred
    candidates = sorted(bundle.glob("*.pkl"))
    if not candidates:
        raise PklV2Error(f"模型权重缺失：{bundle} 下没有 *.pkl")
    if len(candidates) > 1:
        raise PklV2Error(
            f"{bundle} 下有多个 *.pkl（{ [p.name for p in candidates] }），"
            f"请指定 {MODEL_FILENAME}"
        )
    return candidates[0]


class PklV2Model:
    """84 特征 pkl 打分器。"""

    def __init__(self, model_path: str | Path) -> None:
        bundle = Path(model_path)
        if not bundle.is_dir():
            raise PklV2Error(
                f"模型目录不存在：{bundle}（应为 <model_id>/<version>/model/）"
            )
        self.bundle = bundle
        self.booster = load_booster(_find_pkl(bundle), output_name=OUT_SEAL_PROB)
        features = tuple(self.booster.features)
        if features != FEATURE_NAMES:
            raise PklV2Error(
                f"特征不匹配：模型 {len(features)} 个（{features[:1]}…{features[-1:]}），"
                f"规格 {len(FEATURE_NAMES)} 个（{FEATURE_NAMES[:1]}…{FEATURE_NAMES[-1:]}）"
            )
        self.sources = _read_sources(bundle)
        self._daily_warned = False

    # ---- 推理 ----

    def predict(
        self, rows: Iterable[Mapping[str, Any]] | Any, trade_date: int | str = 0
    ) -> list[dict]:
        """返回 ``[{ts_code, seal_prob, score}]``；概率非有限的票被丢弃。"""
        records = self._records(rows)
        if not records:
            return []
        date_text = str(trade_date or "")
        try:
            codes, matrix, _ = feature_matrix(records, date_text, self.sources)
        except (DailyBlockError, FileNotFoundError, ValueError) as exc:
            # 日线数据不可用：13 列按 NaN 处理，71 列照常打分（不静默失败）
            if not self._daily_warned:
                logger.error("pkl_v2: 日线因子块不可用，13 列按 NaN 处理：%s", exc)
                self._daily_warned = True
            codes, matrix, _ = feature_matrix(records, "", self.sources)
        if not matrix:
            return []
        probabilities = self._predict_matrix(matrix)
        out: list[dict] = []
        for code, probability in zip(codes, probabilities):
            value = float(probability)
            if not math.isfinite(value):
                continue
            out.append(
                {
                    "ts_code": code,
                    OUT_SEAL_PROB: value,
                    OUT_SCORE: value * 100.0,
                }
            )
        return out

    def _predict_matrix(self, matrix: list[list[float]]) -> np.ndarray:
        """LightGBM 原生吃 NaN（= 缺失），不必填 0。"""
        data = np.asarray(matrix, dtype="float64")
        raw = getattr(self.booster, "booster", None)
        if raw is not None and hasattr(raw, "predict"):
            return np.asarray(raw.predict(data), dtype="float64")
        # 兜底：走 pkl_booster 的 dict 路径（较慢，但语义一致）
        items = [
            {"ts_code": "", **dict(zip(FEATURE_NAMES, row))} for row in matrix
        ]
        results = self.booster.predict(items)
        return np.asarray(
            [item.get(OUT_SEAL_PROB, float("nan")) for item in results],
            dtype="float64",
        )

    @staticmethod
    def _records(rows: Any) -> list[Mapping[str, Any]]:
        if isinstance(rows, Mapping) or not isinstance(rows, (list, tuple)):
            candidate = [rows]
        else:
            candidate = list(rows)
        out: list[Mapping[str, Any]] = []
        for row in candidate:
            if hasattr(row, "to_dict"):  # pandas Series/DataFrame 行
                row = row.to_dict()
            if isinstance(row, Mapping):
                out.append(row)
        return out

    # ---- 契约自检 ----

    def contract(self) -> dict:
        """输入输出声明（供自检/诊断；与 manifest 的字段名对齐）。"""
        return {
            "input_schema_version": 4,
            "output_schema_version": 1,
            "input": {
                "type": "feature_matrix",
                "n_features": len(FEATURE_NAMES),
                "feature_names": list(FEATURE_NAMES),
                "columns": [
                    {
                        "feature": feature,
                        "name": spec.name,
                        "source": spec.source,
                        "signal": spec.signal,
                        "field": spec.field,
                        "factor": spec.factor,
                    }
                    for spec, feature in zip(SPECS, FEATURE_NAMES)
                ],
            },
            "output": {
                "fields": [OUT_SEAL_PROB, OUT_SCORE],
                "score_formula": "score = seal_prob * 100",
            },
            "sources": dict(self.sources),
        }


def load_model(model_path: str | Path) -> PklV2Model:
    """MultiRunner 工厂入口：``model_path`` = ``<expanded>/model`` 目录。

    只校验权重与特征数；日线数据文件的问题留到 ``predict()`` 里降级处理
    （13 列 NaN，71 列照常出分），避免整个模型因数据文件缺失而失效。
    """
    return PklV2Model(model_path)
