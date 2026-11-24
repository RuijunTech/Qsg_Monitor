#!/usr/bin/env python3
"""构建 N 个交易日的全市场日 K parquet（Date / Open / High / Low / Close / PreClose）。

数据源：Tushare ``daily``（官方口径，``pre_close`` 已含除权除息调整）。

为什么不用本地日线面板：``StandardEvalDataLoader.load_daily_panel`` 的默认
H5/tick 日频源只聚合 open/high/low/close/volume/turnover/vwap，
``pre_close`` 仅在 ``daily_source='datayes'`` 时可服务；tick 源的
``TICK_BAR_SOURCE_FIELDS`` 也只有 Time/Price/Volume/Turnover。

输出：单个 parquet，长表，列固定为
    Date     str  YYYYMMDD（与 get_trade_calendar 同一口径）
    Symbol   str  qlib 码，如 SH600000 / SZ000001
    Open/High/Low/Close/PreClose  float64
    Volume   float64  股
    Amount   float64  元
    TsCode   str  Tushare 原始 ts_code（便于回溯对账）

用法::

    # 最近 150 个交易日（截至今天）
    service/.venv/bin/python tools/build_daily_k_parquet.py --days 150

    # 指定区间与输出
    service/.venv/bin/python tools/build_daily_k_parquet.py \
        --start 20260101 --end 20261121 \
        --out data/daily_k_150d.parquet

依赖：pandas / pyarrow / httpx（service/.venv 内已具备），Tushare token 见
``app.sector.tushare_client.load_token``（环境变量 TUSHARE_TOKEN 或 ~/.tushare_token）。
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import pandas as pd

SERVICE_ROOT = Path(__file__).resolve().parents[1] / "service"
PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SERVICE_ROOT))

from app.sector.tushare_client import TushareClient, load_token  # noqa: E402

#: Tushare daily 单页上限（服务端硬限 6000）；按页 offset 翻页，不依赖「一天 5000 只够用」。
PAGE_SIZE = 6000
FIELDS = "ts_code,trade_date,open,high,low,close,pre_close,vol,amount"
#: 2000 积分档 daily 限 500 次/分钟；150 次日请求加保守间隔即可，不触发限流。
SLEEP_BETWEEN_DAYS = 0.12
RETRIES = 3

_EXCHANGE_TO_QLIB = {"SH": "SH", "SZ": "SZ", "BJ": "BJ"}


def to_qlib_code(ts_code: str) -> str:
    """``600000.SH`` -> ``SH600000``（与 load_daily_panel / score_src 列名一致）。"""
    body, _, exch = str(ts_code).partition(".")
    exch = _EXCHANGE_TO_QLIB.get(exch.upper(), exch.upper())
    return f"{exch}{body.zfill(6)}"


def fetch_with_retry(client: TushareClient, params: dict, fields: str) -> list[dict]:
    last: Exception | None = None
    for attempt in range(RETRIES + 1):
        try:
            return client.fetch("daily", params, fields)
        except Exception as exc:  # noqa: BLE001 - 统一重试再抛
            last = exc
            if attempt < RETRIES:
                delay = 1.0 * (attempt + 1)
                print(f"    ! 重试 {attempt + 1}/{RETRIES}（{exc}），{delay:.1f}s 后", flush=True)
                time.sleep(delay)
    raise RuntimeError(f"Tushare daily 拉取失败: {last}") from last


def fetch_day(client: TushareClient, day: str) -> list[dict]:
    """拉取单个交易日的全市场日线（自动翻页）。"""
    rows: list[dict] = []
    offset = 0
    while True:
        page = fetch_with_retry(
            client,
            {"trade_date": day, "limit": PAGE_SIZE, "offset": offset},
            FIELDS,
        )
        rows.extend(page)
        if len(page) < PAGE_SIZE:
            return rows
        offset += PAGE_SIZE


def resolve_candidates(client: TushareClient, args: argparse.Namespace) -> list[str]:
    """返回候选交易日，**降序**（从 end 往前）。

    多取 2 倍自然日，因为节假日 + 当日数据未发布（盘中跑）都要靠多出来的天兜住；
    真正的 150 天由 :func:`collect` 按「取到数据才计数」决定。
    """
    end = args.end or pd.Timestamp.today().strftime("%Y%m%d")
    if args.start:
        start = args.start
    else:
        start = (pd.Timestamp(end) - pd.Timedelta(days=args.days * 3)).strftime("%Y%m%d")
    days = client.get_trade_dates(start, end)  # 降序
    if not days:
        raise SystemExit(f"区间 {start}~{end} 内没有交易日")
    return days


def collect(client: TushareClient, days: list[str], want: int) -> tuple[list[str], list[dict]]:
    """从近到远逐日拉取，**只把真有数据的天计入 want**。

    当日 15:00 前运行（或交易所数据未发布）会返回 0 行：跳过并继续往前，
    不静默当成「这天没有股票」。
    """
    got_days: list[str] = []
    raw: list[dict] = []
    skipped: list[str] = []
    for day in days:  # 降序
        if len(got_days) >= want:
            break
        rows = fetch_day(client, day)
        if not rows:
            skipped.append(day)
            print(f"    ~ {day} 无数据（未收盘/未发布/停市），跳过", flush=True)
            continue
        got_days.append(day)
        raw.extend(rows)
        print(f"[2/3] {day} ({len(got_days)}/{want}) {len(rows):>5} 只", flush=True)
        time.sleep(SLEEP_BETWEEN_DAYS)
    if len(got_days) < want:
        raise SystemExit(
            f"只取到 {len(got_days)} 天（目标 {want}），请用 --start 扩窗；"
            f"跳过的空日: {skipped[-5:]}"
        )
    return sorted(got_days), raw


def build_frame(raw: list[dict]) -> pd.DataFrame:
    if not raw:
        raise SystemExit("未取到任何数据")
    df = pd.DataFrame(raw)
    out = pd.DataFrame(
        {
            "Date": df["trade_date"].astype(str),
            "Symbol": df["ts_code"].map(to_qlib_code),
            "Open": pd.to_numeric(df["open"], errors="coerce"),
            "High": pd.to_numeric(df["high"], errors="coerce"),
            "Low": pd.to_numeric(df["low"], errors="coerce"),
            "Close": pd.to_numeric(df["close"], errors="coerce"),
            "PreClose": pd.to_numeric(df["pre_close"], errors="coerce"),
            # Tushare: vol=手, amount=千元 -> 统一成股/元
            "Volume": pd.to_numeric(df["vol"], errors="coerce") * 100.0,
            "Amount": pd.to_numeric(df["amount"], errors="coerce") * 1000.0,
            "TsCode": df["ts_code"].astype(str),
        }
    )
    return out.sort_values(["Date", "Symbol"], ignore_index=True)


def validate(df: pd.DataFrame, days: list[str]) -> bool:
    ok = True
    n = len(df)
    got_days = df["Date"].nunique()
    dup = int(df.duplicated(["Date", "Symbol"]).sum())
    print(f"\n[校验] 行数={n:,}  交易日={got_days}/{len(days)}  重复键={dup}")
    if got_days != len(days):
        print(f"  ✗ 交易日数不符，缺失: {sorted(set(days) - set(df['Date']))}")
        ok = False
    if dup:
        print("  ✗ 存在重复 (Date, Symbol)")
        ok = False

    # OHLC 自洽：Low <= min(Open,Close) 且 max(Open,Close) <= High
    bad_hl = int(
        ((df["Low"] > df["High"]) | (df["Open"] > df["High"]) | (df["Close"] > df["High"])
         | (df["Open"] < df["Low"]) | (df["Close"] < df["Low"])).sum()
    )
    na_close = int(df["Close"].isna().sum())
    na_pre = int(df["PreClose"].isna().sum())
    nonpos_pre = int((df["PreClose"] <= 0).sum())
    print(f"  OHLC 不自洽行={bad_hl}  Close 缺失={na_close}  PreClose 缺失={na_pre}  PreClose<=0={nonpos_pre}")
    if bad_hl:
        print("  ✗ OHLC 不自洽（检查源数据是否有 0 价/停牌行）")
        ok = False
    if nonpos_pre:
        print("  ! 有 PreClose<=0 的行（新股/异常行），下游按 NaN 处理更安全")

    # 每日覆盖度，暴露半截日（接口分页截断/网络中断）
    per_day = df.groupby("Date")["Symbol"].nunique()
    loose = per_day[per_day < per_day.max() * 0.8]
    if not loose.empty:
        print(f"  ! 覆盖度明显偏低的交易日（<80% 中位覆盖）:\n{loose.to_string()}")
    print(f"  每日股票数: min={per_day.min()} median={int(per_day.median())} max={per_day.max()}")
    return ok


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=int, default=150, help="交易日数（默认 150）")
    ap.add_argument("--start", help="起始日 YYYYMMDD（与 --end 同用，忽略 --days 上限）")
    ap.add_argument("--end", help="结束日 YYYYMMDD（默认今天）")
    ap.add_argument("--out", default=str(PROJECT_ROOT / "data" / "daily_k_150d.parquet"),
                    help="输出 parquet 路径（默认 <项目根>/data/daily_k_150d.parquet）")
    ap.add_argument("--codes", help="可选：只保留这些 qlib 码，逗号分隔，如 SH600000,SZ000001")
    args = ap.parse_args(argv)

    client = TushareClient(load_token())
    try:
        candidates = resolve_candidates(client, args)
        print(f"[1/3] 候选交易日 {candidates[-1]} ~ {candidates[0]}，{len(candidates)} 天")
        days, raw = collect(client, candidates, args.days)
        print(f"      实际采用 {days[0]} ~ {days[-1]}，共 {len(days)} 天")
    finally:
        client.close()

    df = build_frame(raw)
    if args.codes:
        keep = {c.strip().upper() for c in args.codes.split(",") if c.strip()}
        df = df[df["Symbol"].isin(keep)].reset_index(drop=True)
        print(f"[3/3] 按 --codes 过滤后 {len(df):,} 行")

    out = Path(args.out).expanduser().resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(out, engine="pyarrow", compression="zstd", index=False)

    ok = validate(df, days)
    size_mb = out.stat().st_size / 1024 / 1024
    print(f"\n[输出] {out}  {size_mb:.2f} MB  {len(df):,} 行 × {len(df.columns)} 列")
    print(f"       列: {list(df.columns)}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
