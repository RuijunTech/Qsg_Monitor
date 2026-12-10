"""249 特征 pkl 模型入口（`limit_up_b0_clf.pkl`）：**只出封板概率，不出 score**。

**接入方式**：走 `runner/multi.py` 的"新式入口" ——
``import 模块 → load_model(dir) → predict(rows, trade_date)``，与
`app.models.seal_open` 同一套契约，因此不需要改 `ModelRuntime` / `FeatureBuilder`。

**bundle 形态**（部署放置，不入 git）::

    service/models/limit_up_v3/v1/model/
    ├── limit_up_b0_clf.pkl        # XGBoost 分类模型（249 特征）→ seal_prob
    └── feature_map.csv            # 249 列的 (信号名, 因子名) 映射（列序 = 模型输入序）

`load_model()` 收到的是 ``<expanded_path>/model``，所以 bundle 自包含：权重、映射表
都在目录内，不依赖 `score_so/` 的版本目录名。

**输出口径（单列）**：

- ``seal_prob`` ← ``limit_up_b0_clf.pkl``，二分类正类概率，原样（0–1）；
- **不输出 ``score``**：249 特征的回归/排序权重（`limit_up_b0_reg.pkl`）尚未重训，
  本轮不加载、不调用、不出列。看板缺这一列显示 ``-``，不会拿 seal_prob 顶替
  （两者语义不同，混填会误导排序）。

**特征口径**：249 列全部来自共享内存因子段（11 支 `.so`），列序 = 训练 CSV 列序
（2026-12-07 重训版：按信号分组、组内 `.so` emit 顺序），见
`app.score.pkl249.feature_map`。缺失一律 NaN，不填 0 —— XGBoost 原生吃 NaN。

**加载期自检**（三类事故都当场失败，不静默出错误分）：

1. booster 的 `num_feature` 必须等于 249；
2. booster 的特征名（`huaxin_v1_0..248`）必须与规格逐位一致；
3. bundle 内 `feature_map.csv`（若存在）必须与代码里的 `FEATURE_ORDER` 逐行一致
   —— 防"权重换了、映射表没同步"。
"""
from __future__ import annotations

import logging
import math
import os
import time
from pathlib import Path
from typing import Any, Iterable, Mapping

import numpy as np

from ..models.pkl_booster import load_model as load_booster, raw_predict
from ..score.pkl249 import FEATURE_NAMES, MAP_FILENAME, N_FEATURES, SPECS, feature_matrix, load_bundle_map

logger = logging.getLogger(__name__)

#: 输出字段名（与 `board_model_column.output_name` 对应）。
OUT_SEAL_PROB = "seal_prob"

#: bundle 内的权重文件名。
CLF_FILENAME = "limit_up_b0_clf.pkl"

#: 单行最少要有的非 NaN 特征比例（0–1）。低于此值**不出分**。
#
# 理由：XGBoost 对全 NaN 行会走 base_score 出**同一个常数**（本权重实测 0.869），
# 看起来像“很确定的预测”，其实不含任何信息。真实事故场景就是“因子段接错了/
# 信号没加载” —— 那种情况下把常数写进看板比不写更坑（看不出异常，还会被排序当
# 真信号）。因此宁可不出分（看板显示 `-`）。阈值可用 env 覆盖。
MIN_COVERAGE = float(os.getenv("QSG_PKL249_MIN_COVERAGE", "0.3"))
#: 覆盖率不足时，同一原因最多每 N 秒告警一次（5s 一轮不能刷日志）。
COVERAGE_WARN_INTERVAL_S = float(os.getenv("QSG_PKL249_WARN_INTERVAL_S", "30"))


class Pkl249Error(RuntimeError):
    """加载/预测失败（由 MultiRunner 捕获 → 仅该模型本轮作废）。"""


def _find_pkl(bundle: Path, filename: str) -> Path:
    """按文件名取权重（单权重目录，找不到时允许唯一 `*.pkl` 兜底）。"""
    path = bundle / filename
    if path.is_file():
        return path
    candidates = sorted(bundle.glob("*.pkl"))
    if not candidates:
        raise Pkl249Error(f"模型权重缺失：{bundle} 下没有 *.pkl（需要 {filename}）")
    if len(candidates) > 1:
        raise Pkl249Error(
            f"{bundle} 下没有 {filename}，且存在多个 *.pkl"
            f"（{[p.name for p in candidates]}），无法判断用哪个"
        )
    logger.warning("pkl249: 无 %s，退回目录里唯一的 %s", filename, candidates[0].name)
    return candidates[0]


