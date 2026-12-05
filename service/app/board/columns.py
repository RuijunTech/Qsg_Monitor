"""看板列契约：13 列的「从哪取、谁产出」单一事实来源。

与 ``docs/design/board/board-contract.md`` §1/§2 保持一致，
``tests/test_board_columns.py`` 逐列比对 §1/§2（列名顺序、label、按表差异标记），
任一侧改动都会让测试失败。

单位约定：所有金额列（amount / float_mv / auction_amount）均为**元**（前端按 1e8 显示「亿」）。

0 与 null：0 是合法值（平盘涨幅、尚无成交额），**缺失必须留空**（响应里为 null、
前端显示 ``-``）。落库端不得用 0.0 兜底缺字段（见契约 §3「0 与 null 语义」）。
"""
from __future__ import annotations

from dataclasses import dataclass

# ── 产出方（owner）标识 ────────────────────────────────────────────────────────

SEAL_SIGNAL = "因子链 tick 出口（首次入池 tick；不依赖封板状态机）"
MARKET_SNAPSHOT = "因子链 tick 出口（tick_cache）"
AGGREGATION_INTRADAY = "因子链 tick 出口（tick_cache 实时值）/ 历史 stock_status 事件时点值"
TOPIC_ENGINE = "题材引擎 SectorEngine.topic_window"
EVENT_DB = "外部事件库 events.db"
LU_DESC = "Tushare limit_list_ths 涨停池 / kpl_list（盘前落库）"
PREV_LIMIT = "Tushare limit_list_d（盘前落库）"
STOCK_BASIC = "Tushare stock_basic（盘前落库）"
DAILY_BASIC = "Tushare daily_basic 日频"
AUCTION_SNAPSHOT = "09:25 竞价快照（auction_limit）"
STRATEGY_TASK = "策略计算任务（runner / 旧进程内 limit_up_v1）"
DERIVED_FROM_SOURCE = "各来源主键派生（ts_code → 6 位）"

# 按表差异标注（与 docs/design/board/board-contract.md §2「按表差异」列一致）
SAME_FOR_ALL_TABLES = "6 表相同"
PER_TABLE_TIME = "按表：time_source=auction 的竞价表取 auction_limit.time；time_source=seal 的其余 4 表取首次入池 tick 时间"
PER_TABLE_PCT_CHG = "按表：仅 time_source=auction 的竞价表在盘中值缺失时降级用 auction_pct；盘中表保持 null"
PER_TABLE_SCORE = "6 表共用：runner 模式读 release_id 非空行（取最新 activation_seq）；in_process 模式读 strategy_id=limit_up_v1"
PER_TABLE_SEAL_PROB = "6 表共用：与 score 同一来源行"


@dataclass(frozen=True)
class ColumnSpec:
    """单列契约。

    Attributes:
        field:    响应字段名（前端 BoardRow 同名字段）。
        label:    界面展示名。
        producer: 产出方（谁负责生成该值）。
        store:    载体/读取路径。
        missing:  取不到时的行为（``null`` 一律在前端显示 ``-``）。
        per_table: 取值是否随所属策略表变化；``SAME_FOR_ALL_TABLES`` 表示 6 表逻辑一致。
    """

    field: str
    label: str
    producer: str
    store: str
    missing: str = "null（前端显示 -）"
    per_table: str = SAME_FOR_ALL_TABLES


COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec("time", "时间", SEAL_SIGNAL, "immutable.db.<table>.time（首次入池 tick；竞价表为 09:25 竞价 tick）；不再取 first_seal_time/first_touch_time", per_table=PER_TABLE_TIME),
    ColumnSpec("topics", "概念", TOPIC_ENGINE, "topic_window 题材名（候选取前 5，按 hot_num 取前 3）", "手工补录 service/data/manual_topics.csv（一行一只，覆盖 events.db.layer）→ 降级 events.db.layer（占位符按 NULL）→ 降级同花顺概念（ths_member，泛标签过滤，按 events.reason 相关度重排，最多 3 个；无概念时用行业）→ 仍无 → []（前端显示 -）"),
    ColumnSpec("reason", "异动原因", LU_DESC, "immutable.db.stock_basic.lu_desc（Tushare limit_list_ths 涨停池 → kpl_list，盘前落库）", "降级 events.db.reason；仍无 → null（前端显示 -）"),
    ColumnSpec("code", "代码", DERIVED_FROM_SOURCE, "各来源 ts_code → 6 位代码", "无代码则整行丢弃"),
    ColumnSpec("name", "名称", STOCK_BASIC, "immutable.db.stock_basic.name", "降级 market_state.stock_names → daily_limit.name；仍无 → 6 位代码"),
    ColumnSpec("pct_chg", "涨幅", AGGREGATION_INTRADAY, "tick_cache pct_chg（因子链 stdout，仅当前会话、每 tick）；无实时值/无可用价时回落 immutable.db.stock_status.pct_chg（历史事件时点值）", "竞价表降级同源的竞价涨幅；否则 null", PER_TABLE_PCT_CHG),
    ColumnSpec("amount", "金额", MARKET_SNAPSHOT, "tick_cache amount（因子链 stdout 的 tick acc_turover，元，仅当前会话）", "null（历史日期无实时值 → null）"),
    ColumnSpec("float_mv", "流值", DAILY_BASIC,
               "当日：daily_basic.float_share × 最新价 现算（circ_mv 盘中未发布）；无股本/无现价回落基准日 circ_mv；历史日期用当日 circ_mv（万元 → 元）"),
    ColumnSpec("price", "最新价", AGGREGATION_INTRADAY, "tick_cache price（因子链 stdout，仅当前会话、每 tick）；无实时值/无可用价时回落 immutable.db.stock_status.price（历史事件时点值）", "null（非正价格按缺失处理 → null）"),
    ColumnSpec("auction_pct", "竞价涨幅", AUCTION_SNAPSHOT, "immutable.db.auction_limit.pct_chg（09:25 撮合价 vs 昨收）"),
    ColumnSpec("auction_amount", "竞价金额", AUCTION_SNAPSHOT, "immutable.db.auction_limit.amount（09:25 累计成交额，元）"),
)

FIELDS: tuple[str, ...] = tuple(column.field for column in COLUMNS)

# 资讯组表格使用的列（「新闻事件」列替代「异动原因」）
NEWS_FIELD = "news"

# ── 多模型动态列（D18）：基础 11 列 + DB 模型列 → 全量 columns 响应 ───────────

#: 基础列的展示序（§6.1，与前端 COLS 一致）：display_order = 10,20,…,110。
#: 「异动原因/新闻事件」在 payload 里的 key 是 ``content``（行字段仍是 reason/news，
#: 由前端按分组切换渲染）。
_BASE_ORDER: tuple[tuple[str, str, bool], ...] = (
    ("time", "时间", True),
    ("code", "代码", True),
    ("name", "名称", True),
    ("price", "最新价", True),
    ("pct_chg", "涨幅", True),
    ("auction_pct", "竞价涨幅", True),
    ("auction_amount", "竞价金额", True),
    ("amount", "金额", True),
    ("float_mv", "流值", True),
    ("topics", "概念", True),
    ("content", "异动原因", False),
)

#: 行数据里继续携带的兼容键（旧 drawer/测试）；权威数据在 model_values。
LEGACY_ROW_FIELDS: tuple[str, ...] = ("score", "seal_prob")

#: 行字段下界 = 基础列 + 兼容键（六张表测试用 set(FIELDS) <= set(row) 检查）。
ROW_FIELDS: tuple[str, ...] = FIELDS + LEGACY_ROW_FIELDS


def _base_columns_payload() -> list[dict]:
    """基础列的响应形态（§6.4）：不带 format（渲染器按 key 内置）。"""
    return [
        {"key": key, "label": label, "base": True,
         "display_order": (index + 1) * 10, "sortable": sortable}
        for index, (key, label, sortable) in enumerate(_BASE_ORDER)
    ]


def panels_columns(seal_prob_label: str | None = None) -> list[dict]:
    """全量列序（D18）：基础列（代码定义）+ 模型列（DB 驱动），按 display_order 排序。

    同值按 column_key 字典序稳定排序；模型列带 format/unit（词表见 §5.5）。

    ``seal_prob_label``：历史视图中封板概率实际用了旧模型时，把准入列的名字
    改成「封板概率(v2)」等（见 ``_snapshot_common.build_rows`` 的兜底链）。
    """
    from . import sources

    merged = _base_columns_payload() + sources.load_model_columns()
    if seal_prob_label:
        admission = sources.load_admission_output()
        for col in merged:
            if admission and col["key"] == admission:
                col["label"] = seal_prob_label
    merged.sort(key=lambda col: (int(col["display_order"]), str(col["key"])))
    return merged
NEWS_STORE = "events.db.title（缺失回落 topic_name），截断 28 字 + 事件距今标签"
