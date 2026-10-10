"""涨停预测 —— 模型加载与推理。

打包件结构（`model_dir`）：

    manifest.json          # 输入/输出契约 + 特征清单 + 映射参数 + 推荐阈值
    clf_fold1.json …       # binary:logistic
    reg_fold1.json …       # reg:squarederror

对外输出三列：
    prob_limit_close          [0,1] 封板概率（5 折分类模型概率均值）
    next_open_to_limit_gain   [0,100] 次日涨幅分（由回归预测的 ratio 经 min-max 映射）
    next_open_to_limit_rank   [0,100] 每日截面排名分（对同一 ratio 的单调变换，仅改刻度）

> `next_open_to_limit_rank` 与 `next_open_to_limit_gain` 在**同一交易日内**秩相关恒为 1.0：
> 它不提供新的排序信息，只把高度集中的分数摊成日内等间隔的 0~100 分。
> 输入含 `date`/`symbol` 时按日分组排名；只传特征矩阵（无 id）时退化为全量排名。

输入是 **77 个工程特征**（列顺序须与 manifest 的 feature_names 一致）；
若手上是原始因子表，用 `predict.py` 的高层接口或 `LimitUpModel.predict()`，
它们会先调用 `preprocess.build_inference_features` 构造交叉特征。
"""

from __future__ import annotations

import json
import os
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import xgboost as xgb

from .preprocess import ID_COLS, build_inference_features, missing_feature_mask

OUT_PROB = "prob_limit_close"
OUT_GAIN = "next_open_to_limit_gain"
OUT_RANK = "next_open_to_limit_rank"


