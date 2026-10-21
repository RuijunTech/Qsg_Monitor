"""多模型打分契约（multi-model Runner / 消费者 / 看板共用）。

决策来源：``docs/design/score/multi-model-score-board-requirements.md``（D23–D28 等）。
这里只放契约常量与校验，不放运行逻辑。

- 业务 key：``(trade_date, ts_code, model_id, output_name)``，同 key 保留最新。
- 命名约束：``model_id`` / ``output_name`` 不得包含 ``.``（column_key 解析歧义）。
- 每模型输出字段数 ≤ 8（超限拒载，D25）。
"""

from __future__ import annotations

from typing import Iterable, NamedTuple

#: 分数段 v2 默认槽位数（≈ 65536×4，按“标的数 × 模型数”预留 4 倍余量，D25）。
DEFAULT_V2_CAPACITY = 262144
#: 每模型输出字段上限（D25）。
MAX_OUTPUTS_PER_MODEL = 8
#: 线程池大小上限（D25：min(模型数, 8)，超出排队等下一轮）。
MAX_MODEL_THREADS = 8
#: 默认软超时（秒）：一轮 5s 里留 1s 给组装与写段（D7）。
DEFAULT_MODEL_TIMEOUT_S = 4.0
#: 调度最小间隔（秒）：上一轮全部模型完成后等待（D6）。
ROUND_INTERVAL_S = 5.0
#: registry 刷新间隔（秒）：启动读一次 + 周期重读（D16）。
REGISTRY_REFRESH_S = 60.0
#: 盘中连续 N 轮（池非空）无任何模型输出 → ERROR 告警（D5/§7）。
DEFAULT_EMPTY_ALARM_ROUNDS = 3
#: ``model_id`` / ``output_name`` 的长度与字符约束。
MAX_NAME_LEN = 24

#: 看板 format 词表（§5.5）：仅数值列；未知 format 前端按 ``float:2`` 兜底。
FORMATS = ("int", "float", "pct", "prob", "amount")

#: 默认列配置 seed（表空时写入；精确复现切换前 13 列布局，display_order 95/96）。
DEFAULT_MODEL_REGISTRY_ROWS: tuple[dict, ...] = (
    {
        "model_id": "limit_up_v1",
        "model_version": "v1",
        "enabled": 1,
        "display_name": "首板封板模型 v1",
        "admission_output": "limit_up_v1.seal_prob",
        "expanded_path": "limit_up_v1/v1",
        "entry": "limit_up:load_model",
        "input_factors": None,
        "timeout_s": None,
    },
)

DEFAULT_BOARD_COLUMN_ROWS: tuple[dict, ...] = (
    {
        "column_key": "limit_up_v1.score",
        "model_id": "limit_up_v1",
        "output_name": "score",
        "label": "得分值",
        "display_order": 95,
        "format": "float:0",
        "unit": None,
        "sortable": 1,
        "enabled": 1,
    },
    {
        "column_key": "limit_up_v1.seal_prob",
        "model_id": "limit_up_v1",
        "output_name": "seal_prob",
        "label": "封板概率",
        "display_order": 96,
        "format": "prob",
        "unit": None,
        "sortable": 1,
        "enabled": 1,
    },
)

#: 看板快照表（Runner 取股票池的并集来源，D8）。含固定来源的用户策略表——需要打分；
#: 该表写入链路待外部接口（monitor 拉取 → 先删后插），回放不清空。
BOARD_POOL_TABLES: tuple[str, ...] = (
    "first_board_auction_snapshot",
    "first_board_intraday_snapshot",
    "consecutive_auction_snapshot",
    "consecutive_intraday_snapshot",
    "tipping_mode_snapshot",
    "capacity_mode_snapshot",
    "user_strategy_snapshot",
)

#: 模型文件固定目录约定（D16：``service/models/<model_id>/<version>/``）。
DEFAULT_MODELS_ROOT = "service/models"


class ContractViolation(ValueError):
    """模型输出/命名不符合契约。"""


def check_name(value: str, *, what: str) -> str:
    """校验 model_id / output_name：非空、无 ``.``、长度受限（D25 命名约束）。"""
    if not value or "." in value or len(value.encode("utf-8")) >= MAX_NAME_LEN:
        raise ContractViolation(f"非法 {what}：{value!r}（非空、不含 '.'、< {MAX_NAME_LEN}B）")
    return value


def make_column_key(model_id: str, output_name: str) -> str:
    return f"{check_name(model_id, what='model_id')}.{check_name(output_name, what='output_name')}"


class ModelOutputs(NamedTuple):
    """一次推理的命名输出（≤ MAX_OUTPUTS_PER_MODEL 个数值字段）。"""

    outputs: tuple[tuple[str, float], ...]

    @classmethod
    def from_mapping(cls, values: dict) -> "ModelOutputs":
        """从模型的 dict 输出构造；过滤非数值并强制上限（超限整体拒绝）。"""
        import math

        picked: list[tuple[str, float]] = []
        for name, raw in values.items():
            if name == "ts_code":
                continue
            if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                continue
            value = float(raw)
            if not math.isfinite(value):
                continue
            picked.append((check_name(str(name), what="output_name"), value))
        if len(picked) > MAX_OUTPUTS_PER_MODEL:
            raise ContractViolation(
                f"输出字段数 {len(picked)} 超过上限 {MAX_OUTPUTS_PER_MODEL}"
            )
        return cls(tuple(picked))


def iter_output_names(names: Iterable[str]) -> list[str]:
    return [check_name(str(n), what="output_name") for n in names]
