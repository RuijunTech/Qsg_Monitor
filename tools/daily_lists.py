#!/usr/bin/env python3
"""
daily_lists.py — 当日关键股票列表 CLI，按板块分列输出，供人工核对。

六个列表：
  L1  9:20 竞价涨停    集合竞价 09:20:xx 分钟内 bid_p1 >= upper_limit
  L2  9:25 竞价涨停    集合竞价 09:25:xx 分钟内 bid_p1 >= upper_limit
  L3  9:30 开盘即涨停  09:30:xx 首 tick open >= upper_limit
  L4  全天曾触板       任意 price >= upper_limit 或集合竞价 bid_p1 >= upper_limit
  L5  昨日涨停         Tushare limit_list_d，limit='U'
  L6  昨日跌停         Tushare limit_list_d，limit='D'

板块分类与规则差异：
  SH主板   60xxxx          涨跌幅 ±10%    集合竞价 09:15–09:25
  SZ主板   000/001/002/003 涨跌幅 ±10%    集合竞价 09:15–09:25
  创业板   300/301         涨跌幅 ±20%    集合竞价 09:15–09:25（整个窗口均有效）
  科创板   688/689         涨跌幅 ±20%    集合竞价 09:15–09:25（整个窗口均有效）
  ST/＊ST  各板均有        涨跌幅 ±5%     代码名称含 ST

集合竞价判断规则（已验证）：
  - 集合竞价期间 price=0，成交量不增加，用 bid_p1 >= upper_limit 判断涨停意向
  - 主板在 9:20–9:25 分钟内竞价挂涨停单较集中
  - 创业板/科创板从 9:15 起即有竞价涨停挂单，9:20/9:25 同样适用
  - bid_v1 单位：股（原始 int32，读取时 & 0xFFFFFFFF 处理溢出）
  - upper_limit 必须从 tick 读取，不得自算（分红/进位规则导致偏差）

用法：
  cd /home/huajun/ai_projects/Qsg_Monitor/service
  .venv/bin/python ../tools/daily_lists.py \\
      --csv /tmp/data/tick/tick.csv \\
      --date 20260909

  # 只看 L1/L2（竞价涨停）
  .venv/bin/python ../tools/daily_lists.py \\
      --csv /tmp/data/tick/tick.csv \\
      --date 20260909 --list L1,L2

  # 输出到文件
  .venv/bin/python ../tools/daily_lists.py \\
      --csv /tmp/data/tick/tick.csv \\
      --date 20260909 > /tmp/daily_lists_20260910.txt
"""

import argparse
import csv
import sys
from collections import defaultdict
from pathlib import Path

import httpx

# ── 板块分类 ──────────────────────────────────────────────────────────
BOARDS = ["SH主板", "SZ主板", "创业板", "科创板"]


def classify_board(code: str) -> str:
    if code.startswith("688") or code.startswith("689"):
        return "科创板"
    if code.startswith("300") or code.startswith("301"):
        return "创业板"
    if code.startswith("6"):
        return "SH主板"
    if code[:3] in ("000", "001", "002", "003"):
        return "SZ主板"
    return "其他"


# ── Tushare ───────────────────────────────────────────────────────────
def load_token() -> str:
    for line in Path("~/.tushare_token").expanduser().read_text().splitlines():
        if line.startswith("TOKEN="):
            return line[6:].strip()
    raise ValueError("未找到 TUSHARE_TOKEN")


def fetch_limit_list(trade_date: str) -> dict[str, dict]:
    token = load_token()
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
        result[d["ts_code"].split(".")[0]] = d
    return result


