#!/usr/bin/env python3
"""
query_news.py — 按「交易日 + 股票代码」查询该日期之前的关联新闻。

规则：
  - 查询 events.db 中 calendar_day <= query_date 且 code = ts_code 的记录
  - 按 calendar_day DESC, star_score DESC, heat DESC 排序
  - 只取主版本（main_id = primary_main_id），避免重复版本干扰
  - 返回最近 N 条，展示给用户

用法（CLI）：
  cd /home/huajun/ai_projects/Qsg_Monitor/service
  .venv/bin/python ../tools/query_news.py --code 000523 --date 20260910
  .venv/bin/python ../tools/query_news.py --code 603162 --date 20260910 --top 5
  .venv/bin/python ../tools/query_news.py --codes 000523,603162,000978 --date 20260910

作为模块导入：
  from query_news import query_news_for_stock, query_news_for_stocks, format_news
"""

import argparse
import sqlite3
from collections import defaultdict
from datetime import date as Date, timedelta
from pathlib import Path

DEFAULT_DB   = Path("/nas/event-stocks-cj/events.db")
DEFAULT_TOP  = 3     # 每只股票默认展示最近 N 条新闻
STALE_DAYS   = 90    # 超过此天数的新闻标注"旧闻"


def to_ts_code(code: str) -> str:
    """6 位纯代码 → ts_code（带交易所后缀）。"""
    if code.endswith(".SH") or code.endswith(".SZ") or code.endswith(".BJ"):
        return code
    if code.startswith("688") or code.startswith("689"): return f"{code}.SH"
    if code.startswith("300") or code.startswith("301"): return f"{code}.SZ"
    if code.startswith("6"):    return f"{code}.SH"
    if code[:3] in ("000","001","002","003"): return f"{code}.SZ"
    return code


def yyyymmdd_to_iso(d: str) -> str:
    """20260910 → 2026-09-10"""
    return f"{d[:4]}-{d[4:6]}-{d[6:8]}" if len(d) == 8 and "-" not in d else d


def days_ago(iso_date: str, ref_date: str) -> int:
    """返回 ref_date 到 iso_date 相差天数（iso_date 较旧则为正数）。"""
    try:
        d1 = Date(int(ref_date[:4]), int(ref_date[5:7]), int(ref_date[8:]))
        d2 = Date(int(iso_date[:4]), int(iso_date[5:7]), int(iso_date[8:]))
        return (d1 - d2).days
    except Exception:
        return 999


def recency_label(iso_date: str, ref_date: str) -> str:
    d = days_ago(iso_date, ref_date)
    if d == 0:   return "今日"
    if d <= 3:   return f"{d}天前"
    if d <= 7:   return f"{d}天前"
    if d <= 30:  return f"{d}天前"
    if d <= 90:  return f"{d}天前"
    return f"{d}天前(旧)"


def query_news_for_stock(
    code: str,
    query_date: str,
    db_path: Path = DEFAULT_DB,
    top: int = DEFAULT_TOP,
) -> list[dict]:
    """
    查询 code 在 query_date（含）之前的最近 top 条关联新闻。

    Parameters
    ----------
    code       : 6 位纯代码或 ts_code，如 "000523" 或 "000523.SZ"
    query_date : 查询截止日期，格式 "20260910" 或 "2026-09-10"
    db_path    : events.db 路径
    top        : 最多返回条数

    Returns
    -------
    list[dict]，每条包含：
        calendar_day, topic_name, heat, if_chance, star_score, direct_core,
        layer, role_tag, reason, days_ago, recency_label
    """
    ts   = to_ts_code(code)
    isoq = yyyymmdd_to_iso(query_date)

    if not db_path.exists():
        return []

    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    rows = con.execute("""
        SELECT calendar_day, topic_name, heat, if_chance,
               star_score, direct_core, layer, role_tag, reason,
               main_id, name
        FROM event_stocks
        WHERE code = ?
          AND calendar_day <= ?
          AND main_id = primary_main_id
        ORDER BY calendar_day DESC,
                 if_chance DESC,
                 star_score DESC,
                 heat DESC
        LIMIT ?
    """, (ts, isoq, top)).fetchall()
    con.close()

    result = []
    for r in rows:
        d = dict(r)
        d["days_ago"]      = days_ago(d["calendar_day"], isoq)
        d["recency_label"] = recency_label(d["calendar_day"], isoq)
        result.append(d)
    return result


