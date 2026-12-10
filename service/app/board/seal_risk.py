"""封板风险页（``/board/seal-risk``）取数：触板名单 + 封板概率 + 炸板率。

**名单**：当日两张**盘中表**（`first_board_intraday_snapshot` /
`consecutive_intraday_snapshot`）的行并集。表本身已排除北交所与
「竞价涨停 ∧ 开盘即涨停」（一字板/开盘封板），且**只增不删** → 炸板后行仍在。
不套任何封板概率门槛（与看板 0.837383 的入池门槛解耦），全量展示。

**状态**：当前会话取 `SectorEngine` 的 `RealtimeCache`（`main.py` 每 tick 喂，
状态机见 `docs/domain/algorithms.md`）——`first_touch_time / first_seal_time /
seal_state / zhaban_count`；无引擎或非当前会话时回落
`sources.load_seal_status`（tick_cache → stock_status）。

**分数**：`immutable.db.model_score_latest` 两份产出——
- 封板概率 = `admission_output` 指定的准入模型字段（当前 `limit_up_v3.seal_prob`）；
- 炸板率 = enabled 列里 `output_name == seal_open_prob` 的那列（`seal_open`）。

**炸板率只在当前仍封着（``is_sealed``）时返回**：12 维输入全部是「封板后」特征
（封单额 / 成交额对封单的比值 / 撤单与买盘集中度 …），炸板后不再可比；
触板未封/已炸未回封一律 ``None``（前端显示 ``-``）。两个概率条件不同、均**未标定**，
不可互补换算，页面上的说明由前端负责。

**收盘后**：tick 流停止后 sector 实时缓存仍保留当日最终状态，盘中表也在库里，
所以 15:00 之后照常能看（不重启进程即可）。不做历史交易日下拉（见需求确认）。

**静态展示**：页面只在加载时拉一次 ``GET /board/seal-risk``，不订阅 SSE、
不自动刷新（数据时点由返回的 ``updated_at`` 标明）。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from . import sources
from .consecutive_intraday import TABLE as CONSECUTIVE_INTRADAY
from .first_board_intraday import TABLE as FIRST_INTRADAY

#: 名单来源：两张盘中表（互斥：昨日未涨停 / 昨日涨停）。
TABLES: tuple[str, ...] = (FIRST_INTRADAY, CONSECUTIVE_INTRADAY)

#: 封板概率列兜底（registry 未配置 ``admission_output`` 时）。
DEFAULT_SEAL_PROB_KEY = "limit_up_v3.seal_prob"
#: 炸板率的 ``output_name``（模型产出字段，与列配置表一致）。
SEAL_OPEN_OUTPUT = "seal_open_prob"
#: 炸板率列兜底（列配置里找不到时）。
FALLBACK_SEAL_OPEN_KEY = "seal_open.seal_open_prob"

CST = ZoneInfo("Asia/Shanghai")



def _number(value: Any) -> float | None:
    try:
        return float(value) if value is not None and value != "" else None
    except (TypeError, ValueError):
        return None


def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def seal_prob_key() -> str:
    """封板概率列键：准入主模型字段（D19），无配置时用 ``limit_up_v3.seal_prob``。"""
    return sources.load_admission_output() or DEFAULT_SEAL_PROB_KEY


def seal_open_key() -> str:
    """炸板率列键：列配置里 ``output_name == seal_open_prob`` 的那一列。"""
    for row in sources._select(
        "board_model_column", "column_key", "output_name = ?", (SEAL_OPEN_OUTPUT,)
    ):
        key = str(row["column_key"] or "")
        if key:
            return key
    return FALLBACK_SEAL_OPEN_KEY


def _score_values(
    trade_date: str, keys: tuple[str, ...]
) -> dict[str, dict[str, float | None]]:
    """只取本页需要的两个模型字段（

    不用 ``sources.load_model_scores``：它按 **enabled 列配置** 过滤，列配置与
    准入字段不同步时会把炸板率整列取空。这里按 ``model_id.output_name`` 精确匹配。
    """
    wanted = set(keys)
    out: dict[str, dict[str, float | None]] = {}
    for row in sources._select(
        "model_score_latest",
        "ts_code, model_id, output_name, value",
        "trade_date = ?",
        (trade_date,),
    ):
        key = f"{row['model_id']}.{row['output_name']}"
        if key not in wanted:
            continue
        code = str(row["ts_code"])
        out.setdefault(code, {})[key] = _number(row["value"])
    return out


def _table_rows(trade_date: str) -> dict[str, str]:
    """名单：两张盘中表当日行 → ``{ts_code: 首次入池 time}``（表已排 BJ / 一字板）。"""
    out: dict[str, str] = {}
    for table in TABLES:
        for row in sources._select(
            table, "ts_code, time", "trade_date = ?", (trade_date,)
        ):
            code = str(row["ts_code"])
            out.setdefault(code, str(row["time"] or ""))
    return out


def _live_states(trade_date: str) -> dict[str, dict[str, Any]]:
    """当前会话的实时状态（SectorEngine 状态机，每 tick 更新）。

    非当前会话（回放已切日 / 服务还没喂 tick）返回空，由 ``load_seal_status`` 兜底。
    """
    if trade_date != sources.panels_trade_date():
        return {}
    from ..sector import state as sector_state

    engine = getattr(sector_state, "sector_engine", None)
    if engine is None:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for ts_code, rt in engine.all_rt().items():
        out[str(ts_code)] = {
            "touch_time": str(getattr(rt, "first_touch_time", "") or ""),
            "seal_time": str(getattr(rt, "first_seal_time", "") or ""),
            "seal_state": str(getattr(rt, "seal_state", "") or ""),
            "is_sealed": bool(getattr(rt, "is_sealed", False)),
            "price": _number(getattr(rt, "price", None)),
            "pct_chg": _number(getattr(rt, "pct_chg_today", None)),
        }
    return out


def _fallback_states(trade_date: str) -> dict[str, dict[str, Any]]:
    """tick_cache → stock_status 兜底（实时缓存缺该标的时用）。"""
    out: dict[str, dict[str, Any]] = {}
    for ts_code, row in sources.load_seal_status(trade_date).items():
        out[str(ts_code)] = {
            "touch_time": str(row.get("first_touch_time") or ""),
            "seal_time": str(row.get("first_seal_time") or ""),
            "seal_state": str(row.get("seal_state") or ""),
            "is_sealed": _truthy(row.get("is_sealed")),
            "price": _number(row.get("price")),
            "pct_chg": _number(row.get("pct_chg")),
        }
    return out


def build_rows(trade_date: str | None = None) -> list[dict[str, Any]]:
    """组装封板风险行（已按封板概率降序：无分排最后，同分按触板时间/代码）。"""
    date = trade_date or sources.panels_trade_date()
    with sources.read_scope():
        candidates = _table_rows(date)
        if not candidates:
            return []
        names = sources.load_names(date)
        prob_key = seal_prob_key()
        open_key = seal_open_key()
        scores = _score_values(date, (prob_key, open_key))
        live = _live_states(date)
        fallback = _fallback_states(date)

    rows: list[dict[str, Any]] = []
    for ts_code, admitted_time in candidates.items():
        state = live.get(ts_code) or fallback.get(ts_code) or {}
        # 触板时间：状态机优先；都取不到时用表里的首次入池时刻兜底
        # （触板入池的行该时刻 = 首触时刻；分数驱动入池的行仅作 best-effort）。
        touch_time = state.get("touch_time") or admitted_time
        seal_time = state.get("seal_time") or ""
        sealed = bool(state.get("is_sealed"))
        label = state.get("seal_state") or ""
        values = scores.get(ts_code) or {}
        seal_prob = _number(values.get(prob_key))
        rows.append(
            {
                "ts_code": ts_code,
                "code": ts_code.split(".")[0],
                "name": names.get(ts_code) or ts_code.split(".")[0],
                "touch_time": touch_time or None,
                "seal_time": seal_time or None,
                "seal_prob": seal_prob,
                # 炸板率只对「当前仍封着」有语义（见模块文档）
                "seal_open_prob": _number(values.get(open_key)) if sealed else None,
                "seal_state": label,
                "is_sealed": sealed,
                "price": _number(state.get("price")),
                "pct_chg": _number(state.get("pct_chg")),
            }
        )

    rows.sort(
        key=lambda row: (
            row["seal_prob"] is None,
            -(row["seal_prob"] or 0.0),
            row["touch_time"] or "99:99:99",
            row["code"],
        )
    )
    return rows


def build_payload(trade_date: str | None = None) -> dict[str, Any]:
    """一次性快照：``{date, rows, updated_at}``（静态展示，不做实时推送）。"""
    date = trade_date or sources.panels_trade_date()
    return {
        "date": date,
        "rows": build_rows(date),
        "updated_at": datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S"),
    }