# ── 单次全量扫描 ──────────────────────────────────────────────────────
def scan(csv_path: str) -> dict:
    """
    单次扫描全量 tick CSV，同时收集 L1/L2/L3/L4 的数据。
    返回包含四个 dict 的结构，每个 dict: {code: info_dict}
    """
    # 每只股票在各时间窗口内的最新 tick（最接近窗口末）
    win_920: dict[str, dict] = {}   # 09:20:xx 分钟内最新有涨停挂单的 tick
    win_925: dict[str, dict] = {}   # 09:25:xx
    first_930: dict[str, dict] = {} # 09:30:xx 首条 tick
    ever_touch: dict[str, dict] = {}# 全天任意时刻曾触板

    seen_930: set[str] = set()

    total = 0
    with open(csv_path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            if row.get("price") == "price":
                continue
            total += 1

            code = row["code"]
            t    = row["time"]

            try:
                price    = float(row["price"])
                ul       = float(row["upper_limit"])
                bid_p1   = float(row["bid_p1"])
                bid_v1   = int(float(row["bid_v1"])) & 0xFFFFFFFF
                ask_p1   = float(row.get("ask_p1") or 0)
                ask_v1   = int(float(row.get("ask_v1") or 0)) & 0xFFFFFFFF
                pre_close = float(row["pre_close"])
                open_px  = float(row["open"])
            except (ValueError, KeyError):
                continue

            if ul <= 0 or pre_close <= 0:
                continue

            board  = classify_board(code)
            up_pct = round((ul / pre_close - 1) * 100, 2)
            # 集合竞价：price=0，触板用 bid_p1
            intraday_touch = price >= ul
            auction_touch  = (price == 0 and bid_p1 >= ul)
            any_touch      = intraday_touch or auction_touch

            entry_base = dict(
                code=code, board=board,
                price=price, bid_p1=bid_p1, bid_v1=bid_v1,
                ask_p1=ask_p1, ask_v1=ask_v1,
                ul=ul, pre_close=pre_close, open_px=open_px,
                up_pct=up_pct, time=t,
            )

            # L1: 09:20:xx 分钟窗口，bid_p1 >= ul
            if t.startswith("09:20:") and bid_p1 >= ul:
                win_920[code] = entry_base  # 持续覆盖取该分钟最新

            # L2: 09:25:xx 分钟窗口，bid_p1 >= ul
            if t.startswith("09:25:") and bid_p1 >= ul:
                win_925[code] = entry_base

            # L3: 09:30:xx 首 tick，open >= ul（开盘即涨停）
            if t.startswith("09:30:") and code not in seen_930:
                seen_930.add(code)
                if open_px >= ul:
                    first_930[code] = entry_base

            # L4: 全天曾触板（记录首次）
            if any_touch and code not in ever_touch:
                ever_touch[code] = entry_base

    print(f"  扫描完成：{total:,} 条 tick", file=sys.stderr)
    return dict(win_920=win_920, win_925=win_925,
                first_930=first_930, ever_touch=ever_touch)


# ── 格式化 ────────────────────────────────────────────────────────────
SEP  = "─" * 76
SEP2 = "═" * 76

def fmt_vol(v: int) -> str:
    if v >= 100_000_000: return f"{v/1_0000_0000:.1f}亿"
    if v >= 10_000:      return f"{v/10_000:.0f}万 "
    return f"{v}  "


def print_board_section(board: str, rows: list[dict], col_defs: list[tuple]) -> None:
    """打印单个板块的行列表。"""
    tag = {
        "SH主板": "[SH主板 ±10%]",
        "SZ主板": "[SZ主板 ±10%]",
        "创业板":  "[创业板 ±20%]",
        "科创板":  "[科创板 ±20%]",
    }.get(board, f"[{board}]")

    print(f"  {tag}  {len(rows)} 只")
    if not rows:
        print("    （无）")
        return

    # 表头
    hdr = f"    {'代码':<8} {'名称':<9}"
    for _, title, width in col_defs:
        hdr += f" {title:>{width}}"
    print(hdr)
    print("    " + "─" * 68)

    for r in sorted(rows, key=lambda x: x.get("time", "")):
        name = r.get("name", "")
        line = f"    {r['code']:<8} {name:<9}"
        for key, _, width in col_defs:
            v = r.get(key, "")
            if key in ("bid_v1", "ask_v1"):
                s = fmt_vol(int(v)) if v else "-"
            elif isinstance(v, float):
                s = f"{v:.4f}"
            else:
                s = str(v) if v else "-"
            line += f" {s:>{width}}"
        print(line)
    print()


def print_list_header(lid: str, title: str, total: int, note: str = "") -> None:
    print(f"\n{SEP2}")
    print(f"  {lid}  {title}  合计 {total} 只")
    if note:
        print(f"  ※ {note}")
    print(SEP2)


# ── 主流程 ────────────────────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser(description="当日关键股票列表（按板块分列）")
    parser.add_argument("--csv", default="/tmp/data/tick/tick.csv")
    parser.add_argument("--date", required=True,
                        help="前一交易日（Tushare L5/L6 数据），如 20260909")
    parser.add_argument("--list", default="L1,L2,L3,L4,L5,L6",
                        help="要输出的列表，逗号分隔")
    args = parser.parse_args()

    want = set(args.list.upper().split(","))

    # ── Tushare 昨日数据 ─────────────────────────────────────────────
    print(f"[Tushare] 拉取 {args.date} 涨跌停数据...", file=sys.stderr)
    prev_all  = fetch_limit_list(args.date)
    prev_up   = {k: v for k, v in prev_all.items() if v.get("limit") == "U"}
    prev_down = {k: v for k, v in prev_all.items() if v.get("limit") == "D"}
    # 名称映射
    name_map  = {k: v.get("name", "") for k, v in prev_all.items()}
    print(f"  昨日涨停 {len(prev_up)} 只  跌停 {len(prev_down)} 只", file=sys.stderr)

    # ── 扫描 tick ────────────────────────────────────────────────────
    print(f"[扫描] {args.csv} ...", file=sys.stderr)
    data = scan(args.csv)
    win_920   = data["win_920"]
    win_925   = data["win_925"]
    first_930 = data["first_930"]
    ever_touch = data["ever_touch"]

    # 补名称（tick 里没有名称，从 Tushare 取）
    for d in [win_920, win_925, first_930, ever_touch]:
        for code, row in d.items():
            row["name"] = name_map.get(code, "")

    print(file=sys.stderr)

    # ══════════════════════════════════════════════════════════════════
    print(f"\n{SEP2}")
    print(f"  当日股票列表汇总  tick={args.csv}")
    print(f"  昨日基准日期: {args.date}")
    print(SEP2)

    # ── L1: 9:20 竞价涨停 ────────────────────────────────────────────
    if "L1" in want:
        by_board = defaultdict(list)
        for code, r in win_920.items():
            by_board[r["board"]].append(r)

        print_list_header(
            "【L1】", "9:20 分钟竞价涨停", len(win_920),
            "集合竞价 09:20:xx 末尾时刻 bid_p1 >= upper_limit"
            "；price=0 表示尚未开盘，bid_p1 为申报价",
        )
        col_defs = [
            ("bid_p1",  "竞价申报价", 10),
            ("ul",      "涨停价",    10),
            ("up_pct",  "涨幅%",      7),
            ("bid_v1",  "买一挂单",   10),
        ]
        for b in BOARDS:
            print_board_section(b, by_board.get(b, []), col_defs)

    # ── L2: 9:25 竞价涨停 ────────────────────────────────────────────
    if "L2" in want:
        by_board = defaultdict(list)
        for code, r in win_925.items():
            by_board[r["board"]].append(r)

        print_list_header(
            "【L2】", "9:25 分钟竞价涨停", len(win_925),
            "集合竞价 09:25:xx 末尾时刻 bid_p1 >= upper_limit"
            "；不可撤单阶段，意向更为确定",
        )
        col_defs = [
            ("bid_p1",  "竞价申报价", 10),
            ("ul",      "涨停价",    10),
            ("up_pct",  "涨幅%",      7),
            ("bid_v1",  "买一挂单",   10),
        ]
        for b in BOARDS:
            print_board_section(b, by_board.get(b, []), col_defs)

    # ── L3: 9:30 开盘即涨停 ─────────────────────────────────────────
    if "L3" in want:
        by_board = defaultdict(list)
        for code, r in first_930.items():
            by_board[r["board"]].append(r)

        print_list_header(
            "【L3】", "9:30 开盘即涨停", len(first_930),
            "09:30:xx 首 tick 的 open >= upper_limit",
        )
        col_defs = [
            ("open_px", "开盘价",    10),
            ("ul",      "涨停价",    10),
            ("up_pct",  "涨幅%",      7),
            ("bid_v1",  "买一挂单",   10),
        ]
        for b in BOARDS:
            print_board_section(b, by_board.get(b, []), col_defs)

    # ── L4: 全天曾触板 ───────────────────────────────────────────────
    if "L4" in want:
        by_board = defaultdict(list)
        for code, r in ever_touch.items():
            by_board[r["board"]].append(r)

        print_list_header(
            "【L4】", "全天曾触及涨停", len(ever_touch),
            "含集合竞价挂涨停单（price=0,bid_p1>=ul）和盘中触板"
            "；含炸板，不要求收盘涨停",
        )
        col_defs = [
            ("time",    "首触时间",   14),
            ("price",   "触板价",     10),
            ("ul",      "涨停价",     10),
            ("up_pct",  "涨幅%",       7),
        ]
        for b in BOARDS:
            print_board_section(b, by_board.get(b, []), col_defs)

    # ── L5: 昨日涨停 ────────────────────────────────────────────────
    if "L5" in want:
        rows_by_board = defaultdict(list)
        for code, v in prev_up.items():
            b = classify_board(code)
            rows_by_board[b].append({
                "code": code, "name": v.get("name", ""),
                "close": v.get("close", 0),
                "pct_chg": v.get("pct_chg", 0),
                "limit_times": v.get("limit_times") or 1,
                "open_times": v.get("open_times") or 0,
                "first_time": v.get("first_time") or "-",
                "time": v.get("first_time") or "99:99",
            })

        print_list_header(
            "【L5】", f"昨日（{args.date}）收盘涨停", len(prev_up),
            "Tushare limit_list_d，limit='U'；"
            "limit_times=连板天数，open_times=今日炸板次数",
        )
        col_defs = [
            ("close",       "收盘价",  8),
            ("pct_chg",     "涨幅%",   7),
            ("limit_times", "连板数",  6),
            ("open_times",  "炸板次",  6),
            ("first_time",  "首封时间",10),
        ]
        for b in BOARDS:
            rows = rows_by_board.get(b, [])
            print(f"  [{'SH主板 ±10%' if b=='SH主板' else 'SZ主板 ±10%' if b=='SZ主板' else b+' ±20%'}]  {len(rows)} 只")
            if not rows:
                print("    （无）")
                continue
            hdr = f"    {'代码':<8} {'名称':<9}"
            for _, title, width in col_defs:
                hdr += f" {title:>{width}}"
            print(hdr)
            print("    " + "─" * 68)
            for r in sorted(rows, key=lambda x: -(x["limit_times"] or 0)):
                line = f"    {r['code']:<8} {r['name']:<9}"
                for key, _, width in col_defs:
                    v2 = r.get(key, "-")
                    if isinstance(v2, float):
                        s = f"{v2:.2f}"
                    else:
                        s = str(v2)
                    line += f" {s:>{width}}"
                print(line)
            print()

    # ── L6: 昨日跌停 ────────────────────────────────────────────────
    if "L6" in want:
        rows_by_board = defaultdict(list)
        for code, v in prev_down.items():
            b = classify_board(code)
            rows_by_board[b].append({
                "code": code, "name": v.get("name", ""),
                "close": v.get("close", 0),
                "pct_chg": v.get("pct_chg", 0),
                "open_times": v.get("open_times") or 0,
                "first_time": v.get("first_time") or "-",
                "time": v.get("first_time") or "99:99",
            })

        print_list_header(
            "【L6】", f"昨日（{args.date}）收盘跌停", len(prev_down),
            "Tushare limit_list_d，limit='D'",
        )
        col_defs = [
            ("close",      "收盘价",   8),
            ("pct_chg",    "涨幅%",    7),
            ("open_times", "开板次",   6),
            ("first_time", "首封时间", 10),
        ]
        for b in BOARDS:
            rows = rows_by_board.get(b, [])
            print(f"  [{b}]  {len(rows)} 只")
            if not rows:
                print("    （无）")
                continue
            hdr = f"    {'代码':<8} {'名称':<9}"
            for _, title, width in col_defs:
                hdr += f" {title:>{width}}"
            print(hdr)
            print("    " + "─" * 68)
            for r in sorted(rows, key=lambda x: x["time"]):
                line = f"    {r['code']:<8} {r['name']:<9}"
                for key, _, width in col_defs:
                    v2 = r.get(key, "-")
                    s = f"{v2:.2f}" if isinstance(v2, float) else str(v2)
                    line += f" {s:>{width}}"
                print(line)
            print()

    # ── 汇总 ────────────────────────────────────────────────────────
    print(SEP2)
    print("  汇总")
    print(SEP)
    rows_summary = [
        ("L1", "9:20 竞价涨停",     win_920,    "L1" in want),
        ("L2", "9:25 竞价涨停",     win_925,    "L2" in want),
        ("L3", "9:30 开盘即涨停",   first_930,  "L3" in want),
        ("L4", "全天曾触板",        ever_touch, "L4" in want),
        ("L5", f"昨日涨停({args.date})", prev_up,  "L5" in want),
        ("L6", f"昨日跌停({args.date})", prev_down,"L6" in want),
    ]
    for lid, desc, d, shown in rows_summary:
        by_b = defaultdict(int)
        for code in d:
            by_b[classify_board(code)] += 1
        board_str = "  ".join(f"{b}:{by_b[b]}" for b in BOARDS if by_b[b])
        mark = "✓" if shown else "·"
        print(f"  {mark} {lid}  {desc:<20}  合计{len(d):>4}只  {board_str}")
    print(SEP2)
    print()


if __name__ == "__main__":
    main()
