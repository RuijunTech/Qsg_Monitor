#!/usr/bin/env python
"""一次性回补：用 MDBX 重放竞价窗口 tick，补齐当日「竞价」快照表。

背景：盘中重启后 live 模式会全速回放当日行情，而看板快照写入
（``signal_ingest._update_board_snapshots``）只采样「最新一条」共享内存快照，
09:20–09:30 竞价窗口可能被整段跳过；竞价表规则是 ``>=09:30 名单冻结``，
错过当天就再也补不上。本脚本把该窗口的 tick 按 0.5s 节奏重放，
复用线上同一条写入路径（``write_auction_snapshot``）UPSERT 两张表。

只写 ``first_board_auction_snapshot`` / ``consecutive_auction_snapshot``，
不碰盘中/容量等其它表；幂等，可重复执行。

用法（在 service/ 下、加载 .env.dev 后运行）：
    set -a; source .env.dev; set +a
    .venv/bin/python ../scripts/backfill_auction_snapshots.py --date 20261110
    # 预演（只统计不写库）
    .venv/bin/python ../scripts/backfill_auction_snapshots.py --date 20261110 --dry-run
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parents[1]
SERVICE_DIR = REPO_ROOT / "service"
sys.path.insert(0, str(SERVICE_DIR))

from app.board import consecutive_auction, first_board_auction  # noqa: E402
from app.board._snapshot_common import (  # noqa: E402
    SnapshotBatch,
    begin_batch,
    write_auction_snapshot,
)
from app.quote.codes import to_ts_code  # noqa: E402
from app.quote.csv_replay import parse_tick_time_ms  # noqa: E402

TZ = ZoneInfo("Asia/Shanghai")
MS_PER_NS = 1_000_000


def parse_hms(value: str) -> int:
    """'09:20:00' / '09:20' -> 当日毫秒数。"""
    parts = value.split(":")
    if len(parts) == 2:
        parts.append("0")
    if len(parts) != 3:
        raise argparse.ArgumentTypeError(f"非法时间: {value!r}")
    h, m, s = (int(p) for p in parts)
    return ((h * 60 + m) * 60 + s) * 1000


def iter_ticks(bin_path: Path, db_dir: Path):
    """启动 quote_live --catchup，逐行产出 tick dict（JSON Lines）。"""
    proc = subprocess.Popen(
        [str(bin_path), str(db_dir), "--catchup"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        bufsize=1 << 20,
    )
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.strip()
            if not line or not line.startswith("{"):
                continue
            try:
                tick = json.loads(line)
            except json.JSONDecodeError:
                continue
            if "code" in tick and "time" in tick:
                yield tick
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


def flush(date: str, state: dict[str, dict], dry_run: bool) -> tuple[int, int]:
    if not state:
        return 0, 0
    if dry_run:
        return 0, 0
    batch: SnapshotBatch = begin_batch(date, state)
    try:
        n1 = write_auction_snapshot(
            first_board_auction.TABLE,
            date,
            batch,
            lambda times: times == 0,
            align_price=True,
        )
        n2 = write_auction_snapshot(
            consecutive_auction.TABLE,
            date,
            batch,
            lambda times: times >= 1,
        )
        batch.commit()
        return n1, n2
    finally:
        batch.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--date", default=datetime.now(TZ).strftime("%Y%m%d"), help="交易日 YYYYMMDD")
    ap.add_argument("--db-root", default="/srv/quote/data", help="MDBX 根目录")
    ap.add_argument(
        "--bin",
        default=str(SERVICE_DIR / "bin" / "quote_live"),
        help="quote_live 可执行文件",
    )
    ap.add_argument("--start", default="09:20:00", help="窗口起点（含）")
    ap.add_argument("--end", default="09:30:00", help="窗口终点（不含）")
    ap.add_argument(
        "--flush-ms",
        type=int,
        default=500,
        help="按行情时间每 N 毫秒采样一次（对齐线上 0.5s 轮询）",
    )
    ap.add_argument("--dry-run", action="store_true", help="只统计不写库")
    args = ap.parse_args(argv)

    db_dir = Path(args.db_root) / args.date
    if not (db_dir / "mdbx.dat").is_file():
        print(f"[x] MDBX 不存在: {db_dir}", file=sys.stderr)
        return 2

    start_ms = parse_hms(args.start)
    end_ms = parse_hms(args.end)
    state: dict[str, dict] = {}
    bucket: int | None = None
    ticks = 0
    flushes = 0
    written1 = written2 = 0
    seen_codes: set[str] = set()

    for tick in iter_ticks(Path(args.bin), db_dir):
        ms = parse_tick_time_ms(tick["time"])
        if ms is None:
            continue
        if ms >= end_ms:
            break
        ticks += 1
        code = str(tick.get("code") or "")
        try:
            ts_code = to_ts_code(code)
        except ValueError:
            continue
        seen_codes.add(ts_code)
        state[ts_code] = {
            "tick_time_ns": ms * MS_PER_NS,
            "price": tick.get("price"),
            "pre_close": tick.get("pre_close"),
            "amount": tick.get("acc_turover"),
            "bid_p1": tick.get("bid_p1"),
            "bid_v1": tick.get("bid_v1"),
            "upper_limit": tick.get("upper_limit"),
        }
        if ms < start_ms:
            continue  # 先积累 09:20 前的状态，不写库
        current = ms // args.flush_ms
        if bucket is None:
            bucket = current
        elif current != bucket:
            bucket = current
            n1, n2 = flush(args.date, state, args.dry_run)
            written1 += n1
            written2 += n2
            flushes += 1

    if bucket is not None:
        n1, n2 = flush(args.date, state, args.dry_run)
        written1 += n1
        written2 += n2
        flushes += 1

    mode = "DRY-RUN" if args.dry_run else "写入"
    print(
        f"[✓] {args.date} {args.start}–{args.end} {mode}完成："
        f"tick={ticks} 标的={len(seen_codes)} 采样={flushes} "
        f"首板竞价处理行={written1} 连板竞价处理行={written2}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
