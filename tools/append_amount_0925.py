#!/usr/bin/env python3
"""维护 `data/amount_0925_last30.csv`（f7 的分母来源）。

f7 的公式是 ``amount[T] / mean(amount[T-1..T-20])``，**需要 21 天的数据**
（当日 + 前 20 个交易日）。平台导出的 xlsx 默认只给"最近 20 个交易日（含当日）"，
于是当日窗口永远差一天。本工具负责：

1. `--export <xlsx|csv>`：把平台导出合并进来（自动识别 ``688825.SH`` / ``SH688825``
   两种 symbol 写法，统一成 qlib 码）；
2. `--from-snapshot`：从实时快照段抓**全市场当日累计成交额**（快照字段 `amount`，
   单位=元）。**要在 09:25:00~09:25:30 之间跑**，取到的就是 9:25 集合竞价成交额；
   跑得越晚数值越大（09:30 后已含连续竞价成交）；
3. `--keep-days N`（默认 30）：滚动裁剪，只保留最近 N 个交易日 —— 保证 f7 永远
   有 ≥21 天可用。

用法::

    # 合并一份平台导出，并裁到 30 天
    service/.venv/bin/python tools/append_amount_0925.py --export ~/Downloads/auction_amount_last20days.xlsx

    # 盘中 09:25 抓当日（cron 建议 09:25:20 触发）
    service/.venv/bin/python tools/append_amount_0925.py --from-snapshot

    # 只体检，不改文件
    service/.venv/bin/python tools/append_amount_0925.py --report

退出码：0 成功；2 参数/数据源问题。
"""
from __future__ import annotations

import argparse
import csv
import os
import sys
from datetime import datetime
from pathlib import Path

SERVICE_ROOT = Path(__file__).resolve().parents[1] / "service"
REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SERVICE_ROOT))

DEFAULT_CSV = REPO_ROOT / "data" / "amount_0925_last30.csv"
COLUMNS = ("date", "symbol", "code", "amount")


def to_qlib_symbol(raw: str) -> str:
    """`688825.SH` / `SH688825` / `688825` → `SH688825`（与 f7 的 panel 列名一致）。"""
    text = str(raw or "").strip().upper()
    if not text:
        return ""
    if "." in text:                      # 688825.SH
        body, _, market = text.partition(".")
        return f"{market}{body.zfill(6)}"
    if len(text) >= 8 and text[:2].isalpha():   # SH688825
        return f"{text[:2]}{text[2:].zfill(6)}"
    return ""                            # 裸代码没有市场信息，丢弃