def query_news_for_stocks(
    codes: list[str],
    query_date: str,
    db_path: Path = DEFAULT_DB,
    top: int = DEFAULT_TOP,
) -> dict[str, list[dict]]:
    """
    批量查询多只股票的关联新闻，返回 {ts_code: [news, ...]}。
    一次 SQL 查询完成，效率高于逐只查询。
    """
    if not codes or not db_path.exists():
        return {}

    isoq    = yyyymmdd_to_iso(query_date)
    ts_list = [to_ts_code(c) for c in codes]
    ph      = ",".join("?" * len(ts_list))

    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    rows = con.execute(f"""
        SELECT code, calendar_day, topic_name, heat, if_chance,
               star_score, direct_core, layer, role_tag, reason,
               main_id, name
        FROM event_stocks
        WHERE code IN ({ph})
          AND calendar_day <= ?
          AND main_id = primary_main_id
        ORDER BY code,
                 calendar_day DESC,
                 if_chance DESC,
                 star_score DESC,
                 heat DESC
    """, ts_list + [isoq]).fetchall()
    con.close()

    # 按股票分组，每只取 top 条
    by_code: dict[str, list[dict]] = defaultdict(list)
    counts:  dict[str, int]        = defaultdict(int)

    for r in rows:
        code = r["code"]
        if counts[code] >= top:
            continue
        d = dict(r)
        d["days_ago"]      = days_ago(d["calendar_day"], isoq)
        d["recency_label"] = recency_label(d["calendar_day"], isoq)
        by_code[code].append(d)
        counts[code] += 1

    return dict(by_code)


def format_news(
    news_list: list[dict],
    query_date: str,
    indent: str = "  ",
) -> str:
    """将新闻列表格式化为可读字符串。"""
    if not news_list:
        return f"{indent}（无关联新闻）"

    lines = []
    for r in news_list:
        chance = "★机会" if r["if_chance"] == 1 else "     "
        core   = "核心" if r["direct_core"] == "Y" else "    "
        tag    = r["recency_label"]
        days   = r["days_ago"]
        # 时效标注：超过30天加灰色提示
        stale  = "  ⚠旧" if days > STALE_DAYS else ("")

        lines.append(
            f"{indent}{r['calendar_day']}【{tag}】{stale}  "
            f"热{r['heat']:>2}  {chance}  ★{float(r['star_score']):.1f} {core}  "
            f"{r['topic_name'][:36]}"
        )
        if r.get("reason"):
            reason = r["reason"]
            # 最多展示2行（每行60字）
            for i, chunk in enumerate(
                [reason[j:j+60] for j in range(0, min(len(reason), 120), 60)]
            ):
                prefix = f"{indent}  理由: " if i == 0 else f"{indent}        "
                lines.append(f"{prefix}{chunk}")

    return "\n".join(lines)


# ── CLI ───────────────────────────────────────────────────────────────
def main() -> None:
    parser = argparse.ArgumentParser(
        description="按「交易日 + 股票代码」查询该日之前的关联新闻"
    )
    parser.add_argument("--code",  help="单只股票，6位纯代码，如 000523")
    parser.add_argument("--codes", help="多只股票，逗号分隔，如 000523,603162")
    parser.add_argument("--date",  required=True,
                        help="查询截止日期，格式 20260910 或 2026-09-10")
    parser.add_argument("--top",   type=int, default=DEFAULT_TOP,
                        help=f"每只股票最多显示条数（默认 {DEFAULT_TOP}）")
    parser.add_argument("--db",    default=str(DEFAULT_DB), help="events.db 路径")
    args = parser.parse_args()

    db_path = Path(args.db)
    codes: list[str] = []
    if args.code:
        codes = [args.code]
    elif args.codes:
        codes = [c.strip() for c in args.codes.split(",") if c.strip()]
    else:
        parser.error("请提供 --code 或 --codes")

    isoq = yyyymmdd_to_iso(args.date)
    print(f"\n查询日期: {isoq}  股票数: {len(codes)}  新闻库: {db_path}")
    print("=" * 68)

    results = query_news_for_stocks(codes, args.date, db_path, args.top)

    for code in codes:
        ts   = to_ts_code(code)
        news = results.get(ts, [])
        name = news[0]["name"] if news else ""
        print(f"\n【{code} {name}】  {len(news)} 条关联新闻（截至 {isoq}）")
        if news:
            print(format_news(news, isoq, indent="  "))
        else:
            print("  （历史库中无关联新闻）")

    print("\n" + "=" * 68)


if __name__ == "__main__":
    main()
