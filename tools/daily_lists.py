#!/usr/bin/env python3
"""
daily_lists.py — 当日关键股票列表 CLI，按板块分列输出，供人工核对。

六个列表：
  L1  9:20 竞价快照涨停   全局时钟第一次越过 09:20:00 时，各股最新快照 bid_p1 >= ul
  L2  9:25 竞价快照涨停   全局时钟第一次越过 09:25:00 时，各股最新快照 bid_p1 >= ul
  L3  9:30 开盘即涨停     09:30:xx 首 tick 的 open >= upper_limit
  L4  全天触板            9:30 后 high >= upper_limit，含封板/炸板/回封，按状态标签分组
  L5  昨日涨停            Tushare limit_list_d，limit='U'
  L6  昨日跌停            Tushare limit_list_d，limit='D'

板块与涨跌幅规则：
  SH主板   60xxxx          ±10%
  SZ主板   000/001/002/003 ±10%
  创业板   300/301         ±20%
  科创板   688/689         ±20%

竞价判断规则（L1/L2）：
  - tick 流是流式推入，任意股票的 tick 时间戳即全局时钟基准
  - 竞价期间各股 tick 随机更新，不保证整点有数据
  - 每只股票维护自己的最新竞价快照（bid_p1/bid_v1/ul）
  - 全局时钟第一次越过 09:20:00 → 对所有快照拍照 → L1
  - 全局时钟第一次越过 09:25:00 → 对所有快照拍照 → L2
  - 集合竞价 price=0（无撮合），用 bid_p1 判断涨停申报意向

触板规则（L4）：
  - 仅限 9:30 后（连续竞价），集合竞价不纳入
  - 使用 high >= upper_limit（交易所官方字段，可靠性高，集合竞价不污染）
  - 封板：price >= upper_limit AND bid_v1 > 0
  - 四种封板状态：首封 / 炸板×N / 回封（炸N次）/ 未封板（触板但未封）
  - 封单金额 = bid_p1 × bid_v1（股），单位元，跨价格股票可比

用法：
  cd /home/huajun/ai_projects/Qsg_Monitor/service
  .venv/bin/python ../tools/daily_lists.py --csv /tmp/data/tick/tick.csv --date 20260909
  .venv/bin/python ../tools/daily_lists.py --csv /tmp/data/tick/tick.csv --date 20260909 --list L1,L2,L3
  .venv/bin/python ../tools/daily_lists.py --csv /tmp/data/tick/tick.csv --date 20260909 > /tmp/out.txt
"""

import argparse
import csv
import sys
from collections import defaultdict
from enum import Enum, auto
from pathlib import Path

import httpx

# ── 板块分类 ──────────────────────────────────────────────────────────
BOARDS = ["SH主板", "SZ主板", "创业板", "科创板"]
BOARD_RULE = {"SH主板": "±10%", "SZ主板": "±10%", "创业板": "±20%", "科创板": "±20%"}


def classify_board(code: str) -> str:
    if code.startswith("688") or code.startswith("689"): return "科创板"
    if code.startswith("300") or code.startswith("301"): return "创业板"
    if code.startswith("6"):                             return "SH主板"
    if code[:3] in ("000", "001", "002", "003"):         return "SZ主板"
    return "其他"


# ── 封板状态机 ────────────────────────────────────────────────────────
class SealState(Enum):
    NORMAL     = auto()
    FIRST_SEAL = auto()
    ZHABAN     = auto()
    RE_SEAL    = auto()


