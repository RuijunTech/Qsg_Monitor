#!/usr/bin/env python3
"""
市场分类监控 CLI —— 实时验证工具

用法：
  cd /home/huajun/ai_projects/Qsg_Monitor/service
  .venv/bin/python ../tools/market_check.py           # 实时模式（接 51567）
  .venv/bin/python ../tools/market_check.py --csv /path/to/tick.csv   # CSV 回放
  .venv/bin/python ../tools/market_check.py --once    # 拉一批 tick 后打印一次退出
  .venv/bin/python ../tools/market_check.py --date 20260909  # 指定 Tushare 昨日数据

分类说明（基于 docs/domain/board-concepts.md）：
  涨停(盘中)   price >= upper_limit（今日盘中触及，可能炸板）
  封板         price >= upper_limit AND bid_v1 > 0
  炸板         曾封板，现在 price < upper_limit
  首板         昨日未涨停 + 今日触板
  连板         昨日涨停 + 今日触板（含一进二/二进三等）
  一进二       昨日 limit_times=1 + 今日触板
  二进三       昨日 limit_times=2 + 今日触板
"""

import argparse
import asyncio
import csv
import os
import re
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Optional

import httpx

# ── 路径 ──────────────────────────────────────────────────────────────
SERVICE_DIR = Path(__file__).parent.parent / "service"
sys.path.insert(0, str(SERVICE_DIR))

from app.quote.codes import to_ts_code
from app.quote.live_json import parse_tick_line
from app.quote.source import parse_tick_row

# ── Tushare ───────────────────────────────────────────────────────────
def load_tushare_token() -> str:
    raw = Path("~/.tushare_token").expanduser().read_text().strip()
    for line in raw.splitlines():
        if line.startswith("TOKEN="):
            return line[6:].strip()
    return raw.strip()


def fetch_prev_limit(trade_date: str) -> dict[str, dict]:
    """拉指定交易日的涨停/炸板数据，返回 {ts_code: row}。"""
    token = load_tushare_token()
    resp = httpx.post("https://api.tushare.pro", json={
        "api_name": "limit_list_d",
        "token": token,
        "params": {"trade_date": trade_date},
        "fields": "ts_code,name,close,pct_chg,limit_times,limit,open_times,first_time,last_time",
    }, timeout=15)
    data = resp.json()["data"]
    fields = data["fields"]
    result = {}
    for row in data["items"]:
        d = dict(zip(fields, row))
        result[d["ts_code"]] = d
    return result


