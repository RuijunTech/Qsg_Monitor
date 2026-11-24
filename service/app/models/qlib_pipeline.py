"""Qlib pipeline 模型共享适配器（docs/design/score/multi-model-pred.md + 实施决策）。

决策要点（2026-10-21 确认）：

- **Q1=A**：``entry: app.models.qlib_pipeline:load_model``，bundle 纯数据
  （``service/models/<model_id>/<version>/model/{pipeline.yaml, model.pkl}``），
  不放任何 ``.py``。注意：``ModelAdapter`` 的模块缓存清理会**重复导入本模块**
  （每模型加载一次）——本模块必须**无状态**，重导无害。
- 因子列**只从 pipeline.yaml 提取**（``$`` 前缀剥离、按声明顺序去重），Python
  不写死任何因子名；换因子只改 YAML。
- 列名匹配：裸 ``value`` 字段 → ``factor_a``；普通字段 → ``factor_a.price``；
  不模糊匹配、不改名、**不补零**（行内缺值 = NaN）。
- **列级缺失**（要求的因子列在整个截面都不存在）→ 抛错，该模型本轮失败
  （其他模型不受影响，由 MultiRunner 隔离）。
- 输出（**Q4=a**）：原始预测值，output 名固定 ``score``；看板列 label 由注册
  脚本写明"原始预测值"。
- 健壮性（**Q5**）：① 每行 ``isfinite`` 过滤（NaN/Inf 行跳过——NaN 落表会变
  NULL，Inf 会绕过准入门槛）；④ ``predict`` 允许返回行子集（缺结果行不写、
  不补 0、不算模型失败）。
- 依赖（**Q6=a**）：本模块**从不直接 import qlib/lightgbm**——unpickle 权重时
  Python 会自动导入权重类所在的模块；未注册 Qlib 模型的环境零依赖零开销。
  pickle 的间接层放在 :mod:`app.models._qlib_hooks`（测试打桩用，且不受
  ``ModelAdapter`` 缓存清理影响）。
- 禁止在实时链路调用 ``fit()``；模型每轮复用，不重复加载。
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from . import _qlib_hooks


class QlibPipelineError(RuntimeError):
    """加载/预测失败（由 MultiRunner 捕获 → 仅该模型本轮作废）。"""


# ── pipeline.yaml 解析 ────────────────────────────────────────────────────────

def extract_fields(pipeline_cfg: dict[str, Any]) -> list[str]:
    """``stages.factors[].fields`` → 因子列名列表（剥 ``$``、按序去重）。

    兼容 ``$factor_a`` 与字符串 ``Ref($close, -1)`` 这类表达式：只取**纯列名**
    （去掉 ``$`` 后是合法列名的项），表达式类字段不在内存预测的输入里。
    """
    import re

    cols: list[str] = []
    for stage in (pipeline_cfg.get("stages") or {}).get("factors") or []:
        for field in stage.get("fields") or []:
            name = str(field).strip()
            if not name.startswith("$"):
                continue
            name = name[1:]
            if not re.fullmatch(r"[A-Za-z0-9_.\-]+", name):
                continue  # 复杂表达式（括号/运算符）：训练用，非预测输入
            if name and name not in cols:
                cols.append(name)
    if not cols:
        raise QlibPipelineError("pipeline.yaml 未声明任何可用因子列（stages.factors[].fields）")
    return cols


def _read_yaml(path: Path) -> dict[str, Any]:
    import yaml

    try:
        cfg = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise QlibPipelineError(f"读取 pipeline.yaml 失败：{exc}") from exc
    if not isinstance(cfg, dict):
        raise QlibPipelineError("pipeline.yaml 顶层必须是映射")
    return cfg


# ── 内存 Dataset shim ────────────────────────────────────────────────────────

class _MemoryDataset:
    """duck-typing qlib Dataset：predict 时返回内存 DataFrame（不 qlib.init、不落盘）。"""

    def __init__(self, df) -> None:
        self._df = df

    def prepare(self, segments: Any = "all", *args: Any, **kwargs: Any):
        return self._df


# ── 模型 ─────────────────────────────────────────────────────────────────────

class QlibPipelineModel:
    """``predict(rows, trade_date) -> [{ts_code, score}, ...]``（MultiRunner 新式契约）。"""

    def __init__(self, columns: list[str], model: Any, bundle_dir: Path) -> None:
        self.columns = columns
        self.model = model
        self.bundle_dir = bundle_dir

    def predict(self, rows: list[dict], trade_date: int) -> list[dict]:
        if not rows:
            return []
        codes = [str(r.get("ts_code", "")) for r in rows]
        # 列级缺失：任一要求列在整个截面都不存在 → 本轮失败（doc §9）。
        missing = [c for c in self.columns if all(c not in r for r in rows)]
        if missing:
            raise QlibPipelineError(f"截面缺少因子列：{missing}（bundle={self.bundle_dir}）")
        # 行内缺值 → NaN（不补零）；非数值（None/字符串）同样按 NaN。
        data = {
            col: [
                float(r[col]) if isinstance(r.get(col), (int, float)) and not isinstance(r.get(col), bool)
                else float("nan")
                for r in rows
            ]
            for col in self.columns
        }
        pred = self._infer(data, codes, trade_date)
        return self._sanitize(pred, codes)

    # ── 内部 ─────────────────────────────────────────────────────────────

    def _infer(self, data: dict[str, list[float]], codes: list[str], trade_date: int):
        import pandas as pd

        text = str(trade_date)
        dt = pd.Timestamp(f"{text[:4]}-{text[4:6]}-{text[6:8]}")
        index = pd.MultiIndex.from_arrays(
            [[dt] * len(codes), codes], names=["datetime", "instrument"],
        )
        df = pd.DataFrame(data, index=index)[self.columns]  # 列名与顺序严格来自 YAML
        try:
            return self.model.predict(_MemoryDataset(df), segment="all")
        except QlibPipelineError:
            raise
        except Exception as exc:  # noqa: BLE001 - 统一包成模型失败
            raise QlibPipelineError(f"qlib predict 异常：{type(exc).__name__}: {exc}") from exc

    def _sanitize(self, pred, codes: list[str]) -> list[dict]:
        """预测值 → [{ts_code, score}]；非有限行跳过（Q5①），允许行子集（Q5④）。"""
        pairs: list[tuple[str, Any]] = []
        if hasattr(pred, "index") and hasattr(pred.index, "get_level_values"):
            try:
                instruments = pred.index.get_level_values("instrument").tolist()
                values = list(pred)
                pairs = list(zip(instruments, values))
            except (KeyError, TypeError):
                pairs = list(zip(codes, list(pred)))
        elif isinstance(pred, dict):
            pairs = list(pred.items())
        else:
            seq = list(pred)
            if len(seq) == len(codes):
                pairs = list(zip(codes, seq))
            else:  # 序列对不上行数：按能对上的部分处理（子集语义）
                pairs = [(c, v) for c, v in zip(codes, seq)]
        out: list[dict] = []
        for code, value in pairs:
            try:
                v = float(value)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(v):
                continue  # NaN/Inf：跳过该行（NaN 落表变 NULL，Inf 绕过准入门槛）
            out.append({"ts_code": str(code), "score": v})
        return out


def load_model(model_path: str) -> QlibPipelineModel:
    """MultiRunner 工厂入口：``model_path`` = ``<expanded>/model`` 目录。"""
    bundle = Path(model_path)
    if not bundle.is_dir():
        raise QlibPipelineError(f"模型目录不存在：{bundle}（应为 <model_id>/<version>/model/）")
    cfg = _read_yaml(bundle / "pipeline.yaml")
    columns = extract_fields(cfg)
    pkl = bundle / "model.pkl"
    if not pkl.is_file():
        raise QlibPipelineError(f"权重缺失：{pkl}")
    obj = _qlib_hooks.load_pickle(pkl)
    predict = getattr(obj, "predict", None)
    if not callable(predict):
        raise QlibPipelineError("model.pkl 对象缺少 predict()")
    # 训练校验：仅对 qlib Model（带未训练哨兵属性）；非 qlib 对象（测试桩）跳过。
    if type(obj).__module__.startswith("qlib") and getattr(obj, "model", "unset") is None:
        raise QlibPipelineError("模型未训练（qlib Model.model 为空）")
    return QlibPipelineModel(columns, obj, bundle)