class LimitUpModel:
    """5 折 XGBoost 集成（分类 + 回归）推理封装。"""

    def __init__(self, manifest: dict, model_dir: str,
                 clf_boosters: List[xgb.Booster], reg_boosters: List[xgb.Booster]) -> None:
        self.manifest = manifest
        self.model_dir = model_dir
        self.feature_names: List[str] = list(manifest["input"]["feature_names"])
        self.n_features: int = int(manifest["input"]["n_features"])
        self.clf_boosters = clf_boosters
        self.reg_boosters = reg_boosters

        mapping = manifest.get("output", {}).get("mapping", {})
        self.gain_lo: float = float(mapping.get("lo", 0.0))
        self.gain_hi: float = float(mapping.get("hi", 100.0))
        if self.gain_hi == self.gain_lo:
            self.gain_hi = self.gain_lo + 1.0

        rec = manifest.get("recommended_threshold") or {}
        self.recommended_threshold: Optional[float] = (
            float(rec["threshold"]) if rec.get("threshold") is not None else None)

    # ---- 加载 ----
    @classmethod
    def load(cls, model_dir: str) -> "LimitUpModel":
        manifest_path = os.path.join(model_dir, "manifest.json")
        if not os.path.exists(manifest_path):
            raise FileNotFoundError("打包件缺少 manifest.json：%s" % manifest_path)
        with open(manifest_path, "r", encoding="utf-8") as fh:
            manifest = json.load(fh)

        def _load(files: List[str]) -> List[xgb.Booster]:
            boosters = []
            for name in files:
                path = os.path.join(model_dir, name)
                if not os.path.exists(path):
                    raise FileNotFoundError("打包件缺少模型文件：%s" % path)
                boosters.append(xgb.Booster(model_file=path))
            return boosters

        clf = _load(manifest["models"]["classifier"]["files"])
        reg = _load(manifest["models"]["regressor"]["files"])
        return cls(manifest, model_dir, clf, reg)

    # ---- 输入校验 ----
    def _validate_features(self, X: pd.DataFrame) -> pd.DataFrame:
        missing = [c for c in self.feature_names if c not in X.columns]
        if missing:
            raise ValueError("输入缺少特征列（应为 77 个工程特征）：%s" % missing[:10])
        return X[self.feature_names]

    def _to_array(self, X: pd.DataFrame) -> np.ndarray:
        arr = np.asarray(X[self.feature_names].to_numpy(dtype=np.float64), dtype=np.float64)
        if arr.ndim != 2 or arr.shape[1] != self.n_features:
            raise ValueError("输入须为 (n, %d) 特征矩阵，收到 shape=%r" % (self.n_features, arr.shape))
        return arr

    # ---- 映射 ----
    def _ratio_to_gain(self, ratio: np.ndarray) -> np.ndarray:
        """回归预测 ratio -> 0-100 涨幅分（线性 min-max + clip）。"""
        gain_pct = (np.asarray(ratio, dtype=np.float64) - 1.0) * 100.0
        scaled = (gain_pct - self.gain_lo) / (self.gain_hi - self.gain_lo) * 100.0
        return np.clip(scaled, 0.0, 100.0)

    def _rank_pct_within_day(self, ratio: np.ndarray,
                             dates: Optional[np.ndarray] = None) -> np.ndarray:
        """回归预测 ratio -> [0,100] 的每日截面排名分。

        按交易日分组，组内对预测 ratio 升序取**平均秩**（并列取均值），
        映射为 ``(rank - 0.5) / n * 100``，使组内取值在 (0, 100) 上等间隔铺开。

        * 组内只有 1 个样本时给中性值 50.0（无法排名）；
        * `dates` 为 None（调用方只传特征矩阵、无日期）时退化为**全量排名**。

        注意：这是对 ``next_open_to_limit_gain`` 的**单调变换**——同一交易日内两列
        的 Spearman 秩相关恒为 1.0，不提供新的排序信息，只把刻度摊匀。
        """
        v = np.asarray(ratio, dtype=np.float64)
        n = v.shape[0]
        if n == 0:
            return np.zeros(0, dtype=np.float64)

        if dates is None:
            groups = [np.arange(n)]
        else:
            d = np.asarray(dates)
            order = np.argsort(d, kind="stable")
            groups = []
            start = 0
            for i in range(1, len(order) + 1):
                if i == len(order) or d[order[i]] != d[order[start]]:
                    groups.append(order[start:i])
                    start = i

        out = np.full(n, 50.0, dtype=np.float64)
        for idx in groups:
            m = len(idx)
            if m <= 1:
                continue
            r = pd.Series(v[idx]).rank(method="average").to_numpy()
            out[idx] = (r - 0.5) / m * 100.0
        return out

    # ---- 77 特征推理 ----
    def predict_features(self, X: pd.DataFrame, return_fold_probs: bool = False,
                         ids: Optional[pd.DataFrame] = None) -> pd.DataFrame:
        X = self._validate_features(X)
        arr = self._to_array(X)
        dmat = xgb.DMatrix(arr)

        probs = [b.predict(dmat) for b in self.clf_boosters]
        ratios = [b.predict(dmat) for b in self.reg_boosters]
        prob = np.mean(probs, axis=0)
        ratio = np.mean(ratios, axis=0)

        out: Dict[str, object] = {}
        if ids is not None:
            out[ID_COLS[0]] = np.asarray(ids[ID_COLS[0]]).astype(object)
            out[ID_COLS[1]] = np.asarray(ids[ID_COLS[1]]).astype(object)
        out[OUT_PROB] = prob
        out[OUT_GAIN] = self._ratio_to_gain(ratio)
        # 每日截面排名分：ids 缺失时退化为全量排名（见方法 docstring）
        dates = None
        if ids is not None and ID_COLS[0] in ids.columns:
            dates = np.asarray(ids[ID_COLS[0]])
        out[OUT_RANK] = self._rank_pct_within_day(ratio, dates)
        df = pd.DataFrame(out)
        if return_fold_probs:
            for i, p in enumerate(probs, 1):
                df["prob_limit_close_fold%d" % i] = p
        return df

    # ---- 完整管道：原始因子表 -> 预测 ----
    def predict(self, factors: pd.DataFrame, skip_invalid: bool = False,
                return_fold_probs: bool = False) -> pd.DataFrame:
        df, info = self.predict_with_info(
            factors, skip_invalid=skip_invalid, return_fold_probs=return_fold_probs)
        return df

    def predict_with_info(self, factors: pd.DataFrame, skip_invalid: bool = False,
                          return_fold_probs: bool = False) -> Tuple[pd.DataFrame, Dict]:
        features, ids = build_inference_features(factors)
        nan_mask = missing_feature_mask(features, self.feature_names)
        n_input = int(len(features))
        n_bad = int(nan_mask.sum())

        info = {"n_input": n_input, "n_skipped": 0, "n_predicted": n_input}
        if n_bad:
            if not skip_invalid:
                idx = np.flatnonzero(nan_mask.to_numpy())[:20].tolist()
                raise ValueError(
                    "有 %d 行因子不完整（任一特征为 NaN），无法预测；行号（前 20）：%s。"
                    "如要跳过这些行请设置 skip_invalid=True。"
                    % (n_bad, idx))
            keep = ~nan_mask.to_numpy()
            features = features.loc[keep].reset_index(drop=True)
            ids = ids.loc[keep].reset_index(drop=True) if ids is not None else None
            info["n_skipped"] = n_bad
            info["n_predicted"] = int(keep.sum())

        out = self.predict_features(features, return_fold_probs=return_fold_probs, ids=ids)
        return out, info

    def contract(self) -> Dict:
        return {"input": self.manifest.get("input"),
                "output": self.manifest.get("output"),
                "recommended_threshold": self.manifest.get("recommended_threshold")}


def load_model(model_dir: str) -> LimitUpModel:
    return LimitUpModel.load(model_dir)
