"""分钟 K 线聚合任务入口（#34 Task 5）

⚠️ 警告：此脚本已废弃，将被统一的流式聚合架构替代
建议使用新的 streaming_bar_aggregator.py

用法：
  # 手动聚合指定日期
  python -m app.market.aggregate_bars --date 20260911
  
  # 聚合当日（默认）
  python -m app.market.aggregate_bars
  
  # 指定 tick 源文件
  python -m app.market.aggregate_bars --date 20260911 --csv /path/to/tick.csv
  
  # DuckDB直接处理模式（大文件推荐）
  python -m app.market.aggregate_bars --date 20260911 --direct
"""

import argparse
import time
from pathlib import Path
from datetime import datetime

from .bar_aggregator import BarAggregator
from .bar_storage import BarStorage


def main():
    parser = argparse.ArgumentParser(description="聚合分钟 K 线数据")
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
        "--direct",
        action="store_true",
        help="使用 DuckDB 直接处理模式（大文件推荐，避免内存溢出）"
    )
    
    args = parser.parse_args()
    
    # 确定 CSV 路径
    if args.csv:
        csv_path = Path(args.csv)
    else:
        csv_path = Path(f"/nas/qsg_monitor/csv/live-quote/{args.date}/tick.csv")
    
    if not csv_path.exists():
        print(f"❌ CSV 文件不存在: {csv_path}")
        return 1
    
    file_size_mb = csv_path.stat().st_size / 1024 / 1024
    
    print(f"=== 分钟 K 线聚合任务 ===")
    print(f"交易日期: {args.date}")
    print(f"CSV 路径: {csv_path}")
    print(f"文件大小: {file_size_mb:.1f} MB")
    
    # 文件大小检查
    if file_size_mb > 500 and not args.direct:
        print()
        print(f"⚠️  警告: 文件过大 ({file_size_mb:.1f} MB)")
        print(f"   可能导致内存不足，建议使用 --direct 模式")
        print(f"   或切换到新的流式聚合架构（streaming_bar_aggregator.py）")
        confirm = input("\n是否继续使用内存加载模式? (y/N): ")
        if confirm.lower() != 'y':
            print("已取消。建议使用: python -m app.market.aggregate_bars --date {args.date} --direct")
            return 0
    
    print()
    
    storage = BarStorage(db_path=args.db)
    
    if args.direct:
        # DuckDB 直接处理模式（零内存占用）
        print("📊 开始聚合（DuckDB 直接处理模式）...")
        start = time.time()
        bar_count = storage.aggregate_from_csv_direct(csv_path, args.date)
        elapsed = time.time() - start
        
        print(f"✅ 聚合完成: {bar_count} 根 bar")
        print(f"   耗时: {elapsed:.1f} 秒")
        print()
    else:
        # 传统内存加载模式
        print("📊 开始聚合（内存加载模式）...")
        start = time.time()
        agg = BarAggregator()
        bars = agg.aggregate_1m_from_file(csv_path)
        elapsed = time.time() - start
        
        print(f"✅ 聚合完成: {len(bars)} 根 bar")
        print(f"   股票数量: {bars['code'].nunique()} 只")
        print(f"   时间范围: {bars['time'].min()} ~ {bars['time'].max()}")
        print(f"   耗时: {elapsed:.1f} 秒")
        print()
        
        # 存储
        print("💾 存储到 DuckDB...")
        start = time.time()
        storage.insert_bars(bars, args.date)
        elapsed = time.time() - start
        
        print(f"✅ 存储完成: {len(bars)} 根 bar")
        print(f"   耗时: {elapsed:.1f} 秒")
        print()
    
    # 验证
    print("🔍 验证存储...")
    available_dates = storage.get_available_dates()
    if args.date in available_dates:
        print(f"✅ 验证通过: {args.date} 数据已存储")
    else:
        print(f"❌ 验证失败: {args.date} 数据未找到")
        return 1
    print()
    
    print(f"🎉 任务完成！交易日期: {args.date}")
    return 0


if __name__ == "__main__":
    exit(main())
