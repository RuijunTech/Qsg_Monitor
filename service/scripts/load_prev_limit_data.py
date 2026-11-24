"""生成「昨日涨停」回放缓存（供 app.market.prev_limit 读取）。

数据直接来自 Tushare 远程；不再依赖本地 tushare_db（127.0.0.1:8000）。

用法：
    python -m scripts.load_prev_limit_data 20260910 [--out DIR]

输出：
    <out>/20260910.json（out 默认取 QSG_PREV_LIMIT_CACHE_DIR，
    否则 /nas/qsg_monitor/cache/prev_limit）
"""

import json
import os
import sys
from pathlib import Path

DEFAULT_OUT = os.getenv("QSG_PREV_LIMIT_CACHE_DIR", "/nas/qsg_monitor/cache/prev_limit")


def load_prev_limit_list(trade_date: str) -> dict[str, dict]:
    """从 Tushare 远程获取涨停列表。

    Args:
        trade_date: 交易日期 YYYYMMDD

    Returns:
        {
            "000001.SZ": {
                "limit_times": 3,
                "first_time": "09:30:05",
                "last_time": "14:55:32",
                "fc_ratio": 128.5,
                "fd_amount": 25600.0
            },
            ...
        }
    """
    try:
        from app.market.tushare_remote import fetch_limit_list
    except ImportError:
        print("❌ 无法导入 tushare_remote 模块")
        print("请确保在 service 目录下运行")
        sys.exit(1)

    try:
        rows = fetch_limit_list(trade_date)
    except Exception as e:  # noqa: BLE001
        print(f"❌ 查询失败: {e}")
        sys.exit(1)

    ups = [r for r in rows if r.get("limit") == "U"]
    if not ups:
        print(f"⚠️  {trade_date} 没有涨停数据")
        return {}

    result = {}
    for row in ups:
        ts_code = row["ts_code"]
        result[ts_code] = {
            "limit_times": int(row.get("limit_times", 1) or 1),
            "first_time": str(row.get("first_time", "") or ""),
            "last_time": str(row.get("last_time", "") or ""),
            "fc_ratio": float(row.get("fc_ratio", 0) or 0),
            "fd_amount": float(row.get("fd_amount", 0) or 0),
        }

    return result


def save_prev_limit_cache(date: str, out_dir: str | None = None) -> int:
    """保存到本地缓存"""
    data = load_prev_limit_list(date)

    cache_dir = Path(out_dir or DEFAULT_OUT)
    cache_dir.mkdir(parents=True, exist_ok=True)

    cache_file = cache_dir / f"{date}.json"

    with open(cache_file, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    print(f"✅ 保存昨日涨停数据: {len(data)} 只")
    print(f"   路径: {cache_file}")
    return len(data)


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    out = None
    for i, a in enumerate(sys.argv[1:]):
        if a == "--out":
            out = sys.argv[i + 2]

    if not args:
        print("用法: python -m scripts.load_prev_limit_data 20260910 [--out DIR]")
        sys.exit(1)

    date = args[0]

    if len(date) != 8 or not date.isdigit():
        print("❌ 日期格式错误，应为 YYYYMMDD，例如: 20260910")
        sys.exit(1)

    count = save_prev_limit_cache(date, out)
    print(f"✅ 完成，共 {count} 只涨停股票")
