#!/usr/bin/env python3
"""
export_limit_ticks.py — 从 MDBX 落库导出当日触及涨停的标的 tick/order 数据。

工作流：
  1. 从 Tushare limit_list_d 获取前一交易日涨停股（连板判定基础）
  2. quote_export 全量导出 tick CSV 到临时文件，流式过滤涨停标的行，写小文件
  3. quote_export 全量导出 order CSV，同样流式过滤
  4. 删除临时全量文件

用法：
  cd /home/huajun/ai_projects/Qsg_Monitor
  python3 tools/export_limit_ticks.py \\
      --dbdir /tmp/qcopy/20260910 \\
      --out /nas/qsg_monitor/csv/live-quote/20260910 \\
      --prev-date 20260909

输出：
  <out>/limit_tick.csv   — 当日触及涨停标的的全量 tick
  <out>/limit_order.csv  — 当日触及涨停标的的全量 order

过滤逻辑：
  涨停标的 = tick 中 price >= upper_limit（任意时刻曾触及）的股票代码集合
  先扫一遍 tick CSV 收集代码集合，再扫两遍分别写出 tick/order
"""

import argparse
import csv
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import httpx


# ── Tushare ───────────────────────────────────────────────────────────
def load_token() -> str:
    for line in Path("~/.tushare_token").expanduser().read_text().splitlines():
        if line.startswith("TOKEN="):
            return line[6:].strip()
    raise ValueError("未找到 TUSHARE_TOKEN")


def fetch_prev_limit_codes(trade_date: str) -> set[str]:
    """获取指定交易日收盘涨停的 6 位代码集合（用于 --prev-date 参数展示）。"""
    try:
        token = load_token()
        resp = httpx.post("https://api.tushare.pro", json={
            "api_name": "limit_list_d",
            "token": token,
            "params": {"trade_date": trade_date, "limit_type": "U"},
            "fields": "ts_code,limit",
        }, timeout=15)
        data = resp.json()["data"]
        codes = set()
        for row in data["items"]:
            d = dict(zip(data["fields"], row))
            if d.get("limit") == "U":
                ts = d["ts_code"]  # e.g. 000523.SZ
                codes.add(ts.split(".")[0])
        return codes
    except Exception as e:
        print(f"  ⚠ Tushare 请求失败: {e}，不影响导出（昨日涨停仅供参考）")
        return set()


def fetch_sector_codes(trade_date: str) -> set[str]:
    """获取指定交易日所有题材成分股的 6 位代码集合（用于题材指数拟合）。"""
    try:
        token = load_token()
        resp = httpx.post("https://api.tushare.pro", json={
            "api_name": "kpl_concept_cons",
            "token": token,
            "params": {"trade_date": trade_date},
            "fields": "con_code",
        }, timeout=30)
        data = resp.json()["data"]
        codes = set()
        for row in data["items"]:
            con_code = row[0]  # e.g. 000001.SZ
            if con_code and len(con_code) >= 6:
                codes.add(con_code.split(".")[0])
        return codes
    except Exception as e:
        print(f"  ⚠ Tushare 题材数据获取失败: {e}，只导出涨停股")
        return set()


# ── quote_export 调用 ─────────────────────────────────────────────────
QUOTE_EXPORT = "/srv/quote/bin/quote_export"


def run_export(dbdir: str, only: str, tmp_dir: str) -> str:
    """调用 quote_export 导出到临时目录，阻塞等待完成，返回 CSV 路径。"""
    out_csv = os.path.join(tmp_dir, f"{only}.csv")
    cmd = [QUOTE_EXPORT, dbdir, "--only", only, "--out", tmp_dir]
    print(f"  运行: {' '.join(cmd)}")
    # 实时打印进度
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    for line in proc.stdout or []:
        print(f"  {line.rstrip()}")
    proc.wait()
    if proc.returncode != 0:
        raise RuntimeError(f"quote_export 失败，退出码 {proc.returncode}")
    if not os.path.exists(out_csv):
        raise FileNotFoundError(f"导出文件不存在: {out_csv}")
    size = os.path.getsize(out_csv) / 1024 / 1024 / 1024
    print(f"  导出完成: {out_csv} ({size:.2f} GB)")
    return out_csv


