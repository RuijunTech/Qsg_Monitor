"""模型运行时（P3-07）：在 Runner 进程内加载 `expanded/` 下的 `.pyz`。

与 FastAPI 的 `.pyz` 校验（P2-05，一次性子进程）不同，Runner **就是**承载算法的
独立进程，因此可以在本进程 import 并长期驻留模型。约束：

- 输入：因子快照展开出的原始因子列（`signal.field`，真实模型为 65 列）。启动时从
  `contract.input.feature_names` 去掉 12 个 `x_*` 交叉特征得到，缺失列按 0 填充（D1），
  始终 `predict(..., skip_invalid=True)`；
- 输出：`score = next_open_to_limit_rank`、`seal_prob = prob_limit_close`
  （与既有 `app/score/algorithm.py` 一致）；
- 只返回结构化结果与比例指标，阈值判定在阶段四（P4-05）做，不在这里做。
"""

from __future__ import annotations

import importlib
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence

from ..scoring.contracts import (
    DEFAULT_MODEL_PATH,
    DEFAULT_SCORE_ENTRY,
    FACTOR_NAMES,
    PREDICT_SKIP_INVALID,
    SCORE_INPUT_SCHEMA_VERSION,
    SCORE_OUTPUT_SCHEMA_VERSION,
)

SCORE_COLUMN = "next_open_to_limit_rank"
SEAL_PROB_COLUMN = "prob_limit_close"


class ModelRuntimeError(RuntimeError):
    """模型加载/推理失败。"""


@dataclass(frozen=True)
class ScoreRow:
    ts_code: str
    score: float
    seal_prob: float
    trade_date: int = 0


@dataclass
class BatchResult:
    rows: list[ScoreRow]
    input_count: int
    output_count: int
    missing_ratio: float
    invalid_output_ratio: float
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def _import_entry(expanded_dir: Path, entry: str) -> Any:
    module_name, _, attr = entry.partition(":")
    if not module_name or not attr:
        raise ModelRuntimeError(f"入口格式应为 module:attr：{entry!r}")
    path = str(expanded_dir)
    if path in sys.path:
        sys.path.remove(path)
    sys.path.insert(0, path)
    # 同一进程可能先后加载不同 release 的同名包（候选/正式切换），
    # 若已缓存模块来自其它 expanded 目录必须清掉，否则会静默复用旧模型。
    for key in list(sys.modules):
        if key != module_name and not key.startswith(module_name + "."):
            continue
        cached = sys.modules.get(key)
        origin = getattr(cached, "__file__", "") or ""
        if not origin.startswith(path):
            del sys.modules[key]
    try:
        module = importlib.import_module(module_name)
    except Exception as exc:
        raise ModelRuntimeError(
            f"导入 {module_name} 失败：{type(exc).__name__}: {exc}"
        ) from exc
    factory = getattr(module, attr, None)
    if factory is None or not callable(factory):
        raise ModelRuntimeError(f"{module_name} 缺少可调用入口 {attr}")
    return factory