class Pkl249Model:
    """249 特征 pkl 打分器：只出 `seal_prob`。"""

    def __init__(self, model_path: str | Path) -> None:
        bundle = Path(model_path)
        if not bundle.is_dir():
            raise Pkl249Error(
                f"模型目录不存在：{bundle}（应为 <model_id>/<version>/model/）"
            )
        self.bundle = bundle
        self.booster = load_booster(
            _find_pkl(bundle, CLF_FILENAME), output_name=OUT_SEAL_PROB
        )
        self._check_features(self.booster.features, CLF_FILENAME)
        self.map_rows = self._check_bundle_map(bundle)
        self._last_coverage_warn = 0.0

    # ---- 加载期自检 ----

    @staticmethod
    def _check_features(features: Iterable[str], source: str) -> None:
        names = tuple(features)
        if names != FEATURE_NAMES:
            raise Pkl249Error(
                f"{source} 特征不匹配：模型 {len(names)} 个"
                f"（{names[:1]}…{names[-1:]}），"
                f"规格 {len(FEATURE_NAMES)} 个"
                f"（{FEATURE_NAMES[:1]}…{FEATURE_NAMES[-1:]}）"
            )

    @staticmethod
    def _check_bundle_map(bundle: Path) -> tuple[tuple[str, str], ...] | None:
        """bundle 内的映射表必须与代码规格逐行一致（缺文件不报错，只记 info）。"""
        path = bundle / MAP_FILENAME
        if not path.is_file():
            logger.info("pkl249: 无 %s（跳过映射表校验）", MAP_FILENAME)
            return None
        try:
            rows = load_bundle_map(path)
        except (OSError, ValueError) as exc:
            raise Pkl249Error(f"读取 {path} 失败：{exc}") from exc
        expected = tuple((spec.signal, spec.name) for spec in SPECS)
        if rows != expected:
            mismatch = next(
                (
                    index
                    for index, (got, want) in enumerate(zip(rows, expected))
                    if got != want
                ),
                min(len(rows), len(expected)),
            )
            got = rows[mismatch] if mismatch < len(rows) else None
            want = expected[mismatch] if mismatch < len(expected) else None
            raise Pkl249Error(
                f"{path} 与代码规格不一致（行数 {len(rows)} vs {len(expected)}，"
                f"首个差异在第 {mismatch + 1} 行：{got} != {want}）"
            )
        return rows

    # ---- 推理 ----

    def predict(
        self, rows: Iterable[Mapping[str, Any]] | Any, trade_date: int | str = 0
    ) -> list[dict]:
        """返回 ``[{ts_code, seal_prob}]``；概率非有限的票被丢弃。

        ``trade_date`` 只用于日志/契约，249 列不依赖它（无日线因子）。
        """
        records = self._records(rows)
        if not records:
            return []
        codes, matrix = feature_matrix(records)
        if not matrix:
            return []
        probabilities = self._predict_matrix(matrix)
        out: list[dict] = []
        skipped = 0
        for code, probability, values in zip(codes, probabilities, matrix):
            value = float(probability)
            if not math.isfinite(value):
                continue
            # 覆盖率闸门：因子段没接上时不出分（否则全是 base_score 常数）。
            finite = sum(1 for item in values if item == item)
            if finite / N_FEATURES < MIN_COVERAGE:
                skipped += 1
                continue
            out.append({"ts_code": code, OUT_SEAL_PROB: value})
        if skipped:
            self._warn_low_coverage(skipped, len(codes))
        return out

    def _warn_low_coverage(self, skipped: int, total: int) -> None:
        now = time.monotonic()
        if now - self._last_coverage_warn < COVERAGE_WARN_INTERVAL_S:
            return
        self._last_coverage_warn = now
        logger.warning(
            "pkl249: %d/%d 只的非空特征不足 %.0f%%（阈值 %.0f%%）——不出分。"
            "因子段可能没接上 11 支 `.so`，用 tools/pkl249_dump.py --report 查缺列",
            skipped, total, MIN_COVERAGE * 100, MIN_COVERAGE * 100,
        )

    def _predict_matrix(self, matrix: list[list[float]]) -> np.ndarray:
        """原生推理：XGBoost/LightGBM 都把 NaN 当缺失，不必填 0。"""
        data = np.asarray(matrix, dtype="float64")
        return np.asarray(raw_predict(self.booster.booster, data), dtype="float64")

    @staticmethod
    def _records(rows: Any) -> list[Mapping[str, Any]]:
        """把各种输入形态归成 ``[{列名: 值}, ...]``。

        支持：单行 dict、行 list、pandas ``DataFrame``（按行展开）、``Series`` 行。
        **DataFrame 要特判**：``DataFrame.to_dict()`` 返回的是
        ``{列: {行号: 值}}``（嵌套 dict），直接当一行用会让每个值都变成 NaN。
        """
        if hasattr(rows, "to_dict") and not isinstance(rows, Mapping):
            try:
                records = rows.to_dict("records")
            except TypeError:  # Series 不支持 orient 参数
                records = [rows.to_dict()]
            if isinstance(records, (list, tuple)):
                return [row for row in records if isinstance(row, Mapping)]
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
        """输入输出声明（供自检/诊断；与 registry/看板列配置对齐）。"""
        return {
            "input_schema_version": 5,
            "output_schema_version": 1,
            "input": {
                "type": "feature_matrix",
                "n_features": len(FEATURE_NAMES),
                "feature_names": list(FEATURE_NAMES),
                "columns": [
                    {"feature": feature, "name": spec.name, "signal": spec.signal}
                    for spec, feature in zip(SPECS, FEATURE_NAMES)
                ],
            },
            "output": {
                "fields": [OUT_SEAL_PROB],
                "seal_prob_model": CLF_FILENAME,
                "score_model": None,
                "score_formula": "不输出（249 特征回归权重未重训）",
            },
            "map_verified": self.map_rows is not None,
        }


def load_model(model_path: str | Path) -> Pkl249Model:
    """MultiRunner 工厂入口：``model_path`` = ``<expanded>/model`` 目录。

    加载期只校验权重/特征/映射表；因子是否齐全留到 ``predict()`` 时由
    缺失列探针（`pkl249.missing_columns`）诊断，不阻断整轮出分。
    """
    return Pkl249Model(model_path)