# ── 流式过滤 ──────────────────────────────────────────────────────────
def collect_limit_codes(tick_csv: str) -> set[str]:
    """第一遍扫 tick CSV，找出触及涨停价的股票代码。"""
    codes = set()
    count = 0
    with open(tick_csv, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            if row.get("price") == "price":
                continue  # 跳过重复表头
            try:
                price = float(row["price"])
                ul = float(row["upper_limit"])
                if ul > 0 and price >= ul:
                    codes.add(row["code"])
            except (ValueError, KeyError):
                continue
            count += 1
            if count % 1_000_000 == 0:
                print(f"    已扫描 {count:,} 行，涨停标的 {len(codes)} 只...")
    return codes


def filter_csv(src: str, out: str, codes: set[str], code_col: str = "code") -> int:
    """流式过滤 CSV，只保留指定代码的行。"""
    written = 0
    skipped_header = False
    with open(src, newline="", encoding="utf-8") as fin, \
         open(out, "w", newline="", encoding="utf-8") as fout:
        reader = csv.DictReader(fin)
        writer = csv.DictWriter(fout, fieldnames=reader.fieldnames or [])
        writer.writeheader()
        for row in reader:
            # 跳过 quote_export 每 5 万行插入的重复表头
            if row.get(code_col) == code_col:
                continue
            if row.get(code_col) in codes:
                writer.writerow(row)
                written += 1
            if written % 100_000 == 0 and written > 0:
                print(f"    已写入 {written:,} 行...")
    return written


# ── 主流程 ────────────────────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser(description="导出涨停标的 tick/order 数据")
    parser.add_argument("--dbdir", required=True, help="MDBX 目录（含 mdbx.dat）")
    parser.add_argument("--out", required=True, help="输出目录")
    parser.add_argument("--prev-date", help="前一交易日，如 20260909（用于打印连板信息）")
    parser.add_argument("--trade-date", help="当前交易日 YYYYMMDD（用于获取题材成分股，未指定则从 --out 路径推断）")
    parser.add_argument("--keep-full", action="store_true", help="保留全量 CSV（默认删除）")
    args = parser.parse_args()

    if not os.path.exists(os.path.join(args.dbdir, "mdbx.dat")):
        print(f"错误：{args.dbdir}/mdbx.dat 不存在", file=sys.stderr)
        print("提示：先运行 cp --sparse=always /srv/quote/data/<DATE>/mdbx.dat <dbdir>/mdbx.dat")
        sys.exit(1)

    os.makedirs(args.out, exist_ok=True)

    # 获取昨日涨停（仅供参考打印）
    if args.prev_date:
        print(f"\n获取 {args.prev_date} 涨停数据（Tushare）...")
        prev_codes = fetch_prev_limit_codes(args.prev_date)
        print(f"  昨日涨停 {len(prev_codes)} 只")

    # 推断当日交易日（用于获取题材成分股）
    trade_date = args.trade_date
    if not trade_date:
        # 从 --out 路径推断，如 /nas/.../20260911/ → 20260911
        out_basename = os.path.basename(args.out.rstrip('/'))
        if out_basename.isdigit() and len(out_basename) == 8:
            trade_date = out_basename
        else:
            print("  ⚠ 无法推断交易日期，未指定 --trade-date 且 --out 路径非 YYYYMMDD")

    print(f"\n{'='*60}")
    print(f"数据库：{args.dbdir}")
    print(f"输出目录：{args.out}")
    if trade_date:
        print(f"交易日期：{trade_date}")
    print(f"{'='*60}")

    with tempfile.TemporaryDirectory(prefix="qsg_export_",
                                       dir="/nas/qsg_monitor") as tmp_dir:
        # ── Step 1: 导出全量 tick ────────────────────────────────────
        print("\n[1/4] 导出全量 tick CSV（临时）...")
        full_tick = run_export(args.dbdir, "tick", tmp_dir)

        # ── Step 2: 扫描找涨停代码 + 获取题材成分股 ──────────────────
        print("\n[2/5] 扫描涨停标的...")
        limit_codes = collect_limit_codes(full_tick)
        print(f"  今日触及涨停：{len(limit_codes)} 只")
        print(f"  代码样本：{sorted(limit_codes)[:10]}")

        if not limit_codes:
            print("  未发现涨停标的，但将继续获取题材成分股")

        print("\n[3/5] 获取题材成分股...")
        sector_codes = set()
        if trade_date:
            sector_codes = fetch_sector_codes(trade_date)
            print(f"  题材成分股：{len(sector_codes)} 只")
        else:
            print("  ⚠ 未指定交易日期，跳过题材成分股获取")

        # 合并涨停股 + 题材成分股
        all_codes = limit_codes | sector_codes
        print(f"  合并后总计：{len(all_codes)} 只（涨停 {len(limit_codes)} + 题材 {len(sector_codes)}）")

        if not all_codes:
            print("  未发现任何目标股票，退出")
            sys.exit(0)

        # ── Step 4: 过滤写出 limit_tick.csv ─────────────────────────
        tick_out = os.path.join(args.out, "limit_tick.csv")
        print(f"\n[4/5] 过滤 tick → {tick_out}...")
        n_tick = filter_csv(full_tick, tick_out, all_codes, code_col="code")
        print(f"  写入 {n_tick:,} 条 tick")

        if args.keep_full:
            import shutil
            full_keep = os.path.join(args.out, "tick_full.csv")
            shutil.move(full_tick, full_keep)
            print(f"  全量 tick 已保留到 {full_keep}")
        # tempfile.TemporaryDirectory 退出时自动删除 tmp_dir

        # ── Step 5: 导出全量 order，过滤 ────────────────────────────
        print("\n[5/5] 导出全量 order CSV（临时）并过滤...")
        full_order = run_export(args.dbdir, "order", tmp_dir)
        order_out = os.path.join(args.out, "limit_order.csv")
        n_order = filter_csv(full_order, order_out, all_codes, code_col="code")
        print(f"  写入 {n_order:,} 条 order")

    print(f"\n{'='*60}")
    print("完成！输出文件：")
    for f in ["limit_tick.csv", "limit_order.csv"]:
        p = os.path.join(args.out, f)
        if os.path.exists(p):
            size = os.path.getsize(p) / 1024 / 1024
            lines = sum(1 for _ in open(p)) - 1
            print(f"  {p}  {size:.1f} MB  {lines:,} 行")
    print(f"\n使用方法：")
    print(f"  cd service")
    prev = args.prev_date or "20260909"
    print(f"  .venv/bin/python ../tools/market_check.py \\")
    print(f"      --date {prev} \\")
    print(f"      --csv {os.path.join(args.out, 'limit_tick.csv')} --once")


if __name__ == "__main__":
    main()
