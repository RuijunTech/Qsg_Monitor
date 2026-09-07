"""信号/策略分离的 prompt 构造。"""

import json
from typing import List

from .catalog import MetadataCatalog
from .models import ArtifactKind, GenerateArtifactRequest


class PromptBuilder:
    def __init__(self, catalog: MetadataCatalog) -> None:
        self.catalog = catalog

    def build_system_prompt(self, kind: ArtifactKind) -> str:
        if kind == "signal":
            return (
                "你是量化信号生成器。信号 = 原始数据 → 单项打分（0~1，越大越强）。"
                "只允许使用提供的 Python 数据源字段，生成规则表达式。"
                "禁止输出 Python/Rust 代码、import、赋值、循环、任意函数调用（白名单 abs/min/max）。"
                "只输出一个 JSON 对象，不要 Markdown 代码块。"
            )
        return (
            "你是量化策略生成器。策略 = 多个已计算信号 → 综合打分。"
            "只允许引用提供的可用信号 ID，用加权/阈值表达式组合。"
            "禁止引用原始数据字段、禁止输出代码。只输出一个 JSON 对象。"
        )

    def build_generation_messages(
        self, request: GenerateArtifactRequest, available_signal_ids: List[str]
    ) -> list:
        kind_label = "信号" if request.kind == "signal" else "策略"
        ctx = self.catalog.build_context(request.kind, available_signal_ids)
        user = (
            f"请根据描述生成一个{kind_label}。\n"
            f"描述：{request.description}\n"
            f"可用元数据（JSON）：{json.dumps(ctx, ensure_ascii=False)}\n"
            f"输出 JSON schema：{self._schema(request.kind)}"
        )
        return [{"role": "user", "content": user}]

    def _schema(self, kind: ArtifactKind) -> str:
        if kind == "signal":
            return (
                '{"name": str, "description": str, "expression": str, '
                '"var_map": {变量名: 字段名}, '
                '"required_fields": [{"name": str, "source": str, "dtype": str, '
                '"timeframe": str, "required": bool}]}'
            )
        return '{"name": str, "description": str, "expression": str, "var_map": {变量名: 信号ID}}'