class StockSealTracker:
    """单只股票封板状态跟踪器（9:30 后每 tick 调用 update）。"""

    def __init__(self):
        self.state            = SealState.NORMAL
        self.zhaban_count     = 0
        self.touched          = False
        self.first_seal_time  = ""
        self.last_seal_time   = ""
        self.last_zhaban_time = ""
        self._was_sealed      = False

    def update(self, tick_time: str, high: float,
               price: float, ul: float, bid_v1: int) -> None:
        if tick_time < "09:30:00":
            return
        if high >= ul:
            self.touched = True
        sealed_now = price >= ul and bid_v1 > 0
        if sealed_now and not self._was_sealed:
            if self.state == SealState.NORMAL:
                self.state = SealState.FIRST_SEAL
                self.first_seal_time = tick_time
            elif self.state == SealState.ZHABAN:
                self.state = SealState.RE_SEAL
            self.last_seal_time = tick_time
        elif not sealed_now and self._was_sealed:
            if self.state in (SealState.FIRST_SEAL, SealState.RE_SEAL):
                self.state = SealState.ZHABAN
                self.zhaban_count += 1
                self.last_zhaban_time = tick_time
        self._was_sealed = sealed_now

    @property
    def label(self) -> str:
        if self.state == SealState.FIRST_SEAL: return "首封"
        if self.state == SealState.ZHABAN:     return f"炸板×{self.zhaban_count}"
        if self.state == SealState.RE_SEAL:    return f"回封（炸{self.zhaban_count}次）"
        return "触板未封"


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
    return {
        dict(zip(fields, row))["ts_code"].split(".")[0]: dict(zip(fields, row))
        for row in data["items"]
    }


# ── 单次全量扫描 ──────────────────────────────────────────────────────
def scan(csv_path: str) -> dict:
    # 竞价快照状态
    auction_snap: dict[str, dict] = {}
    global_clock = ""
    l1_taken = l2_taken = False
    l1_result: dict[str, dict] = {}
    l2_result: dict[str, dict] = {}

    # 9:30 首 tick（L3 开盘涨停）
    first_930: dict[str, dict] = {}
    seen_930: set[str] = set()

    # 9:30 后封板状态机（L4）
    trackers: dict[str, StockSealTracker] = {}

    # 缓存涨停价、pre_close、bid_p1（末帧）
    info_cache: dict[str, dict] = {}   # code -> {ul, pre_close, bid_p1, bid_v1, price, time}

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
                high     = float(row["high"])
                ul       = float(row["upper_limit"])
                bid_p1   = float(row["bid_p1"])
                bid_v1   = int(float(row["bid_v1"])) & 0xFFFFFFFF
                pre_close = float(row["pre_close"])
                open_px  = float(row["open"])
            except (ValueError, KeyError):
                continue
            if ul <= 0 or pre_close <= 0:
                continue

            board  = classify_board(code)
            up_pct = round((ul / pre_close - 1) * 100, 2)

            # ── 竞价阶段（9:30 前）──────────────────────────────────
            if t < "09:30:00":
                # 更新各股最新竞价快照
                auction_snap[code] = dict(
                    code=code, board=board,
                    bid_p1=bid_p1, bid_v1=bid_v1,
                    ul=ul, pre_close=pre_close,
                    up_pct=up_pct, time=t,
                    name="",
                )
                # 推进全局时钟
                if t > global_clock:
                    global_clock = t
                # L1 快照：全局时钟首次越过 09:20:00
                if not l1_taken and global_clock >= "09:20:00":
                    l1_taken = True
                    for c, s in auction_snap.items():
                        if s["bid_p1"] >= s["ul"]:
                            l1_result[c] = s.copy()
                # L2 快照：全局时钟首次越过 09:25:00
                if not l2_taken and global_clock >= "09:25:00":
                    l2_taken = True
                    for c, s in auction_snap.items():
                        if s["bid_p1"] >= s["ul"]:
                            l2_result[c] = s.copy()

            # ── 连续竞价阶段（9:30 后）─────────────────────────────
            else:
                # L3：09:30:xx 首 tick
                if t.startswith("09:30:") and code not in seen_930:
                    seen_930.add(code)
                    if open_px >= ul:
                        first_930[code] = dict(
                            code=code, board=board,
                            open_px=open_px, ul=ul,
                            bid_p1=bid_p1, bid_v1=bid_v1,
                            up_pct=up_pct, time=t, name="",
                        )

                # L4：封板状态机（仅曾触板的股票）
                if high >= ul or code in trackers:
                    if code not in trackers:
                        trackers[code] = StockSealTracker()
                    trackers[code].update(t, high, price, ul, bid_v1)

                # 缓存最新行情信息（用于展示）
                info_cache[code] = dict(
                    ul=ul, pre_close=pre_close,
                    bid_p1=bid_p1, bid_v1=bid_v1,
                    price=price, high=high,
                    up_pct=up_pct, board=board,
                    time=t, name="",
                )

    print(f"  扫描完成：{total:,} 条 tick", file=sys.stderr)
    return dict(
        l1=l1_result, l2=l2_result,
        first_930=first_930,
        trackers=trackers,
        info_cache=info_cache,
    )


