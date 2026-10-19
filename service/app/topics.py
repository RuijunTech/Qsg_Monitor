"""题材/概念值清洗。

上游 ``events.db.layer`` 在拿不到产业链层级时会写成占位符（如 ``"** **"``）。
这类值语义上是"缺失"，消费方必须按 NULL 处理：既不能当成概念名展示，
也不能因为"非空"而阻断后续兜底来源（见 board-contract.md 概念列）。
"""
from __future__ import annotations

#: 上游用来表示"无值"的常见字面量（比较前转小写）。
NULL_TOPIC_TOKENS = frozenset(
    {"", "-", "--", "—", "－", "/", "null", "none", "n/a", "na"}
)

#: 占位符可能使用的星号变体（半角/全角）。
_ASTERISKS = "*＊"


def normalize_topic(value: object) -> str | None:
    """题材/概念归一化：空值与占位符返回 ``None``，正常值返回去空白后的原文。

    ``"** **"``、``"***"``、``"＊ ＊"`` 等只由星号/空白组成的值视为占位符；
    ``"PCB概念"``、``"ST摘帽"`` 原样返回。
    """
    text = str(value or "").strip()
    if not text or text.lower() in NULL_TOPIC_TOKENS:
        return None
    if not text.strip(_ASTERISKS + " \t\r\n"):
        return None
    return text
