"""只读字段元数据 + 信号模板注册表（M7 首版仅 Python 数据源，Rust/hlib 侧占位不实现）。

此注册表即首版"MCP 能力"的实际来源：prompt 构造时把字段/模板/可用信号注入上下文，
后续可升级为完整 MCP tool 定义 / 独立 transport。
"""

from dataclasses import dataclass
from typing import List, Optional

from .models import ArtifactKind


@dataclass(frozen=True)
class FieldMetadata:
    name: str
    display_name: str
    source: str  # tushare / datayes（Python 侧首版）
    dtype: str  # f64 / i64 / bool / str
    timeframe: str  # daily 等
    description: str


@dataclass(frozen=True)
class SignalTemplate:
    name: str
    source: str
    allowed_fields: List[str]
    example_expression: str
    description: str


PYTHON_FIELDS = [
    FieldMetadata("close", "收盘价", "tushare", "f64", "daily", "当日收盘价"),
    FieldMetadata("prev_close", "昨收", "tushare", "f64", "daily", "昨日收盘价"),
    FieldMetadata("open", "开盘价", "tushare", "f64", "daily", "当日开盘价"),
    FieldMetadata("high", "最高价", "tushare", "f64", "daily", "当日最高价"),
    FieldMetadata("low", "最低价", "tushare", "f64", "daily", "当日最低价"),
    FieldMetadata("volume", "成交量", "tushare", "f64", "daily", "当日成交量（手）"),
    FieldMetadata("turnover_rate", "换手率", "tushare", "f64", "daily", "换手率(%)"),
    FieldMetadata("pct_change", "涨跌幅", "tushare", "f64", "daily", "涨跌幅(%)"),
]

TEMPLATES = [
    SignalTemplate(
        "涨幅突破", "tushare", ["close", "prev_close"],
        "close / prev_close - 1", "涨幅 = (收盘 - 昨收) / 昨收",
    ),
    SignalTemplate(
        "放量", "tushare", ["volume"],
        "volume", "成交量（可叠加阈值判断）",
    ),
]


class MetadataCatalog:
    def __init__(self) -> None:
        self._fields = {f.name: f for f in PYTHON_FIELDS}
        self._templates = list(TEMPLATES)

    def list_signal_fields(self, source: Optional[str] = None) -> List[FieldMetadata]:
        out = list(self._fields.values())
        if source:
            out = [f for f in out if f.source == source]
        return out

    def list_signal_templates(self, source: Optional[str] = None) -> List[SignalTemplate]:
        out = list(self._templates)
        if source:
            out = [t for t in out if t.source == source]
        return out

    def list_available_signals(self) -> List[str]:
        """当前租户可引用的信号 ID（M7 简化：预置信号；自定义信号激活后可追加）。"""
        return ["pct_change", "turnover_norm"]

    def build_context(self, kind: ArtifactKind, available_signal_ids: List[str]) -> dict:
        """把字段/模板/可用信号注入 prompt 的结构化上下文。"""
        return {
            "python_fields": [f.__dict__ for f in self.list_signal_fields()],
            "templates": [t.__dict__ for t in self.list_signal_templates()],
            "available_signal_ids": available_signal_ids,
        }