# ── 格式化工具 ────────────────────────────────────────────────────────
SEP  = "─" * 76
SEP2 = "═" * 76


def fmt_amount(bid_p1: float, bid_v1: int) -> str:
    """封单金额 = bid_p1 × bid_v1（股），单位元，格式化显示。"""
    amt = bid_p1 * bid_v1
    if amt >= 1e8:  return f"{amt/1e8:.1f}亿"
    if amt >= 1e4:  return f"{amt/1e4:.0f}万"
    return f"{amt:.0f}"


def print_board_table(board: str, rows: list[dict],
                      col_defs: list[tuple]) -> None:
    rule = BOARD_RULE.get(board, "")
    print(f"  [{board} {rule}]  {len(rows)} 只")
    if not rows:
        print("    （无）")
        return
    hdr = f"    {'代码':<8} {'名称':<9}"
    for _, title, w in col_defs:
        hdr += f" {title:>{w}}"
    print(hdr)
    print("    " + "─" * 68)
    for r in rows:
        line = f"    {r['code']:<8} {r.get('name',''):<9}"
        for key, _, w in col_defs:
            v = r.get(key, "")
            if isinstance(v, float):
                s = f"{v:.4f}"
            else:
                s = str(v) if v is not None else "-"
            line += f" {s:>{w}}"
        print(line)
    print()


