"""每日开盘/收盘标准动作检查清单（checklist）。

适用场景：实盘 live + 回放 replay。
- 开盘前：加载 Tushare 前一交易日数据 + 事件数据 + 明确当天日期。
- 收盘后：导出全量 tick + 保存关键时点快照（issue #32 占位）+ 记录异常。

状态持久化到 /nas/qsg_monitor/status/<YYYYMMDD>.checklist.json（轻量级方案）。
异常写日志，告警/前端展示留后续 issue。
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
from dataclasses import dataclass, asdict
from datetime import datetime
from pathlib import Path
from typing import List

logger = logging.getLogger(__name__)

STATUS_DIR = Path("/nas/qsg_monitor/status")
EVENT_STOCKS_DIR = Path("/home/huajun/ai_projects/event-stocks-3d")


@dataclass
class CheckItem:
    """单项检查结果。"""
    name: str
    status: str  # ok | fail | skip
    error: str = ""
    timestamp: str = ""


@dataclass
class Checklist:
    """完整检查清单。"""
    date: str
    stage: str  # open | close
    items: List[CheckItem]
    all_ok: bool
    updated_at: str


def _save(checklist: Checklist) -> None:
    STATUS_DIR.mkdir(parents=True, exist_ok=True)
    path = STATUS_DIR / f"{checklist.date}.{checklist.stage}.json"
    path.write_text(json.dumps(asdict(checklist), ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info("checklist: 已保存 %s", path)


def _item(name: str, status: str, error: str = "") -> CheckItem:
    return CheckItem(name=name, status=status, error=error, timestamp=datetime.now().isoformat())


def run_open_checklist(trade_date: str) -> Checklist:
    """开盘前检查清单：Tushare 前一日数据 + 事件数据 + 日期确认。"""
    items: List[CheckItem] = []

    # 1. 加载 Tushare 前一交易日涨停/跌停
    try:
        from ..market.context import prev_trade_date, load_prev_limit
        prev = prev_trade_date(trade_date)
        if prev:
            load_prev_limit(prev)
            items.append(_item("Tushare昨日涨停/跌停", "ok"))
        else:
            items.append(_item("Tushare昨日涨停/跌停", "fail", "无法计算前一交易日"))
    except Exception as exc:  # noqa: BLE001
        items.append(_item("Tushare昨日涨停/跌停", "fail", str(exc)))

    # 2. 加载全市场股票名称
    try:
        from ..market.context import load_stock_names
        load_stock_names()
        items.append(_item("Tushare股票名称字典", "ok"))
    except Exception as exc:  # noqa: BLE001
        items.append(_item("Tushare股票名称字典", "fail", str(exc)))

    # 3. 重建题材引擎（按 trade_date）
    try:
        from ..market.context import _rebuild_sector_engine
        _rebuild_sector_engine(trade_date)
        items.append(_item("题材引擎重建", "ok"))
    except Exception as exc:  # noqa: BLE001
        items.append(_item("题材引擎重建", "fail", str(exc)))

    # 4. event-stocks-3d git pull
    if EVENT_STOCKS_DIR.exists():
        try:
            result = subprocess.run(
                ["git", "pull", "--ff-only"],
                cwd=EVENT_STOCKS_DIR,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if result.returncode == 0:
                items.append(_item("事件数据更新(event-stocks-3d)", "ok", result.stdout.strip()))
            else:
                items.append(_item("事件数据更新(event-stocks-3d)", "fail", result.stderr.strip()))
        except Exception as exc:  # noqa: BLE001
            items.append(_item("事件数据更新(event-stocks-3d)", "fail", str(exc)))
    else:
        items.append(_item("事件数据更新(event-stocks-3d)", "skip", f"{EVENT_STOCKS_DIR} 不存在"))

    # 5. 当天日期确认（实盘 vs 回放）
    from .. import state as app_state
    ctrl = app_state.quote_control
    actual_mode = ctrl.state.mode if ctrl else "unknown"
    actual_date = ctrl.state.date if ctrl and ctrl.state.date else trade_date
    items.append(_item(
        "当天日期确认",
        "ok",
        f"mode={actual_mode} date={actual_date} (target={trade_date})"
    ))

    all_ok = all(it.status == "ok" for it in items if it.status != "skip")
    checklist = Checklist(
        date=trade_date, stage="open", items=items, all_ok=all_ok,
        updated_at=datetime.now().isoformat(),
    )
    _save(checklist)
    if not all_ok:
        logger.warning("checklist: 开盘前检查未全部通过 date=%s", trade_date)
    return checklist


def run_close_checklist(trade_date: str) -> Checklist:
    """收盘后检查清单：导出全量 tick + 关键时点快照（占位）+ 异常记录。"""
    items: List[CheckItem] = []

    # 1. 导出全量 tick（占位，实际由 cron 调度 export_today_tick.sh）
    csv_dir = Path(f"/nas/qsg_monitor/csv/live-quote/{trade_date}")
    if csv_dir.exists() and any(csv_dir.glob("*.csv")):
        items.append(_item("导出全量tick", "ok", f"已存在 {csv_dir}"))
    else:
        items.append(_item("导出全量tick", "skip", "由 cron 调度 export_today_tick.sh 处理"))

    # 2. 关键时点快照保存（issue #32 占位）
    items.append(_item("关键时点快照保存", "skip", "issue #32 未实现"))

    # 3. 异常记录（检查日志是否有 ERROR）
    log_path = Path(f"/nas/qsg_monitor/logs/backend-{os.getenv('ENV', 'dev')}.log")
    if log_path.exists():
        try:
            lines = log_path.read_text(encoding="utf-8", errors="ignore").splitlines()
            errors = [ln for ln in lines if "ERROR" in ln or "CRITICAL" in ln]
            if errors:
                items.append(_item("异常记录检查", "fail", f"发现 {len(errors)} 条 ERROR/CRITICAL"))
            else:
                items.append(_item("异常记录检查", "ok"))
        except Exception as exc:  # noqa: BLE001
            items.append(_item("异常记录检查", "fail", str(exc)))
    else:
        items.append(_item("异常记录检查", "skip", f"{log_path} 不存在"))

    all_ok = all(it.status == "ok" for it in items if it.status != "skip")
    checklist = Checklist(
        date=trade_date, stage="close", items=items, all_ok=all_ok,
        updated_at=datetime.now().isoformat(),
    )
    _save(checklist)
    if not all_ok:
        logger.warning("checklist: 收盘后检查未全部通过 date=%s", trade_date)
    return checklist
