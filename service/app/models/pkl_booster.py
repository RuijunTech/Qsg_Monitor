"""裸 LightGBM pkl 适配器：喂一行特征值 → 返回概率（MultiRunner 新式契约）。

用途：QuantNext 导出的 user model（如 ``pkl/limit_up_b0_clf.pkl``）pickle 里
只存实例状态，类源码在 ``qlib_user_models`` catalog 里、目标机器没有。加载时用
``find_class`` 兜底动态生成空类，拿到实例后直接取内部 ``lightgbm.Booster``，
不依赖原类方法（``predict`` 全在 booster 上）。

契约与 ``qlib_pipeline`` 一致::

    load_model(model_path) -> 对象带 predict(rows, trade_date)
    predict() 返回 [{"ts_code": ..., "<output_name>": value}, ...]

``rows`` 是 ``[{特征名: 数值, "ts_code": ...}, ...]``；缺的特征键按 NaN
（LightGBM 原生缺失语义），不做 0 填充。

概率语义：
- ``objective == "binary"``：``booster.predict()`` 本身就是正类概率，原样返回；
- 其它目标（lambdarank / regression）：原始分套 ``sigmoid``（单调变换，
  **不是**校准概率），需要原始分时用 ``transform="raw"``。
"""

from __future__ import annotations

import math
import pickle
from pathlib import Path
from typing import Any, Iterable

#: 这些模块名下的类允许用空类桩加载（源码不在本机时）。
STUB_MODULE_PREFIX = "qlib_user_models"

#: 包装对象里可能存 booster 的字段名（先按类型找，找不到再看名字）。
_BOOSTER_ATTRS = ("_m", "_booster", "_model", "model")


class PklBoosterError(RuntimeError):
    """加载/预测失败（由 MultiRunner 捕获 → 仅该模型本轮作废）。"""


# ── 加载 ─────────────────────────────────────────────────────────────────────

def _stub_unpickle(path: Path) -> Any:
    """反序列化；``qlib_user_models.*`` 类用动态空类兜底（无源码也能读状态）。"""

    class _Unpickler(pickle.Unpickler):
        def find_class(self, module: str, name: str) -> Any:
            if module == STUB_MODULE_PREFIX or module.startswith(STUB_MODULE_PREFIX + "."):
                return type(name, (), {"__module__": module})
            return super().find_class(module, name)

    try:
        with path.open("rb") as handle:
            return _Unpickler(handle).load()
    except Exception as exc:  # noqa: BLE001 - 统一包成加载失败
        raise PklBoosterError(f"读取 {path} 失败：{type(exc).__name__}: {exc}") from exc


def _find_booster(obj: Any) -> Any:
    """从包装对象自取 ``lightgbm.Booster``。"""
    lgb = None
    xgb = None
    try:  # LightGBM 是可选依赖
        import lightgbm as lgb  # noqa: PLC0415
    except ImportError:  # pragma: no cover
        lgb = None
    try:  # XGBoost 同为可选依赖（2026-11-25 起 limit_up 权重可为 xgboost）
        import xgboost as xgb  # noqa: PLC0415
    except ImportError:  # pragma: no cover
        xgb = None

    def _is_booster(value: Any) -> bool:
        if lgb is not None and isinstance(value, lgb.Booster):
            return True
        if xgb is not None and isinstance(value, (xgb.Booster, xgb.XGBModel)):
            return True
        return False

    if _is_booster(obj):
        return obj
    state = vars(obj) if hasattr(obj, "__dict__") else {}
    for name in _BOOSTER_ATTRS:
        value = state.get(name)
        if _is_booster(value):
            return value
    for value in state.values():
        if _is_booster(value):
            return value
    raise PklBoosterError(
        f"对象 {type(obj).__name__} 里找不到 lightgbm / xgboost booster"
        f"（字段：{sorted(state)}）"
    )


def _num_features(booster: Any) -> int:
    """booster 需要的特征数（LightGBM / XGBoost 兼容）。"""
    for attr in ("num_feature", "num_features"):
        fn = getattr(booster, attr, None)
        if callable(fn):
            try:
                return int(fn())
            except Exception:  # noqa: BLE001 - 新老版本 API 差异
                continue
        elif isinstance(fn, int):
            return fn
    names = getattr(booster, "feature_names", None) or []
    return len(names)


def _feature_names(obj: Any, booster: Any) -> list[str]:
    """特征顺序：包装对象记录的列名 > booster 自带特征名 > 位置占位名。

    XGBoost 的 ``Booster`` 默认不带特征名（``feature_names = None``），而 qlib 的
    训练侧按位置传列（第 i 列 = ``huaxin_v1_i``），所以无名时按位置生成同名占位。
    """
    state = vars(obj) if hasattr(obj, "__dict__") else {}
    for name in ("_cols", "_feature_names", "_columns", "features"):
        value = state.get(name)
        if isinstance(value, (list, tuple)) and value and all(isinstance(v, str) for v in value):
            return [str(v) for v in value]
    names: list[str] = []
    fn = getattr(booster, "feature_name", None)
    if callable(fn):
        names = list(fn() or [])
    elif isinstance(getattr(booster, "feature_names", None), (list, tuple)):
        names = list(booster.feature_names or [])
    if names:
        return names
    return [f"huaxin_v1_{i}" for i in range(_num_features(booster))]


