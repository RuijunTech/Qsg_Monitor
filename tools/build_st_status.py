#!/usr/bin/env python3
"""构建 ST（风险警示板）逐日名单缓存：``data/st_status.csv``。

用途：主板 ST/*ST 的涨跌幅限制是 **5%**，不是 10%。f2 / f3_pullback_ratio 的
涨停判定若一律按 10% 算，会把这类股票的涨停系统性判漏（实测近 5 日主板 ST
真实 5% 涨停 28 次，10% 口径漏判 18 次）。

ST 状态是**按日**的（股票会被实施 / 撤销风险警示），所以缓存必须是
``date × symbol`` 的长表，不能拿今天的名单回推历史。

输出列::

    date,symbol,ts_code,name          # date=YYYYMMDD, symbol=qlib 码 SH600000

数据源：Tushare ``stock_st``（doc 397）。实测 196 条/日，字段
``ts_code/name/trade_date/type/type_name``，其中 ``type`` 只有 ``ST``、
``type_name`` 只有 ``风险警示板`` —— **区分不出「复牌首日/退市整理期无涨跌幅
限制」的情形**，那类票按 5% 判仍可能假阳性（量级：每日 0~2 只）。

用法::

    # 覆盖某个区间（增量：已有日期跳过）
    service/.venv/bin/python tools/build_st_status.py \
        --start 20260414 --end 20261123

    # 与 daily_k_150d.parquet 对齐（推荐：直接复用它的交易日）
    service/.venv/bin/python tools/build_st_status.py --align-daily data/daily_k_150d.parquet

    # 强制重拉
    service/.venv/bin/python tools/build_st_status.py --start ... --end ... --force
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SERVICE_ROOT = PROJECT_ROOT / "service"
sys.path.insert(0, str(SERVICE_ROOT))

from app.sector.tushare_client import TushareClient, load_token  # noqa: E402

FIELDS = "ts_code,name,trade_date,type,type_name"
SLEEP_BETWEEN_DAYS = 0.12
RETRIES = 3


def to_qlib_code(ts_code: str) -> str:
    """``600000.SH`` → ``SH600000``。"""
    body, _, exch = str(ts_code).partition(".")
    return f"{exch.upper()}{body.zfill(6)}"


def fetch_day(client: TushareClient, day: str) -> list[dict]:
    last: Exception | None = None
    for attempt in range(RETRIES + 1):
        try:
            return client.fetch("stock_st", {"trade_date": day}, FIELDS)
        except Exception as exc:  # noqa: BLE001 - 统一重试再抛
            last = exc
            if attempt < RETRIES:
                delay = 1.0 * (attempt + 1)
                print(f"    ! 重试 {attempt + 1}/{RETRIES}（{exc}），{delay:.1f}s 后", flush=True)
                time.sleep(delay)
    raise RuntimeError(f"Tushare stock_st 拉取失败（{day}）: {last}") from last


def resolve_days(client: TushareClient, args: argparse.Namespace) -> list[str]:
    if args.align_daily:
        frame = pd.read_parquet(args.align_daily, columns=["Date"])
        days = sorted(frame["Date"].astype(str).str.replace("-", "", regex=False).unique())
        return [d for d in days if (not args.start or d >= args.start)
                and (not args.end or d <= args.end)]
    if not (args.start and args.end):
        raise SystemExit("需要 --start/--end，或 --align-daily")
    return client.get_trade_dates(args.start, args.end)[::-1]  # 升序


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--start", help="起始日 YYYYMMDD")
    ap.add_argument("--end", help="结束日 YYYYMMDD")
    ap.add_argument("--align-daily", help="按该 parquet 的交易日列表取数")
    ap.add_argument("--out", default=str(PROJECT_ROOT / "data" / "st_status.csv"))
    ap.add_argument("--force", action="store_true", help="重拉已有日期")
    args = ap.parse_args(argv)

    out = Path(args.out).expanduser().resolve()
    existing = pd.DataFrame(columns=["date", "symbol", "ts_code", "name"])
    if out.is_file():
        existing = pd.read_csv(out, dtype=str)
        existing["date"] = existing["date"].astype(str).str.replace("-", "", regex=False)

    client = TushareClient(load_token())
    try:
        days = resolve_days(client, args)
        have = set() if args.force else set(existing["date"].unique())
        todo = [d for d in days if d not in have]
        print(f"目标 {len(days)} 天，已有 {len(days) - len(todo)} 天，需拉取 {len(todo)} 天")

        rows: list[dict] = []
        fetched: list[str] = []
        for i, day in enumerate(todo, 1):
            page = fetch_day(client, day)
            for row in page:
                rows.append(
                    {
                        "date": day,
                        "symbol": to_qlib_code(row["ts_code"]),
                        "ts_code": row["ts_code"],
                        "name": row.get("name", ""),
                    }
                )
            fetched.append(day)
            print(f"  {day} ({i}/{len(todo)}) ST {len(page):>4} 只", flush=True)
            time.sleep(SLEEP_BETWEEN_DAYS)
    finally:
        client.close()

    if fetched:
        merged = pd.concat(
            [existing, pd.DataFrame(rows)], ignore_index=True
        ) if not existing.empty else pd.DataFrame(rows)
        merged = (
            merged.drop_duplicates(["date", "symbol"])
            .sort_values(["date", "symbol"])
            .reset_index(drop=True)
        )
    else:
        merged = existing

    out.parent.mkdir(parents=True, exist_ok=True)
    merged.to_csv(out, index=False)

    per_day = merged.groupby("date")["symbol"].nunique()
    print(
        f"\n[输出] {out}\n"
        f"        {len(merged):,} 行 / {merged['date'].nunique()} 天 / "
        f"{merged['symbol'].nunique()} 只标的\n"
        f"        每日 ST 只数 min={per_day.min()} median={int(per_day.median())} max={per_day.max()}"
    )
    if not fetched:
        print("        （无新增日期；要重拉用 --force）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
