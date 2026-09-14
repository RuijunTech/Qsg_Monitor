"""信号落盘：把共享内存读出的信号（K线/封板）写入 SQLite 不可变状态表。

复用 Phase 0 的 immutable.db 表结构（见 schema.py）：
- K线信号 → kline_bar 表
- 封板事件 → seal_event 表

信号格式（Rust SignalData JSON）：
- K线:  {"name":"kline_1min","symbol":"600000.SH","ts":ns,"values":[[value,close],[open,..],[high,..],[low,..],[volume,..]]}
- 封板: {"name":"seal","symbol":"600000.SH","ts":ns,"values":[[value,event_code],[first_seal_time,..],[zhaban_count,..],[is_one_word,..]]}
"""

import logging
import sqlite3
from datetime import datetime, timezone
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
    db_path: str = "/nas/qsg_monitor/state/immutable.db",
) -> dict:
    """把信号落盘到 SQLite，返回统计 {kline: n, seal: n}。"""
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    stats = {"kline": 0, "seal": 0}
    try:
        for sig in signals:
            name = sig.get("name", "")
            symbol = sig.get("symbol", "")
            ts = sig.get("ts", 0)
            vals = _values_map(sig)

            if name == "kline_1min":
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
                        0.0,  # seal_amount 暂未从信号输出，占位
                        int(vals.get("is_one_word", 0.0)),
                        "",   # first_touch_time 暂未输出
                        ns_to_time(vals.get("first_seal_time", 0.0)),
                    ),
                )
                stats["seal"] += 1

        conn.commit()
    finally:
        conn.close()
    logger.info("persist signals: kline=%d seal=%d", stats["kline"], stats["seal"])
    return stats