def load_csv(path: Path) -> dict[tuple[str, str], float]:
    rows: dict[tuple[str, str], float] = {}
    if not path.is_file():
        return rows
    with path.open(newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            day = str(row.get("date", "")).strip().replace("-", "")
            symbol = to_qlib_symbol(str(row.get("symbol", "")).strip())
            try:
                amount = float(row.get("amount"))
            except (TypeError, ValueError):
                continue
            if len(day) == 8 and day.isdigit() and symbol and amount > 0:
                rows[(day, symbol)] = amount
    return rows


def load_export(path: Path) -> dict[tuple[str, str], float]:
    """平台导出：xlsx（默认 sheet）或 csv，列 date/symbol/code/amount。"""
    rows: dict[tuple[str, str], float] = {}
    suffix = path.suffix.lower()
    if suffix in (".xlsx", ".xlsm"):
        try:
            import pandas as pd

            frame = pd.read_excel(path, sheet_name=0, dtype={"date": str, "symbol": str})
        except ImportError as exc:
            raise SystemExit(
                f"读取 xlsx 缺少依赖（{exc}）；装一下：\n"
                f"  service/.venv/bin/pip install openpyxl\n"
                f"或先在 Excel 里另存为 csv 再 --export 那个 csv"
            )
        records = frame.to_dict("records")
    else:
        with path.open(newline="", encoding="utf-8") as handle:
            records = list(csv.DictReader(handle))
    for record in records:
        day = str(record.get("date", "")).strip().replace("-", "")
        symbol = to_qlib_symbol(str(record.get("symbol", "")).strip())
        try:
            amount = float(record.get("amount"))
        except (TypeError, ValueError):
            continue
        if len(day) == 8 and day.isdigit() and symbol and amount > 0:
            rows[(day, symbol)] = amount
    return rows


def load_snapshot(date: str) -> dict[tuple[str, str], float]:
    """实时快照段 → 当日累计成交额（字段 `amount`，单位=元）。"""
    from app.persistence.snapshot_reader import MarketSnapshotReader

    segment = os.getenv("MARKET_SNAPSHOT_SEGMENT", "/dev/shm/qsg_agg_step1_snapshot")
    reader = MarketSnapshotReader(segment)
    if not reader.open():
        raise SystemExit(f"快照段打不开：{segment}（后端/链路没在跑？）")
    try:
        market_time = reader.market_time_ns()
        snaps = reader.read_snapshots()
    finally:
        reader.close()
    seconds = market_time / 1e9
    clock = f"{int(seconds // 3600):02d}:{int(seconds % 3600 // 60):02d}:{int(seconds % 60):02d}"
    if seconds > 9 * 3600 + 26 * 60:
        print(f"⚠ 快照时刻 {clock} 已过 09:26，取到的是「含连续竞价」的累计成交额，"
              f"不再等于 9:25 集合竞价成交额", file=sys.stderr)
    rows: dict[tuple[str, str], float] = {}
    for symbol, snap in snaps.items():
        amount = snap.get("amount")
        qlib = to_qlib_symbol(symbol)
        if qlib and isinstance(amount, (int, float)) and amount > 0:
            rows[(date, qlib)] = float(amount)
    print(f"快照时刻 {clock} → 取到 {len(rows)} 只票的当日累计成交额")
    return rows


def write_csv(path: Path, rows: dict[tuple[str, str], float], keep_days: int) -> None:
    days = sorted({day for day, _ in rows})
    if keep_days > 0 and len(days) > keep_days:
        keep = set(days[-keep_days:])
        rows = {k: v for k, v in rows.items() if k[0] in keep}
        days = sorted(keep)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(COLUMNS)
        for day, symbol in sorted(rows):
            writer.writerow([f"{day[:4]}-{day[4:6]}-{day[6:]}", symbol, symbol[2:], rows[(day, symbol)]])
    tmp.replace(path)
    print(f"写入 {path}：{len(rows)} 行 / {len(days)} 个交易日（{days[0]}~{days[-1]}）")


def report(rows: dict[tuple[str, str], float]) -> None:
    days = sorted({day for day, _ in rows})
    per_day: dict[str, int] = {}
    for day, _ in rows:
        per_day[day] = per_day.get(day, 0) + 1
    print(f"共 {len(days)} 个交易日（{days[0]}~{days[-1]}），{len(rows)} 行")
    print("最近 6 天：", ", ".join(f"{d}:{per_day[d]}" for d in days[-6:]))
    last = days[-1]
    window = days[-21:-1]                      # T-1..T-20
    print(f"最新日 {last} 的 f7 分母窗口需要 20 天，当前可用 {len(window)} 天"
          + ("  ✓" if len(window) >= 20 else "  ⚠ 不足（f7 会按实际天数）"))


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="维护 amount_0925_last30.csv（f7 分母来源）")
    parser.add_argument("--csv", default=str(DEFAULT_CSV), help="目标 CSV（默认 data/amount_0925_last30.csv）")
    parser.add_argument("--export", help="平台导出文件（xlsx/csv）")
    parser.add_argument("--from-snapshot", action="store_true", help="从实时快照段抓当日 9:25 成交额")
    parser.add_argument("--date", default=datetime.now().strftime("%Y%m%d"), help="--from-snapshot 的交易日")
    parser.add_argument("--keep-days", type=int, default=30, help="滚动保留天数（默认 30，保证 ≥21）")
    parser.add_argument("--report", action="store_true", help="只打印体检信息，不写文件")
    args = parser.parse_args(argv[1:])

    target = Path(args.csv).expanduser()
    rows = load_csv(target)
    print(f"现有 {target}：{len(rows)} 行")
    report(rows) if rows else None

    changed = 0
    if args.export:
        added = load_export(Path(args.export).expanduser())
        new_keys = [k for k in added if k not in rows or added[k] != rows[k]]
        rows.update(added)
        changed += len(new_keys)
        print(f"合并导出 {args.export}：{len(added)} 行，其中新增/更新 {len(new_keys)} 行")
    if args.from_snapshot:
        added = load_snapshot(args.date)
        rows.update(added)
        changed += len(added)
        print(f"合并快照：{len(added)} 行（date={args.date}）")

    if args.report and changed == 0:
        return 0
    write_csv(target, rows, args.keep_days)
    report(load_csv(target))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
