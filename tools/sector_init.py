#!/usr/bin/env python3
"""盘前初始化脚本：构建 TopicWindow + HistCache，写缓存到 /nas/qsg_monitor/。

用法::

    cd /home/huajun/ai_projects/Qsg_Monitor/service
    .venv/bin/python ../tools/sector_init.py
    .venv/bin/python ../tools/sector_init.py --date 20260910
    .venv/bin/python ../tools/sector_init.py --check   # 只检查，不写文件

输出文件（--check 时跳过）::

    /nas/qsg_monitor/sector_topic_window.json
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

# 将 service/ 加入 sys.path，使 tools/ 能直接 import app.*
_SERVICE_DIR = Path(__file__).parent.parent / "service"
sys.path.insert(0, str(_SERVICE_DIR))

from app.sector.hist_cache import HistCache
from app.sector.topic_window import TopicWindow
from app.sector.tushare_client import TushareClient, load_token

NAS_DIR = Path("/nas/qsg_monitor")
WINDOW_FILE = NAS_DIR / "sector_topic_window.json"
HIST_WINDOW_DAYS = 10
HIST_SERIES_DAYS = 5


# ── CLI ───────────────────────────────────────────────────────────────────────


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="题材/股票盘前缓存初始化")
    parser.add_argument(
        "--date",
        default=None,
        metavar="YYYYMMDD",
        help="今日日期（默认：从 trade_cal 获取最近交易日）",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="只检查数据，不写入文件",
    )
    return parser.parse_args()


# ── 日期解析 ──────────────────────────────────────────────────────────────────


def _resolve_today(client: TushareClient, date_arg: str | None) -> str:
    """返回今日交易日 YYYYMMDD。

    --date 指定时直接返回；否则从 trade_cal 查最近一个交易日。
    """
    if date_arg:
        return date_arg
    today_str = datetime.today().strftime("%Y%m%d")
    dates = client.get_trade_dates("20260101", today_str, n=1)
    if not dates:
        raise RuntimeError("无法获取交易日，请检查 Tushare token 或网络")
    return dates[0]


def _get_trade_dates(client: TushareClient, today: str, n: int) -> list[str]:
    """取最近 n 个交易日（含 today），降序。"""
    return client.get_trade_dates("20260101", today, n=n)


# ── 序列化 ────────────────────────────────────────────────────────────────────


def _serialize_topic_window(tw: TopicWindow) -> dict:
    """将 TopicWindow 转为 JSON 兼容字典（set → sorted list）。"""
    return {
        ts: {
            "name":        meta["name"],
            "active":      meta["active"],
            "members":     sorted(meta["members"]),
            "member_meta": meta["member_meta"],
        }
        for ts, meta in tw.topics.items()
    }


# ── 写文件 ────────────────────────────────────────────────────────────────────


def _write_topic_window(tw: TopicWindow) -> None:
    NAS_DIR.mkdir(parents=True, exist_ok=True)
    data = _serialize_topic_window(tw)
    WINDOW_FILE.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"  写入: {WINDOW_FILE}  ({len(data)} 个题材)")


# ── main ──────────────────────────────────────────────────────────────────────


def main() -> None:
    args = _parse_args()

    token  = load_token()
    client = TushareClient(token)

    try:
        today = _resolve_today(client, args.date)
        print(f"今日交易日: {today}")

        trade_dates = _get_trade_dates(client, today, n=HIST_SERIES_DAYS)
        print(f"近{HIST_SERIES_DAYS}交易日: {trade_dates}")

        # ── 1. 题材窗口 ──────────────────────────────────────────────────────
        print(f"\n[1/3] 构建题材窗口（近{HIST_WINDOW_DAYS}天）…")
        tw = TopicWindow.build(client, today=today, window_days=HIST_WINDOW_DAYS)
        active = tw.active_topics()
        print(f"  总题材: {len(tw.topics)}  今日活跃: {len(active)}")

        # ── 2. 历史缓存 ──────────────────────────────────────────────────────
        limit_date = trade_dates[1] if len(trade_dates) > 1 else trade_dates[0]
        print(f"\n[2/3] 构建历史缓存（昨日={limit_date}）…")
        hc = HistCache.build(client, trade_dates=trade_dates, limit_date=limit_date)
        print(f"  股票数: {len(hc.data)}")

        # ── 3. 流通市值映射（仅统计，实际写入由 engine 在运行时构建）───────────
        float_mv_map = {ts: h.float_mv for ts, h in hc.data.items()}
        print(f"\n[3/3] 流通市值映射: {len(float_mv_map)} 只")

        # ── 写出 ─────────────────────────────────────────────────────────────
        if args.check:
            print("\n[check 模式] 数据验证通过，未写入文件")
        else:
            print("\n写入缓存文件…")
            _write_topic_window(tw)
            print("\n初始化完成 ✓")

    finally:
        client.close()


if __name__ == "__main__":
    main()
