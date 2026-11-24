"""因子输入 / 分数输出契约（控制面与 Runner 共用唯一来源）。

设计决策（见设计文 §0）：
- D1：缺失因子填 `0.0` 后仍调用 `predict(..., skip_invalid=True)`，
  因此 `missing_ratio` 是主判据、`invalid_output_ratio` 只是兜底；
- 因子顺序即加载顺序，也是 Runner 组装输入的列顺序，必须与因子 manifest 一致；
- 分数帧业务 key 固定 `(trade_date, ts_code)`，同 key 保留最新。

这里只放**契约常量与结构**，不放阈值（阈值属验证逻辑，见 `verification.py`）。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Iterable, Mapping, Protocol

# ── schema 版本 ──────────────────────────────────────────────────────────────
#: 因子表/因子 manifest 的 schema 版本（hlib 写端与 Python 读端共同遵守）。
FACTOR_SCHEMA_VERSION = 4
#: Runner 送给 `.pyz` 的输入契约版本。
SCORE_INPUT_SCHEMA_VERSION = 4
#: 分数共享内存帧的 schema 版本。
SCORE_OUTPUT_SCHEMA_VERSION = 1

#: 因子 manifest / score manifest / release 文件的格式版本（JSON 结构本身）。
FACTOR_MANIFEST_FORMAT_VERSION = 1
SCORE_MANIFEST_FORMAT_VERSION = 1

# ── 因子清单 ────────────────────────────────────────────────────────────────
#: 8 个因子的规范名称，**顺序即加载顺序、也是 Runner 输入列顺序**。
#: 与 `qsg-signal-live` 启动时加载的 `.so` 一一对应（84 特征模型使用的新一代信号集：
#: 撤单类出**比率**、新增竞价试盘 f5 与竞价平稳度 f6、去掉 amount/tw 两支）。
#: 旧的 `limit_up_cancel`（原始计数/金额）已由 `limit_up_cancel_v4`（比率）取代 ——
#: 两者信号名不同，误指向旧段会取不到列而不是静默读到错误的口径。
FACTOR_NAMES: tuple[str, ...] = (
    "limit_up_time",
    "limit_up_cancel_v4",
    "limit_up_strength",
    "limit_up_jump",
    "limit_up_momentum",
    "auction_cancel",
    "f5_probe",
    "f6_auction",
)

FACTOR_COUNT = len(FACTOR_NAMES)
FACTOR_ORDER: Mapping[str, int] = {name: i for i, name in enumerate(FACTOR_NAMES)}

#: 缺失因子的填充值（决策 D1：填 0，不用 NaN，避免 xgboost 直接丢行）。
FACTOR_MISSING_FILL_VALUE = 0.0
#: 无论缺失多少都保持 `skip_invalid=True`（决策 D1）。
PREDICT_SKIP_INVALID = True

# ── 分数输出契约 ────────────────────────────────────────────────────────────
#: 业务 key：同 key 只保留最新结果。
SCORE_BUSINESS_KEY: tuple[str, ...] = ("trade_date", "ts_code")


@dataclass(frozen=True)
class ScoreField:
    """分数帧字段定义（逻辑类型；二进制布局由分数段实现决定）。"""

    name: str
    type: str
    required: bool = True


#: 分数帧字段，顺序即序列化顺序（设计 §5.4）。
SCORE_FRAME_FIELDS: tuple[ScoreField, ...] = (
    ScoreField("seq", "int"),
    ScoreField("release_id", "str"),
    ScoreField("task_id", "str"),
    ScoreField("strategy_id", "str"),
    ScoreField("trade_date", "str"),
    ScoreField("ts_code", "str"),
    ScoreField("score", "float"),
    ScoreField("seal_prob", "float"),
    ScoreField("input_ts", "float"),
    ScoreField("produced_at", "float"),
)

SCORE_FRAME_FIELD_NAMES: tuple[str, ...] = tuple(f.name for f in SCORE_FRAME_FIELDS)

#: Runner 每 5 秒全量重发一次内存中的最新结果（设计 §5.4）。
SCORE_RESEND_INTERVAL_S = 5.0
#: 分数段达到 80% 容量时申请新段（设计 §5.4）。
SCORE_SEGMENT_SWITCH_RATIO = 0.8

#: 默认 `.pyz` 入口与模型目录（manifest 可覆盖）。
DEFAULT_SCORE_ENTRY = "limit_up:load_model"
DEFAULT_MODEL_PATH = "model"

# ── 验证阈值（设计 §7.3 / §7.5）──────────────────────────────────────────────
MISSING_RATIO_MAX = 0.05
INVALID_OUTPUT_RATIO_MAX = 0.01
P95_LATENCY_MAX_MS = 2000.0
RESOURCE_USAGE_MAX = 0.80
FRESHNESS_MAX_MS = 10000.0
MIN_CONSECUTIVE_NONEMPTY_ROUNDS = 3
VALIDATION_WINDOW_MAX_S = 1800.0
CONFIRM_TIMEOUT_S = 1800.0


class ContractError(ValueError):
    """契约不满足（因子顺序/数量不符、字段缺失等）。"""

    def __init__(self, errors: Iterable[str]) -> None:
        self.errors = list(errors)
        super().__init__("; ".join(self.errors))


def check_factor_order(names: Iterable[str]) -> list[str]:
    """校验因子名序列，返回错误列表（空列表即合法）。

    规则：数量、集合、顺序都必须与 :data:`FACTOR_NAMES` 完全一致。
    """
    got = list(names)
    if got == list(FACTOR_NAMES):
        return []
    missing = [n for n in FACTOR_NAMES if n not in got]
    unknown = [n for n in got if n not in FACTOR_ORDER]
    duplicated = sorted({n for n in got if got.count(n) > 1})
    errors: list[str] = []
    if missing:
        errors.append(f"缺少因子：{', '.join(missing)}")
    if unknown:
        errors.append(f"未知因子：{', '.join(unknown)}")
    if duplicated:
        errors.append(f"重复因子：{', '.join(duplicated)}")
    if not errors:
        errors.append(
            "因子顺序不符：" + " → ".join(got) + "（期望 " + " → ".join(FACTOR_NAMES) + "）"
        )
    return errors


def require_factor_order(names: Iterable[str]) -> None:
    """同 :func:`check_factor_order`，不合法时抛 :class:`ContractError`。"""
    errors = check_factor_order(names)
    if errors:
        raise ContractError(errors)


class ScoreFrameLike(Protocol):
    """结构类型：任何带契约字段属性的对象都可被 :func:`score_frame_to_dict` 处理。"""

    seq: int
    release_id: str
    task_id: str
    strategy_id: str
    trade_date: str
    ts_code: str
    score: float
    seal_prob: float
    input_ts: float
    produced_at: float


def score_frame_to_dict(frame: ScoreFrameLike) -> dict:
    """分数帧对象 → 普通 dict（按契约字段顺序）。"""
    return {name: getattr(frame, name) for name in SCORE_FRAME_FIELD_NAMES}


def score_field_types() -> dict[str, str]:
    """字段名 → 逻辑类型（前端/测试断言用）。"""
    return {f.name: f.type for f in SCORE_FRAME_FIELDS}


def as_contract_json() -> dict:
    """契约快照（写入 release 元数据 / 对外展示，便于排查版本不一致）。"""
    return {
        "factor_schema_version": FACTOR_SCHEMA_VERSION,
        "score_input_schema_version": SCORE_INPUT_SCHEMA_VERSION,
        "score_output_schema_version": SCORE_OUTPUT_SCHEMA_VERSION,
        "factors": list(FACTOR_NAMES),
        "score_business_key": list(SCORE_BUSINESS_KEY),
        "score_frame_fields": [asdict(f) for f in SCORE_FRAME_FIELDS],
    }