# ── 分类器 ────────────────────────────────────────────────────────────
class MarketClassifier:
    def __init__(self, prev_data: dict[str, dict]):
        """prev_data: 昨日 Tushare limit_list_d，{ts_code: row}。"""
        self.prev = prev_data
        # per-code 状态
        self.limit_cache: dict[str, tuple[float, float]] = {}   # code -> (upper, lower)
        self.was_sealed: dict[str, bool] = {}                    # code -> 上一tick封板状态
        self.ever_sealed: dict[str, bool] = {}                   # code -> 今日曾封板
        self.first_touch_time: dict[str, str] = {}               # code -> 首次触板时间
        self.name_cache: dict[str, str] = {}                     # ts_code -> 名称

        # 当前状态集合
        self.touching:    dict[str, dict] = {}  # 盘中涨停（触板）
        self.sealed:      dict[str, dict] = {}  # 封板
        self.zhaban:      dict[str, dict] = {}  # 炸板（曾封板，现未封）
        self.first_board: dict[str, dict] = {}  # 首板
        self.consecutive: dict[str, dict] = {}  # 连板（≥2板）
        self.yi_er:       dict[str, dict] = {}  # 一进二（昨1板，今触板）
        self.er_san:      dict[str, dict] = {}  # 二进三（昨2板，今触板）

        # 填充昨日名称
        for ts, row in prev_data.items():
            if row.get("name"):
                self.name_cache[ts] = row["name"]

    def process(self, tick) -> None:
        code = tick.code
        ts = to_ts_code(code)
        ul = tick.upper_limit

        # 缓存涨停价
        if ul > 0 and code not in self.limit_cache:
            self.limit_cache[code] = (ul, tick.lower_limit)

        if ul <= 0:
            return

        price   = tick.price
        bid_v1  = getattr(tick, 'bid_v1', 0) or 0
        t       = tick.time

        is_touch  = price >= ul
        is_sealed = is_touch and bid_v1 > 0
        was       = self.was_sealed.get(code, False)

        # 昨日信息
        prev      = self.prev.get(ts, {})
        prev_lt   = prev.get("limit_times")     # 昨日连板天数（None=未涨停）
        prev_lim  = prev.get("limit")           # 昨日状态 'U'/'Z'/None

        entry = {
            "code": code, "ts_code": ts,
            "price": price, "upper_limit": ul,
            "bid_v1": bid_v1, "time": t,
            "pct": round((price / tick.pre_close - 1) * 100, 2) if tick.pre_close > 0 else 0,
            "prev_limit_times": prev_lt,
            "name": self.name_cache.get(ts, ""),
        }

        if is_touch:
            self.touching[code] = entry
            if code not in self.first_touch_time:
                self.first_touch_time[code] = t

            # 首板：昨日未收盘涨停
            if prev_lim != "U":
                self.first_board[code] = entry

            # 连板：昨日收盘涨停
            if prev_lim == "U" and prev_lt and prev_lt >= 2:
                self.consecutive[code] = {**entry, "board_today": prev_lt + 1}
                # 一进二
                if prev_lt == 1:
                    self.yi_er[code] = {**entry, "board_today": 2}
                # 二进三
                elif prev_lt == 2:
                    self.er_san[code] = {**entry, "board_today": 3}
            # 一进二（昨日首板 limit_times=1）
            if prev_lim == "U" and prev_lt == 1:
                self.yi_er[code] = {**entry, "board_today": 2}
                self.consecutive[code] = {**entry, "board_today": 2}

        if is_sealed:
            self.sealed[code] = entry
            self.ever_sealed[code] = True
        else:
            self.sealed.pop(code, None)

        # 炸板：曾封板，现在未封板
        if was and not is_sealed and self.ever_sealed.get(code):
            self.zhaban[code] = {**entry, "zhaban_time": t}

        # 触板但后来不再触板 → 移出 touching
        if not is_touch:
            self.touching.pop(code, None)
            self.first_board.pop(code, None)
            self.consecutive.pop(code, None)
            self.yi_er.pop(code, None)
            self.er_san.pop(code, None)

        self.was_sealed[code] = is_sealed

    def report(self) -> str:
        lines = []
        now = time.strftime("%H:%M:%S")
        lines.append(f"\n{'='*70}")
        lines.append(f"  市场分类快照  {now}   按 Ctrl+C 退出")
        lines.append(f"{'='*70}")

        def fmt_list(title: str, d: dict[str, dict], extra_key: str = "") -> None:
            lines.append(f"\n【{title}】{len(d)} 只")
            lines.append(f"  {'代码':<8} {'名称':<10} {'现价':>7} {'涨幅':>7} {'触板时间':>12} {'昨连板':>6} {extra_key}")
            lines.append("  " + "-"*65)
            for code, e in sorted(d.items(), key=lambda x: x[1].get('time',''), reverse=True):
                ft = self.first_touch_time.get(code, e['time'])
                prev_lt = e.get("prev_limit_times") or "-"
                extra = ""
                if extra_key == "今第N板":
                    extra = f"第{e.get('board_today', '-')}板"
                elif extra_key == "封单(股)":
                    v = e.get("bid_v1", 0)
                    extra = f"{v:,}" if v else "-"
                elif extra_key == "炸板时间":
                    extra = e.get("zhaban_time", "-")
                lines.append(
                    f"  {code:<8} {e['name']:<10} {e['price']:>7.2f} {e['pct']:>+6.1f}%"
                    f"  {ft:>12}  {str(prev_lt):>6}  {extra}"
                )

        fmt_list("盘中涨停（触板，含可能炸板）", self.touching, "封单(股)")
        fmt_list("封板中（有封单维持）",          self.sealed,   "封单(股)")
        fmt_list("炸板（曾封板已打开）",          self.zhaban,   "炸板时间")
        fmt_list("首板（昨日未涨停）",            self.first_board, "封单(股)")
        fmt_list("连板（含一进二/二进三等）",     self.consecutive, "今第N板")
        fmt_list("一进二（昨1板→今2板）",         self.yi_er,    "今第N板")
        fmt_list("二进三（昨2板→今3板）",         self.er_san,   "今第N板")

        return "\n".join(lines)


