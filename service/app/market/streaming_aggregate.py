"""流式 Bar 聚合命令行入口

用法：
  # 回放模式：从 CSV 流式聚合
  python -m app.market.streaming_aggregate --date 20260911
  
  # 指定 CSV 路径
  python -m app.market.streaming_aggregate --date 20260911 --csv /path/to/tick.csv
  
  # 指定回放速度（倍率）
  python -m app.market.streaming_aggregate --date 20260911 --speed 10.0
  
  # 实盘模式（待实现）
  python -m app.market.streaming_aggregate --realtime
"""

import argparse
import asyncio
import time
from pathlib import Path
from datetime import datetime

from .streaming_bar_aggregator import aggregate_from_csv
from .bar_storage import BarStorage


async def main_async():
    parser = argparse.ArgumentParser(description="流式 Bar 聚合（统一架构）")
    parser.add_argument(
        "--date",
        type=str,
        default=datetime.now().strftime("%Y%m%d"),
        help="交易日期 YYYYMMDD（默认当日）"
    )
    parser.add_argument(
        "--csv",
        type=str,
        default=None,
        help="tick CSV 路径（默认 /nas/qsg_monitor/csv/live-quote/{date}/tick.csv）"
    )
    parser.add_argument(
        "--db",
        type=str,
        default="/nas/qsg_monitor/data/bars.duckdb",
        help="DuckDB 路径"
    )
    parser.add_argument(
        "--speed",
        type=float,
        default=0.0,
        help="回放速度倍率（0 = 全速，默认）"
    )
    parser.add_argument(
        "--realtime",
        action="store_true",
        help="实时模式（从共享内存读取，待实现）"
    )
    
    args = parser.parse_args()
    
    if args.realtime:
        print("❌ 实时模式待实现（需要共享内存读取器）")
        return 1
    
    # 回放模式
    if args.csv:
        csv_path = Path(args.csv)
    else:
        csv_path = Path(f"/nas/qsg_monitor/csv/live-quote/{args.date}/tick.csv")
        # 优先使用 limit_tick.csv（如果存在）
        limit_csv = csv_path.parent / "limit_tick.csv"
        if limit_csv.exists():
            csv_path = limit_csv
    
    if not csv_path.exists():
        print(f"❌ CSV 文件不存在: {csv_path}")
        return 1
    
    file_size_mb = csv_path.stat().st_size / 1024 / 1024
    
    print(f"=== 流式 Bar 聚合（统一架构） ===")
    print(f"交易日期: {args.date}")
    print(f"CSV 路径: {csv_path}")
    print(f"文件大小: {file_size_mb:.1f} MB")
    print(f"回放速度: {'全速' if args.speed == 0 else f'{args.speed}x'}")
    print()
    
    # 流式聚合
    print("📊 开始流式聚合...")
    start = time.time()
    
    try:
        await aggregate_from_csv(
            csv_path=str(csv_path),
            trade_date=args.date,
            db_path=args.db,
            speed=args.speed
        )
        
        elapsed = time.time() - start
        
        # 验证结果
        storage = BarStorage(args.db)
        available_dates = storage.get_available_dates()
        
        if args.date in available_dates:
            print(f"✅ 聚合完成")
            print(f"   耗时: {elapsed:.1f} 秒")
            print(f"   内存占用: 恒定（只保留当前分钟窗口）")
            print()
            
            # 简单统计
            print("🔍 验证存储...")
            print(f"✅ 验证通过: {args.date} 数据已存储")
            print()
        else:
            print(f"❌ 聚合失败: {args.date} 数据未找到")
            return 1
        
        print(f"🎉 任务完成！交易日期: {args.date}")
        return 0
    
    except Exception as e:
        print(f"❌ 聚合失败: {e}")
        import traceback
        traceback.print_exc()
        return 1


def main():
    return asyncio.run(main_async())


if __name__ == "__main__":
    exit(main())
