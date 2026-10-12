"""信号落盘：把共享内存读出的信号（K线/封板）写入 SQLite 不可变状态表。

复用 Phase 0 的 immutable.db 表结构（见 schema.py）：
- K线信号 → kline_bar 表
- 封板事件 → seal_event 表

信号格式（Rust SignalData JSON）：
- K线:  {"name":"kline_1min","symbol":"600000.SH","ts":ns,"values":[[value,close],[open,..],[high,..],[low,..],[volume,..]]}
- 封板: {"name":"seal","symbol":"600000.SH","ts":ns,"values":[[value,event_code],[first_seal_time,..],[zhaban_count,..],[is_one_word,..]]}
"""

import logging
import os
import sqlite3
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# event_code → 事件类型
SEAL_EVENT_TYPE = {1.0: "first_seal", 2.0: "zhaban", 3.0: "reseal"}


def ns_to_time(ns: float) -> str:
    """纳秒时间戳 → 'HH:MM:SS'（Asia/Shanghai 由调用方保证，这里用 UTC+8 固定偏移）。"""
    if ns <= 0:
        return ""
    secs = ns / 1_000_000_000
    dt = datetime.fromtimestamp(secs, tz=timezone.utc)
    # 假设 ts 已是 Asia/Shanghai 的纳秒（hlib data_time 语义），这里直接取时分秒
    return dt.strftime("%H:%M:%S")


def _values_map(sig: dict) -> dict:
    """把 SignalData 的 values 列表转成 {字段: 值}。"""
    return {k: v for k, v in sig.get("values", [])}


def persist_signals(
    signals: list[dict],
    trade_date: str,
    db_path: Optional[str] = None,
    *,
    persist_kline: bool = True,
) -> dict:
    """把信号落盘到 SQLite，返回统计 {kline: n, seal: n}。

    ``persist_kline=False`` 时跳过 ``kline_bar`` 落库（回放模式：历史 K 线服务内无读者，
    且会覆盖 live 当日已落好的数据）；``seal_event`` / ``stock_status`` 始终落库。
    """
    # 默认库路径优先取环境变量 IMMUTABLE_DB（与 persist_bootstrap/persist_strategy 一致），
    # 否则 dev/多实例会把信号写进生产库（或就地因无权限而失败）。
    db_path = db_path or os.getenv("IMMUTABLE_DB", "/nas/qsg_monitor/state/immutable.db")
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30)
    stats = {"kline": 0, "seal": 0}
    try:
        for sig in signals:
            name = sig.get("name", "")
            symbol = sig.get("symbol", "")
            ts = sig.get("ts", 0)
            vals = _values_map(sig)

            if name == "kline_1min":
                if not persist_kline:
                    continue  # 回放：跳过 K 线落库（见 persist_kline 说明）
                conn.execute(
                    "INSERT OR REPLACE INTO kline_bar "
                    "(trade_date, ts_code, timeframe, bar_time, open, high, low, close, volume) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        trade_date,
                        symbol,
                        "1min",
                        ns_to_time(ts),
                        vals.get("open", 0.0),
                        vals.get("high", 0.0),
                        vals.get("low", 0.0),
                        vals.get("value", 0.0),  # value 字段是 close
                        vals.get("volume", 0.0),
                    ),
                )
                stats["kline"] += 1

            elif name == "seal":
                event_code = vals.get("value", 0.0)
                zhaban = int(vals.get("zhaban_count", 0.0))
                is_one_word = int(vals.get("is_one_word", 0.0))
                seal_amount = vals.get("seal_amount", 0.0)
                first_touch = ns_to_time(vals.get("first_touch_time", 0.0))
                first_seal = ns_to_time(vals.get("first_seal_time", 0.0))
                # seal_state 标签：首封 / 炸板×N / 回封(炸N次)
                if event_code == 1.0:
                    seal_state = "首封"
                elif event_code == 2.0:
                    seal_state = f"炸板×{zhaban}"
                elif event_code == 3.0:
                    seal_state = f"回封(炸{zhaban}次)"
                else:
                    seal_state = ""

                # 1. 事件追加（不可变）
                conn.execute(
                    "INSERT INTO seal_event "
                    "(trade_date, ts_code, event_type, event_time, seal_amount,"
                    " is_one_word, first_touch_time, first_seal_time) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        trade_date,
                        symbol,
                        SEAL_EVENT_TYPE.get(event_code, "unknown"),
                        ns_to_time(ts),
                        seal_amount,
                        is_one_word,
                        first_touch,
                        first_seal,
                    ),
                )
                # 2. 最新状态 UPSERT（可变状态，前端读此表）
                conn.execute(
                    "INSERT OR REPLACE INTO stock_status "
                    "(trade_date, ts_code, price, pct_chg, upper_limit, lower_limit, pre_close,"
                    " open, high, low, bid_p1, bid_v1, ask_p1, ask_v1, is_sealed, seal_state,"
                    " seal_amount, pending_vol_spread, first_touch_time, first_seal_time,"
                    " zhaban_count, is_one_word, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        trade_date,
                        symbol,
                        vals.get("price", 0.0),
                        vals.get("pct_chg", 0.0),
                        vals.get("upper_limit", 0.0),
                        vals.get("lower_limit", 0.0),
                        vals.get("pre_close", 0.0),
                        vals.get("open", 0.0),
                        vals.get("high", 0.0),
                        vals.get("low", 0.0),
                        vals.get("bid_p1", 0.0),
                        vals.get("bid_v1", 0.0),
                        vals.get("ask_p1", 0.0),
                        vals.get("ask_v1", 0.0),
                        1 if event_code in (1.0, 3.0) else 0,  # 首封/回封=封板，炸板=开板
                        seal_state,
                        seal_amount,
                        vals.get("pending_vol_spread", 0.0),
                        first_touch,
                        first_seal,
                        zhaban,
                        is_one_word,
                        datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(),
                    ),
                )
                stats["seal"] += 1

        conn.commit()
    finally:
        conn.close()
    logger.info("persist signals: kline=%d seal=%d", stats["kline"], stats["seal"])
    return stats