# ── tick 来源 ─────────────────────────────────────────────────────────
async def stream_live(host="127.0.0.1", port=51567):
    reader, writer = await asyncio.open_connection(host, port)
    try:
        while True:
            raw = await reader.readline()
            if not raw:
                break
            tick = parse_tick_line(raw.decode("utf-8", "replace").rstrip("\n"))
            if tick:
                yield tick
    finally:
        writer.close()


async def stream_csv(csv_path: str):
    with open(csv_path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            if row.get("price") == "price":
                continue  # 跳过重复表头
            tick = parse_tick_row(row)
            if tick:
                yield tick


# ── 主逻辑 ────────────────────────────────────────────────────────────
async def run(args):
    # 确定昨日日期
    prev_date = args.date
    if not prev_date:
        # 默认用最近有数据的交易日（今日收盘前用昨日）
        today_str = time.strftime("%Y%m%d")
        # 简单取昨日（非严格交易日判断，可手动指定 --date）
        import datetime
        d = datetime.date.today() - datetime.timedelta(days=1)
        # 如果今天是周一，昨日是周日，跳回周五
        while d.weekday() >= 5:
            d -= datetime.timedelta(days=1)
        prev_date = d.strftime("%Y%m%d")

    print(f"正在拉取 {prev_date} 涨停数据（Tushare）...")
    prev_data = fetch_prev_limit(prev_date)
    print(f"  昨日（{prev_date}）涨停/炸板记录：{len(prev_data)} 条")
    u_count = sum(1 for v in prev_data.values() if v.get("limit") == "U")
    print(f"  其中收盘涨停（limit='U'）：{u_count} 条")

    clf = MarketClassifier(prev_data)

    # 选择数据源
    if args.csv:
        source = stream_csv(args.csv)
        print(f"CSV 回放模式：{args.csv}")
    else:
        source = stream_live()
        print("实时模式：连接 127.0.0.1:51567")

    print("\n开始接收行情，每 5 秒刷新一次... (Ctrl+C 退出)\n")

    tick_count = 0
    last_print = 0
    start = time.time()
    ONCE_SECONDS = 10  # --once 模式收集多少秒的数据

    try:
        async for tick in source:
            clf.process(tick)
            tick_count += 1

            now = time.time()
            if args.once:
                if now - start >= ONCE_SECONDS:
                    break
                continue

            if now - last_print >= 5:
                # 清屏
                print("\033[2J\033[H", end="")
                print(clf.report())
                print(f"\n  已处理 tick: {tick_count}")
                last_print = now

    except KeyboardInterrupt:
        pass
    finally:
        print("\n\n已停止。")
        print(clf.report())
        print(f"\n  已处理 tick: {tick_count}")


def main():
    parser = argparse.ArgumentParser(description="市场分类 CLI 验证工具")
    parser.add_argument("--date", help="Tushare 前一交易日，如 20260909（默认自动推算）")
    parser.add_argument("--csv", help="CSV 回放文件路径（不指定则连实时行情）")
    parser.add_argument("--once", action="store_true", help="处理一批 tick 后打印一次退出")
    args = parser.parse_args()
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