def _objective(booster: Any, hint: str | None = None) -> str:
    if hint:
        return str(hint)
    params = getattr(booster, "params", None)
    if isinstance(params, dict) and params.get("objective"):
        return str(params["objective"])
    try:  # xgboost 把 objective 存在 config 里
        import json  # noqa: PLC0415

        config = json.loads(booster.save_config())
        return str(config["learner"]["objective"]["name"])
    except Exception:  # noqa: BLE001
        return ""


def load_model(model_path: str | Path, *, output_name: str = "prob",
               transform: str = "auto") -> "PklBoosterModel":
    """工厂入口：``model_path`` 可以是 ``*.pkl`` 文件或含 ``model.pkl`` 的目录。"""
    path = Path(model_path)
    pkl = path / "model.pkl" if path.is_dir() else path
    if not pkl.is_file():
        raise PklBoosterError(f"权重不存在：{pkl}")
    obj = _stub_unpickle(pkl)
    booster = _find_booster(obj)
    features = _feature_names(obj, booster)
    needed = _num_features(booster)
    if needed and len(features) != needed:
        raise PklBoosterError(
            f"特征数不匹配：记录 {len(features)} 个，booster 需要 {needed}"
        )
    state = vars(obj) if hasattr(obj, "__dict__") else {}
    hint = None
    params = state.get("_params")
    if isinstance(params, dict):
        hint = params.get("objective")
    return PklBoosterModel(
        booster, features, output_name=output_name, transform=transform,
        objective_hint=str(hint) if hint else None,
    )


def raw_predict(booster: Any, data: Any) -> Any:
    """统一推理入口：LightGBM 吃 numpy，XGBoost 3.x 的 predict 只吃 DMatrix。"""
    fn = getattr(booster, "inplace_predict", None)
    if callable(fn):  # xgboost 2/3.x：直接吃 numpy，不用建 DMatrix
        return fn(data)
    try:
        return booster.predict(data)
    except TypeError:
        import xgboost  # noqa: PLC0415

        return booster.predict(xgboost.DMatrix(data))


class PklBoosterModel:
    """``predict(rows, trade_date) -> [{ts_code, <output_name>}, ...]``。"""

    def __init__(self, booster: Any, features: list[str], *,
                 output_name: str = "prob", transform: str = "auto",
                 objective_hint: str | None = None) -> None:
        self.booster = booster
        self.features = list(features)
        self.output_name = output_name
        objective = _objective(booster, objective_hint)
        if transform == "auto":
            # binary:logistic / binary 的 predict 本身就是概率；其它目标（lambdarank /
            # regression）原始分要过 sigmoid 才映射到 (0,1)。
            transform = "raw" if objective.startswith("binary") else "sigmoid"
        if transform not in ("raw", "sigmoid"):
            raise PklBoosterError(f"未知 transform：{transform}")
        self.transform = transform
        self.objective = objective

    # ── 输入规整 ──────────────────────────────────────────────────────────

    def _row_values(self, row: Any) -> list[float]:
        if isinstance(row, dict):
            out = []
            for feature in self.features:
                value = row.get(feature)
                try:
                    out.append(float(value))
                except (TypeError, ValueError):
                    out.append(float("nan"))
            return out
        values = list(row)
        if len(values) != len(self.features):
            raise PklBoosterError(
                f"值数量不匹配：给了 {len(values)} 个，模型需要 {len(self.features)} 个"
                f"（顺序：{self.features[:3]} … {self.features[-1]}）"
            )
        return [float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else float("nan")
                for v in values]

    def _to_probability(self, raw: float) -> float:
        if self.transform == "raw":
            return raw
        # sigmoid：lambdarank/regression 的原始分 → (0,1)，单调但未校准。
        if raw >= 0:
            z = math.exp(-raw)
            return 1.0 / (1.0 + z)
        z = math.exp(raw)
        return z / (1.0 + z)

    # ── 预测 ──────────────────────────────────────────────────────────────

    def predict(self, rows: Iterable[Any], trade_date: int = 0) -> list[dict]:
        """``rows``：``[{特征名: 值, "ts_code": ...}]`` / ``[[值...]]`` / 单行 dict。"""
        if isinstance(rows, dict) or not isinstance(rows, (list, tuple)):
            rows = [rows]
        matrix = [self._row_values(row) for row in rows]
        if not matrix:
            return []
        # XGBoost 的 Booster.predict 对 list 的支持随版本而异，统一转成 numpy。
        try:
            import numpy as np  # noqa: PLC0415

            data: Any = np.asarray(matrix, dtype="float64")
        except ImportError:  # pragma: no cover
            data = matrix
        raw = [float(v) for v in raw_predict(self.booster, data)]
        out: list[dict] = []
        for index, (row, value) in enumerate(zip(rows, raw)):
            if not math.isfinite(value):
                continue
            code = str(row.get("ts_code") or "") if isinstance(row, dict) else ""
            out.append({
                "ts_code": code or f"row{index}",
                self.output_name: self._to_probability(value),
                "raw": value,
            })
        return out