# ── 主流程 ────────────────────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser(description="当日关键股票列表（按板块分列）")
    parser.add_argument("--csv", default="/tmp/data/tick/tick.csv")
    parser.add_argument("--date", required=True,
                        help="前一交易日（Tushare L5/L6），如 20260909")
    parser.add_argument("--list", default="L1,L2,L3,L4,L5,L6")
    parser.add_argument("--tick-date", default=None,
                        help="tick 数据对应的交易日，用于查询新闻，默认为 --date +1 天")
    parser.add_argument("--news-top", type=int, default=2,
                        help="L4 每只股票展示新闻最多条数（默认 2）")
    parser.add_argument("--db", default="/nas/event-stocks-cj/events.db",
                        help="events.db 路径")
    args = parser.parse_args()
    want = set(args.list.upper().split(","))

    # tick 日期：默认为 前一交易日 + 1 天（尽力覆盖当天）
    import datetime
    if args.tick_date:
        tick_date = args.tick_date
    else:
        d = datetime.date(int(args.date[:4]), int(args.date[4:6]), int(args.date[6:]))
        tick_date = (d + datetime.timedelta(days=1)).strftime("%Y%m%d")

    # Tushare 昨日数据
    print(f"[Tushare] 拉取 {args.date} 数据...", file=sys.stderr)
    prev_all  = fetch_limit_list(args.date)
    prev_up   = {k: v for k, v in prev_all.items() if v.get("limit") == "U"}
    prev_down = {k: v for k, v in prev_all.items() if v.get("limit") == "D"}
    name_map  = {k: v.get("name", "") for k, v in prev_all.items()}
    print(f"  昨日涨停 {len(prev_up)} 只  跌停 {len(prev_down)} 只", file=sys.stderr)

    # 扫描 tick
    print(f"[扫描] {args.csv} ...", file=sys.stderr)
    data = scan(args.csv)
    l1 = data["l1"]; l2 = data["l2"]
    first_930 = data["first_930"]
    trackers: dict[str, StockSealTracker] = data["trackers"]
    info_cache = data["info_cache"]

    # 补名称
    for d in [l1, l2, first_930]:
        for code, r in d.items():
            r["name"] = name_map.get(code, "")
    for code, info in info_cache.items():
        info["name"] = name_map.get(code, "")
    print(file=sys.stderr)

    print(f"\n{SEP2}")
    print(f"  当日股票列表汇总  tick={args.csv}")
    print(f"  昨日基准: {args.date}")
    print(SEP2)

    # ── L1 ──────────────────────────────────────────────────────────
    if "L1" in want:
        by_board = defaultdict(list)
        for code, r in l1.items():
            by_board[r["board"]].append(r)
        total = sum(len(v) for v in by_board.values())
        print(f"\n{SEP2}")
        print(f"  【L1】  9:20 竞价涨停快照  合计 {total} 只")
        print(f"  ※ 全局时钟首次越过 09:20:00 时，各股最新快照 bid_p1 >= upper_limit")
        print(f"  ※ price=0（集合竞价无撮合），bid_p1 为涨停价申报；可撤单阶段末尾")
        print(SEP2)
        col_defs = [
            ("bid_p1", "竞价申报价", 10),
            ("ul",     "涨停价",    10),
            ("up_pct", "涨幅%",      7),
            ("bid_v1_amt", "封单金额",  10),
        ]
        for b in BOARDS:
            rows = by_board.get(b, [])
            rows_fmt = [{**r, "bid_v1_amt": fmt_amount(r["bid_p1"], r["bid_v1"])}
                        for r in rows]
            print_board_table(b, rows_fmt, col_defs)

    # ── L2 ──────────────────────────────────────────────────────────
    if "L2" in want:
        by_board = defaultdict(list)
        for code, r in l2.items():
            by_board[r["board"]].append(r)
        total = sum(len(v) for v in by_board.values())
        print(f"\n{SEP2}")
        print(f"  【L2】  9:25 竞价涨停快照  合计 {total} 只")
        print(f"  ※ 全局时钟首次越过 09:25:00 时，各股最新快照 bid_p1 >= upper_limit")
        print(f"  ※ 不可撤单阶段末尾，意向更为确定")
        print(SEP2)
        col_defs = [
            ("bid_p1", "竞价申报价", 10),
            ("ul",     "涨停价",    10),
            ("up_pct", "涨幅%",      7),
            ("bid_v1_amt", "封单金额", 10),
        ]
        for b in BOARDS:
            rows = by_board.get(b, [])
            rows_fmt = [{**r, "bid_v1_amt": fmt_amount(r["bid_p1"], r["bid_v1"])}
                        for r in rows]
            print_board_table(b, rows_fmt, col_defs)

    # ── L3 ──────────────────────────────────────────────────────────
    if "L3" in want:
        by_board = defaultdict(list)
        for code, r in first_930.items():
            by_board[r["board"]].append(r)
        total = sum(len(v) for v in by_board.values())
        print(f"\n{SEP2}")
        print(f"  【L3】  9:30 开盘即涨停  合计 {total} 只")
        print(f"  ※ 09:30:xx 首 tick 的 open >= upper_limit")
        print(SEP2)
        col_defs = [
            ("open_px", "开盘价",    10),
            ("ul",      "涨停价",    10),
            ("up_pct",  "涨幅%",      7),
            ("bid_v1_amt", "封单金额", 10),
        ]
        for b in BOARDS:
            rows = first_930_b = by_board.get(b, [])
            rows_fmt = [{**r, "bid_v1_amt": fmt_amount(r["bid_p1"], r["bid_v1"])}
                        for r in rows]
            print_board_table(b, rows_fmt, col_defs)

    # ── L4 ──────────────────────────────────────────────────────────
    if "L4" in want:
        import sys as _sys
        from pathlib import Path as _Path
        _tools = str(_Path(__file__).parent)
        if _tools not in _sys.path:
            _sys.path.insert(0, _tools)
        from query_news import query_news_for_stocks, format_news

        # 触板股票分组
        touched_stocks = {code: tr for code, tr in trackers.items() if tr.touched}

        # 当前状态分组
        groups = {
            "首封":   [],
            "炸板":   [],
            "回封":   [],
            "触板未封": [],
        }
        for code, tr in touched_stocks.items():
            info = info_cache.get(code, {})
            entry = dict(
                code=code,
                board=info.get("board", classify_board(code)),
                name=name_map.get(code, ""),
                label=tr.label,
                zhaban_count=tr.zhaban_count,
                first_seal_time=tr.first_seal_time or "-",
                last_zhaban_time=tr.last_zhaban_time or "-",
                ul=info.get("ul", 0),
                up_pct=info.get("up_pct", 0),
                bid_p1=info.get("bid_p1", 0),
                bid_v1=int(float(info.get("bid_v1", 0))),
                bid_v1_amt=fmt_amount(
                    info.get("bid_p1", 0),
                    int(float(info.get("bid_v1", 0))),
                ),
            )
            if tr.state.name == "FIRST_SEAL":
                groups["首封"].append(entry)
            elif tr.state.name == "ZHABAN":
                groups["炸板"].append(entry)
            elif tr.state.name == "RE_SEAL":
                groups["回封"].append(entry)
            else:
                groups["触板未封"].append(entry)

        # 批量查询新闻（一次查全部触板股票）
        news_map = query_news_for_stocks(
            list(touched_stocks.keys()), tick_date,
            db_path=_Path(args.db), top=args.news_top,
        )

        total = len(touched_stocks)
        print(f"\n{SEP2}")
        print(f"  【L4】  全天触板  合计 {total} 只  （9:30 后 high >= upper_limit）")
        print(f"  ※ 触板：high >= upper_limit（不含集合竞价）")
        print(f"  ※ 封板：price >= ul AND bid_v1 > 0；封单金额 = bid_p1 × bid_v1")
        print(f"  ※ 四种当前状态：首封 / 炸板×N / 回封（炸N次）/ 触板未封")
        print(SEP2)

        for group_name in ["首封", "炸板", "回封", "触板未封"]:
            group = groups[group_name]
            by_board = defaultdict(list)
            for r in group:
                by_board[r["board"]].append(r)
            g_total = len(group)
            print(f"\n  ▌ {group_name}  {g_total} 只")
            col_defs_map = {
                "首封": [
                    ("first_seal_time", "首封时间", 13),
                    ("ul",             "涨停价",   10),
                    ("up_pct",         "涨幅%",     7),
                    ("bid_v1_amt",     "封单金额",  10),
                ],
                "炸板": [
                    ("zhaban_count",    "炸板次",    5),
                    ("last_zhaban_time","最近炸板", 13),
                    ("ul",             "涨停价",   10),
                    ("up_pct",         "涨幅%",     7),
                ],
                "回封": [
                    ("zhaban_count",    "炸板次",    5),
                    ("first_seal_time", "首封时间", 13),
                    ("ul",             "涨停价",   10),
                    ("bid_v1_amt",     "封单金额",  10),
                ],
                "触板未封": [
                    ("ul",     "涨停价",  10),
                    ("up_pct", "涨幅%",    7),
                ],
            }
            for b in BOARDS:
                rows = sorted(by_board.get(b, []),
                              key=lambda x: x.get("first_seal_time", ""))
                if not rows:
                    continue
                rule = BOARD_RULE.get(b, "")
                print(f"  [{b} {rule}]  {len(rows)} 只")
                hdr = f"    {'代码':<8} {'名称':<9}"
                for _, title, w in col_defs_map[group_name]:
                    hdr += f" {title:>{w}}"
                print(hdr)
                print("    " + "─" * 68)
                for r in rows:
                    line = f"    {r['code']:<8} {r.get('name',''):<9}"
                    for key, _, w in col_defs_map[group_name]:
                        v = r.get(key, "")
                        s = f"{v:.4f}" if isinstance(v, float) else str(v)
                        line += f" {s:>{w}}"
                    print(line)
                    # 新闻展示
                    ts   = to_ts_code(r["code"])
                    news = news_map.get(ts, [])
                    if news:
                        print(format_news(news, tick_date, indent="      "))
                    else:
                        print("      (无历史关联新闻)")
                print()

    # ── L5 ──────────────────────────────────────────────────────────
    if "L5" in want:
        by_board = defaultdict(list)
        for code, v in prev_up.items():
            b = classify_board(code)
            by_board[b].append(dict(
                code=code, name=v.get("name", ""),
                board=b,
                close=v.get("close", 0),
                pct_chg=v.get("pct_chg", 0),
                limit_times=v.get("limit_times") or 1,
                open_times=v.get("open_times") or 0,
                first_time=v.get("first_time") or "-",
            ))
        total = len(prev_up)
        print(f"\n{SEP2}")
        print(f"  【L5】  昨日（{args.date}）收盘涨停  合计 {total} 只")
        print(f"  ※ Tushare limit_list_d，limit='U'；limit_times=连板天数，open_times=炸板次数")
        print(SEP2)
        col_defs = [
            ("close",       "收盘价",   8),
            ("pct_chg",     "涨幅%",    7),
            ("limit_times", "连板数",   6),
            ("open_times",  "炸板次",   6),
            ("first_time",  "首封时间", 10),
        ]
        for b in BOARDS:
            rows = sorted(by_board.get(b, []),
                          key=lambda x: -(x["limit_times"] or 0))
            print_board_table(b, rows, col_defs)

    # ── L6 ──────────────────────────────────────────────────────────
    if "L6" in want:
        by_board = defaultdict(list)
        for code, v in prev_down.items():
            b = classify_board(code)
            by_board[b].append(dict(
                code=code, name=v.get("name", ""),
                board=b,
                close=v.get("close", 0),
                pct_chg=v.get("pct_chg", 0),
                open_times=v.get("open_times") or 0,
                first_time=v.get("first_time") or "-",
            ))
        total = len(prev_down)
        print(f"\n{SEP2}")
        print(f"  【L6】  昨日（{args.date}）收盘跌停  合计 {total} 只")
        print(f"  ※ Tushare limit_list_d，limit='D'")
        print(SEP2)
        col_defs = [
            ("close",      "收盘价",   8),
            ("pct_chg",    "涨幅%",    7),
            ("open_times", "开板次",   6),
            ("first_time", "首封时间", 10),
        ]
        for b in BOARDS:
            rows = by_board.get(b, [])
            print_board_table(b, rows, col_defs)

    # ── 汇总 ────────────────────────────────────────────────────────
    touched_all = {c: tr for c, tr in trackers.items() if tr.touched}
    print(f"\n{SEP2}")
    print("  汇总")
    print(SEP)
    for lid, desc, d, shown in [
        ("L1", "9:20 竞价涨停", l1, "L1" in want),
        ("L2", "9:25 竞价涨停", l2, "L2" in want),
        ("L3", "9:30 开盘涨停", first_930, "L3" in want),
        ("L4", "全天触板     ", touched_all, "L4" in want),
        ("L5", f"昨日涨停({args.date})", prev_up,   "L5" in want),
        ("L6", f"昨日跌停({args.date})", prev_down, "L6" in want),
    ]:
        by_b = defaultdict(int)
        for code in d:
            by_b[classify_board(code)] += 1
        board_str = "  ".join(f"{b}:{by_b[b]}" for b in BOARDS if by_b[b])
        mark = "✓" if shown else "·"
        print(f"  {mark} {lid}  {desc:<22}  合计{len(d):>4}只  {board_str}")

    if "L4" in want and touched_all:
        print(f"\n  L4 封板状态细分：")
        from collections import Counter
        state_cnt: Counter = Counter()
        for tr in touched_all.values():
            state_cnt[tr.label.split("×")[0].split("（")[0]] += 1
        for k, n in state_cnt.most_common():
            print(f"      {k:<10}  {n} 只")
    print(SEP2)
    print()


if __name__ == "__main__":
    main()
