"""84 特征 pkl 模型（替换旧的 77 特征 XGBoost 打分）。

**接入方式**：走 `runner/multi.py` 的"新式入口" ——
``import 模块 → load_model(dir) → predict(rows, trade_date)``，与 `qn_cancel_v1`
用的 `app.models.qlib_pipeline` 同一套契约。因此不需要改 `ModelRuntime` /
`FeatureBuilder`，也**不需要自己读共享内存**：`multi.py::_group_by_symbol()`
已经把因子段展开成 ``{symbol: {"signal.field": 值, "ts_code": ...}}`` 传进来。

**bundle 形态**（部署放置，不入 git）::

    service/models/limit_up_v2/v1/model/
    ├── limit_up_b0_clf.pkl        # LightGBM 分类模型（84 特征）→ seal_prob
    ├── limit_up_b0_reg.pkl        # LightGBM 回归模型（84 特征）→ score
    │                              # （兼容旧 rank 权重：limit_up_b0_rank.pkl）
    └── feature_sources.json       # 三个日线数据文件路径

`load_model()` 收到的是 ``<expanded_path>/model``，所以 bundle 自包含、不依赖
仓库内相对路径；`feature_sources.json` 里的相对路径按仓库根解析。

**输出口径（两个模型各管一列，都跑）**：

- ``seal_prob`` ← ``limit_up_b0_clf.pkl``，二分类正类概率，原样（0–1）；
- ``score``     ← ``limit_up_b0_reg.pkl``（缺失时回退 ``limit_up_b0_rank.pkl``），
  **直接取模型回归原值**，不做当日截面分位/缩放。两列是**两个独立模型**，
  不要互相推导。

``limit_up_b0_reg.pkl`` / ``limit_up_b0_rank.pkl`` 都缺失时**降级**为
``score = seal_prob``（0–1）并打一条 warning，不让整轮作废 ——
生产上权重没同步过来不该让看板空白。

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

#: bundle 内的权重文件名。**两个都要显式给文件名**：`_find_pkl` 的
#: "只有一个 *.pkl 才敢猜" 兜底在双权重目录里必然失效（会报「多个 pkl」）。
CLF_FILENAME = "limit_up_b0_clf.pkl"
#: score 权重：新回归模型优先，旧 lambdarank 兼容。
REG_FILENAME = "limit_up_b0_reg.pkl"
RANK_FILENAME = "limit_up_b0_rank.pkl"
SCORE_FILENAMES: tuple[str, ...] = (REG_FILENAME, RANK_FILENAME)
#: 兼容旧名字（历史上只有一个 clf）。
MODEL_FILENAME = CLF_FILENAME

#: bundle 内的数据文件清单文件名。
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


def _find_pkl(bundle: Path, filename: str) -> Path:
    """按文件名取权重。找不到时**只在目录里恰好一个 pkl** 时才兜底。"""
    path = bundle / filename
    if path.is_file():
        return path
    candidates = sorted(bundle.glob("*.pkl"))
    if not candidates:
        raise PklV2Error(f"模型权重缺失：{bundle} 下没有 *.pkl（需要 {filename}）")
    if len(candidates) > 1:
        raise PklV2Error(
            f"{bundle} 下没有 {filename}，且存在多个 *.pkl"
            f"（{[p.name for p in candidates]}），无法判断用哪个"
        )
    logger.warning("pkl_v2: 无 %s，退回目录里唯一的 %s", filename, candidates[0].name)
    return candidates[0]


def _find_score_pkl(bundle: Path) -> tuple[Path, str] | None:
    """score 权重：按 ``SCORE_FILENAMES`` 顺序取第一个存在的文件。

    只认精确文件名，不做 *.pkl 兜底 —— 猜错会把 clf 与 score 模型对调。
    """
    for filename in SCORE_FILENAMES:
        path = bundle / filename
        if path.is_file():
            return path, filename
    if any(bundle.glob("*.pkl")):
        logger.warning(
            "pkl_v2: 未找到 %s，score 降级为 seal_prob",
            " / ".join(SCORE_FILENAMES),
        )
    return None


class PklV2Model:
    """84 特征 pkl 打分器：clf 出封板概率，reg/rank 出得分值。"""

    def __init__(self, model_path: str | Path) -> None:
        bundle = Path(model_path)
        if not bundle.is_dir():
            raise PklV2Error(
                f"模型目录不存在：{bundle}（应为 <model_id>/<version>/model/）"
            )
        self.bundle = bundle
        self.booster = load_booster(_find_pkl(bundle, CLF_FILENAME),
                                    output_name=OUT_SEAL_PROB)
        self._check_features(self.booster.features, CLF_FILENAME)

        score_pkl = _find_score_pkl(bundle)
        self.score_booster = None
        self.score_model_filename: str | None = None
        if score_pkl is not None:
            score_path, score_filename = score_pkl
            # transform="raw"：原始分留给 _score_from_raw 按口径映射，
            # 不用 pkl_booster 的 sigmoid 默认值（那是给单输出场景用的）。
            self.score_booster = load_booster(score_path, output_name=OUT_SCORE,
                                              transform="raw")
            self._check_features(self.score_booster.features, score_filename)
            self.score_model_filename = score_filename

        # 兼容旧属性名（历史测试/诊断引用 rank_booster）。
        self.rank_booster = self.score_booster
        self.sources = _read_sources(bundle)
        self._daily_warned = False

    @staticmethod
    def _check_features(features: Iterable[str], source: str) -> None:
        names = tuple(features)
        if names != FEATURE_NAMES:
            raise PklV2Error(
                f"{source} 特征不匹配：模型 {len(names)} 个"
                f"（{names[:1]}…{names[-1:]}），"
                f"规格 {len(FEATURE_NAMES)} 个"
                f"（{FEATURE_NAMES[:1]}…{FEATURE_NAMES[-1:]}）"
            )

    # ---- 推理 ----

    def predict(
        self, rows: Iterable[Mapping[str, Any]] | Any, trade_date: int | str = 0
    ) -> list[dict]:
        """返回 ``[{ts_code, seal_prob, score}]``；概率非有限的票被丢弃。

        ``seal_prob`` 来自 clf，``score`` 来自 rank（rank 缺失时退回
        ``seal_prob*100``）。两个模型共用同一份 84 维矩阵，只算一次特征。
        """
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
        probabilities = self._predict_with(self.booster, matrix, OUT_SEAL_PROB)
        if self.score_booster is None:
            scores = probabilities
        else:
            scores = self._predict_with(self.score_booster, matrix, OUT_SCORE)
        out: list[dict] = []
        for code, probability, score in zip(codes, probabilities, scores):
            value = float(probability)
            if not math.isfinite(value):
                continue
            item = {"ts_code": code, OUT_SEAL_PROB: value}
            score_value = float(score)
            # score 取不到（rank 输入异常）时**不写这一列**，看板显示 '-'，
            # 而不是拿 seal_prob*100 顶上 —— 两列语义不同，混填会误导排序。
            if math.isfinite(score_value):
                item[OUT_SCORE] = score_value
            out.append(item)
        return out

    def _predict_with(self, model: Any, matrix: list[list[float]],
                      output_name: str) -> np.ndarray:
        """原生推理（LightGBM / XGBoost）：两者都把 NaN 当作缺失，不必填 0。"""
        data = np.asarray(matrix, dtype="float64")
        raw = getattr(model, "booster", None)
        if raw is not None and hasattr(raw, "predict"):
            from ..models.pkl_booster import raw_predict

            return np.asarray(raw_predict(raw, data), dtype="float64")
        # 兜底：走 pkl_booster 的 dict 路径（较慢，但语义一致）
        items = [
            {"ts_code": "", **dict(zip(FEATURE_NAMES, row))} for row in matrix
        ]
        results = model.predict(items)
        return np.asarray(
            [item.get(output_name, float("nan")) for item in results],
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
        if self.score_booster is None:
            formula = "score = seal_prob（score 权重缺失，降级）"
        else:
            formula = "score = score_raw（回归模型原值）"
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
                        "divisor": spec.divisor,
                    }
                    for spec, feature in zip(SPECS, FEATURE_NAMES)
                ],
            },
            "output": {
                "fields": [OUT_SEAL_PROB, OUT_SCORE],
                "seal_prob_model": CLF_FILENAME,
                "score_model": self.score_model_filename,
                "score_mode": None,
                "score_formula": formula,
            },
            "sources": dict(self.sources),
        }


def load_model(model_path: str | Path) -> PklV2Model:
    """MultiRunner 工厂入口：``model_path`` = ``<expanded>/model`` 目录。

    只校验权重与特征数；日线数据文件的问题留到 ``predict()`` 里降级处理
    （13 列 NaN，71 列照常出分），避免整个模型因数据文件缺失而失效。
    rank 权重缺失同样降级（score=seal_prob*100），不阻断 seal_prob。
    """
    return PklV2Model(model_path)