class ModelRuntime:
    def __init__(
        self,
        expanded_dir: str | Path,
        *,
        entry: str = DEFAULT_SCORE_ENTRY,
        model_path: str = DEFAULT_MODEL_PATH,
        columns: Optional[Sequence[str]] = None,
    ) -> None:
        self.expanded_dir = Path(expanded_dir)
        self.entry = entry
        self.model_path = model_path
        self._explicit_columns = columns is not None
        self.columns = tuple(columns or FACTOR_NAMES)
        self._model: Any = None
        self.contract: Optional[dict] = None

    @property
    def loaded(self) -> bool:
        return self._model is not None

    def load(self) -> Optional[dict]:
        if self._model is not None:
            return self.contract
        if not (self.expanded_dir / "__main__.py").is_file():
            raise ModelRuntimeError(f"expanded 目录不完整：{self.expanded_dir}")
        factory = _import_entry(self.expanded_dir, self.entry)
        model_arg = self.model_path
        candidate = Path(model_arg)
        if not candidate.is_absolute():
            # `.pyz` 内的默认入口用 "model" 相对路径，相对的是解压目录而非
            # service 进程 cwd，否则真实算法会找不到 manifest.json。
            model_arg = str(self.expanded_dir / candidate)
        try:
            model = factory(model_arg)
        except Exception as exc:
            raise ModelRuntimeError(
                f"{self.entry}({self.model_path!r}) 失败：{type(exc).__name__}: {exc}"
            ) from exc
        if not hasattr(model, "predict"):
            raise ModelRuntimeError("模型缺少 predict()")
        contract_getter = getattr(model, "contract", None)
        if callable(contract_getter):
            try:
                contract = contract_getter()
            except Exception as exc:
                raise ModelRuntimeError(f"contract() 失败：{exc}") from exc
            if isinstance(contract, dict):
                self.contract = contract
                self._check_contract(contract)
                self._adopt_input_columns(contract)
        self._model = model
        return self.contract

    def _adopt_input_columns(self, contract: dict) -> None:
        """真实模型声明 77 个工程特征；其中非交叉列就是原始因子列。"""
        if self._explicit_columns:
            return
        input_spec = contract.get("input")
        if not isinstance(input_spec, dict):
            return
        feature_names = input_spec.get("feature_names")
        if not isinstance(feature_names, list) or not feature_names:
            return
        raw = [str(name) for name in feature_names if not str(name).startswith("x_")]
        if raw:
            self.columns = tuple(raw)

    @staticmethod
    def _check_contract(contract: dict) -> None:
        expected = {
            "input_schema_version": SCORE_INPUT_SCHEMA_VERSION,
            "output_schema_version": SCORE_OUTPUT_SCHEMA_VERSION,
        }
        for key, value in expected.items():
            actual = contract.get(key)
            if actual is not None and actual != value:
                raise ModelRuntimeError(f"contract.{key}={actual}，要求 {value}")

    # ---- 推理 ----

    def _build_frame(self, rows: Iterable[dict[str, Any]]) -> tuple[Any, int, int]:
        import pandas as pd

        records: list[dict[str, Any]] = []
        missing = 0
        total = 0
        for row in rows:
            record: dict[str, Any] = {}
            for column in self.columns:
                total += 1
                value = row.get(column)
                if value is None:
                    missing += 1
                    value = 0.0
                record[column] = value
            if row.get("ts_code") is not None:
                record["symbol"] = row["ts_code"]
            if row.get("trade_date") is not None:
                record["date"] = row["trade_date"]
            records.append(record)
        return pd.DataFrame(records), missing, total

    def _build_frame_columns(
        self, columns_map: dict[str, list[Any]]
    ) -> tuple[Any, int, int]:
        """列式输入建帧（与 `_build_frame` 等价，但省掉“每行一个 dict”）。"""
        import pandas as pd

        count = len(columns_map.get("ts_code") or ())
        data: dict[str, list[Any]] = {}
        missing = 0
        for column in self.columns:
            values = columns_map.get(column)
            if values is None:
                missing += count
                data[column] = [0.0] * count
                continue
            # 缺值按 0 填充（D1）。
            missing += sum(1 for value in values if value is None)
            data[column] = [0.0 if value is None else value for value in values]
        if columns_map.get("ts_code") is not None:
            data["symbol"] = list(columns_map["ts_code"])
        if columns_map.get("trade_date") is not None:
            data["date"] = list(columns_map["trade_date"])
        return pd.DataFrame(data), missing, count * len(self.columns)

    def score(self, rows: Iterable[dict[str, Any]]) -> BatchResult:
        rows = list(rows)
        if not rows:
            return BatchResult([], 0, 0, 0.0, 0.0)
        self.load()
        assert self._model is not None

        frame, missing, total = self._build_frame(rows)
        return self._score_frame(
            frame,
            missing,
            total,
            [row.get("ts_code") for row in rows],
            [row.get("trade_date") for row in rows],
        )

    def score_columns(self, columns_map: dict[str, list[Any]]) -> BatchResult:
        """列式打分：`{列名: [值, ...]}`，行序须与 `ts_code` 列一致。"""
        count = len(columns_map.get("ts_code") or ())
        if count == 0:
            return BatchResult([], 0, 0, 0.0, 0.0)
        self.load()
        assert self._model is not None

        frame, missing, total = self._build_frame_columns(columns_map)
        trade_dates = columns_map.get("trade_date") or [None] * count
        return self._score_frame(
            frame,
            missing,
            total,
            list(columns_map["ts_code"]),
            list(trade_dates),
        )

    def _score_frame(
        self,
        frame: Any,
        missing: int,
        total: int,
        ts_codes: Sequence[Any],
        trade_dates: Sequence[Any],
    ) -> BatchResult:
        assert self._model is not None
        input_count = len(ts_codes)
        try:
            output = self._model.predict(frame, skip_invalid=PREDICT_SKIP_INVALID)
        except Exception as exc:
            raise ModelRuntimeError(
                f"predict() 失败：{type(exc).__name__}: {exc}"
            ) from exc

        out_rows = int(len(output)) if hasattr(output, "__len__") else 0
        missing_ratio = (missing / total) if total else 0.0
        errors: list[str] = []
        if out_rows == 0:
            return BatchResult(
                [],
                input_count,
                0,
                missing_ratio,
                1.0,
                errors=["predict() 输出为空"],
            )

        columns = [str(c) for c in getattr(output, "columns", [])]
        if SCORE_COLUMN not in columns or SEAL_PROB_COLUMN not in columns:
            raise ModelRuntimeError(
                f"predict() 缺少输出列 {SCORE_COLUMN}/{SEAL_PROB_COLUMN}：{columns}"
            )

        result_rows: list[ScoreRow] = []
        invalid = 0
        for index, item in enumerate(output.itertuples(index=False)):
            source_ts_code = ts_codes[index] if index < input_count else None
            ts_code = str(getattr(item, "symbol", "") or (source_ts_code or ""))
            try:
                score = float(getattr(item, SCORE_COLUMN))
                seal_prob = float(getattr(item, SEAL_PROB_COLUMN))
            except (TypeError, ValueError):
                invalid += 1
                continue
            if score != score or seal_prob != seal_prob:  # NaN
                invalid += 1
                continue
            trade_date = trade_dates[index] if index < len(trade_dates) else None
            result_rows.append(
                ScoreRow(
                    ts_code=ts_code,
                    score=score,
                    seal_prob=seal_prob,
                    trade_date=int(trade_date or 0),
                )
            )

        invalid_ratio = invalid / out_rows if out_rows else 1.0
        if out_rows != input_count:
            errors.append(f"输出行数不一致：输入 {input_count}，输出 {out_rows}")
        return BatchResult(
            result_rows,
            input_count,
            out_rows,
            missing_ratio,
            invalid_ratio,
            errors=errors,
        )

    def close(self) -> None:
        self._model = None
        self.contract = None
