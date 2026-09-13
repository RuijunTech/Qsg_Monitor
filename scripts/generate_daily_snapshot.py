"""
每日静态快照生成脚本

功能：
1. 读取前一交易日收盘数据
2. 计算涨停价、跌停价
3. 加载题材、概念
4. 生成盘前静态快照

用法：
    python -m scripts.generate_daily_snapshot --date 20260911
    python -m scripts.generate_daily_snapshot --date 20260911 --force  # 强制覆盖
"""

import json
import argparse
from pathlib import Path
from datetime import datetime, timedelta
import sys

# 添加项目根目录到路径
sys.path.insert(0, str(Path(__file__).parent.parent))


def load_data_manifest() -> dict[str, dict]:
    """加载数据清单
    
    Returns:
        {
            "20260911": {
                "filename": "tick.csv",
                "range": "all",
                "type": "tick",
                "note": "9156MB"
            },
            ...
        }
    """
    manifest_path = Path("/nas/qsg_monitor/config/data_manifest.txt")
    
    if not manifest_path.exists():
        print("⚠️  数据清单不存在，请运行: bash scripts/scan_data_directory.sh")
        return {}
    
    manifest = {}
    
    with open(manifest_path, 'r', encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            
            # 跳过注释和空行
            if not line or line.startswith('#'):
                continue
            
            # 分离注释
            if '#' in line:
                content, note = line.split('#', 1)
                note = note.strip()
            else:
                content = line
                note = ''
            
            parts = content.split()
            if len(parts) < 4:
                continue
            
            date = parts[0]
            filename = parts[1]
            data_range = parts[2]
            data_type = parts[3]
            
            manifest[date] = {
                "filename": filename,
                "range": data_range,
                "type": data_type,
                "note": note
            }
    
    return manifest


def is_trading_day(date_str: str) -> bool:
    """简单判断是否为交易日
    
    规则：
    1. 不是周末
    2. （可选）不在节假日列表
    """
    dt = datetime.strptime(date_str, "%Y%m%d")
    
    # 周末
    if dt.weekday() >= 5:
        return False
    
    # TODO: 检查节假日列表
    
    return True


def get_prev_trading_date(date_str: str) -> str:
    """获取前一交易日（简单实现，假设去掉周末）"""
    dt = datetime.strptime(date_str, "%Y%m%d")
    
    # 简单规则：往前推1天（跳过周末）
    prev = dt - timedelta(days=1)
    while prev.weekday() >= 5:  # 周六、周日
        prev -= timedelta(days=1)
    
    return prev.strftime("%Y%m%d")


def load_prev_close_data(date: str) -> list[dict]:
    """从数据清单读取前一交易日的收盘数据
    
    假设数据来源：
    1. 数据清单配置文件
    2. CSV 最后一条 tick（收盘价）
    """
    import csv
    
    # 1. 加载数据清单
    manifest = load_data_manifest()
    if not manifest:
        return []
    
    # 2. 获取前一交易日
    prev_date = get_prev_trading_date(date)
    
    # 3. 从清单中查找文件
    if prev_date not in manifest:
        print(f"❌ 数据清单中不存在日期: {prev_date}")
        print(f"   请编辑 /nas/qsg_monitor/config/data_manifest.txt 添加该日期")
        print(f"   或运行: bash scripts/scan_data_directory.sh")
        return []
    
    file_info = manifest[prev_date]
    
    # 只使用 tick 数据
    if file_info['type'] != 'tick':
        print(f"⚠️  {prev_date} 没有 tick 数据，跳过")
        return []
    
    csv_path = Path(f"/nas/qsg_monitor/csv/live-quote/{prev_date}/{file_info['filename']}")
    
    if not csv_path.exists():
        print(f"❌ 文件不存在: {csv_path}")
        return []
    
    print(f"✅ 使用数据清单: {prev_date} → {file_info['filename']} ({file_info['range']} {file_info['type']})")
    if file_info['note']:
        print(f"   文件大小: {file_info['note']}")
    
    # 读取每只股票的最后一条 tick（收盘价）
    stocks = {}
    
    try:
        with open(csv_path, 'r', encoding='utf-8') as f:
            reader = csv.DictReader(f)
            for row in reader:
                code = row.get('code', '')
                if not code or len(code) != 6:
                    continue
                
                # 用最后一条覆盖（收盘价）
                stocks[code] = {
                    'code': code,
                    'ts_code': f"{code}.{'SH' if code.startswith(('6', '9')) else 'SZ'}",
                    'name': row.get('name', ''),
                    'prev_close': float(row.get('price', 0)),
                    'prev_high': float(row.get('high', 0)),
                    'prev_low': float(row.get('low', 0)),
                    'prev_volume': int(row.get('acc_volume', 0)),
                    'prev_amount': float(row.get('acc_turover', 0)),
                }
    
    except Exception as e:
        print(f"❌ 读取 CSV 失败: {e}")
        return []
    
    print(f"✅ 读取 {len(stocks)} 只股票的收盘数据（{prev_date}）")
    return list(stocks.values())


def calculate_limits(stocks: list[dict]) -> list[dict]:
    """计算涨停价、跌停价"""
    for stock in stocks:
        prev_close = stock['prev_close']
        
        # 主板/中小板：10%
        # 创业板/科创板：20%
        # 北交所：30%
        # ST：5%
        
        code = stock['code']
        name = stock['name']
        
        if 'ST' in name or 'st' in name:
            limit_pct = 0.05
        elif code.startswith('688') or code.startswith('689'):  # 科创板
            limit_pct = 0.20
        elif code.startswith('300'):  # 创业板
            limit_pct = 0.20
        elif code.startswith('8') or code.startswith('4'):  # 北交所
            limit_pct = 0.30
        else:  # 主板
            limit_pct = 0.10
        
        stock['upper_limit'] = round(prev_close * (1 + limit_pct), 2)
        stock['lower_limit'] = round(prev_close * (1 - limit_pct), 2)
        stock['limit_pct'] = limit_pct
    
    print(f"✅ 计算涨跌停价完成")
    return stocks


def load_concepts(date: str) -> dict[str, list[str]]:
    """加载题材、概念（占位，待实现）"""
    # TODO: 从 Tushare 或本地文件读取
    # 目前返回空字典
    return {}


def merge_concepts(stocks: list[dict], concepts: dict[str, list[str]]) -> list[dict]:
    """合并题材概念到股票数据"""
    for stock in stocks:
        code = stock['code']
        stock['concepts'] = concepts.get(code, [])
    
    return stocks


def generate_snapshot(date: str, force: bool = False) -> dict:
    """生成指定日期的静态快照"""
    
    # 1. 验证交易日
    if not is_trading_day(date):
        dt = datetime.strptime(date, "%Y%m%d")
        day_names = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
        day_name = day_names[dt.weekday()]
        print(f"❌ {date} 不是交易日 ({day_name})")
        return {"error": "not_trading_day"}
    
    output_dir = Path(f"/nas/qsg_monitor/snapshots/{date}")
    output_file = output_dir / "pre_open.json"
    
    # 检查是否已存在
    if output_file.exists() and not force:
        print(f"⚠️  快照已存在: {output_file}")
        print(f"   使用 --force 强制覆盖")
        return {"error": "file_exists"}
    
    # 创建目录
    output_dir.mkdir(parents=True, exist_ok=True)
    
    print(f"\n📊 开始生成 {date} 的静态快照...")
    print(f"   输出路径: {output_file}\n")
    
    # 1. 读取前一交易日收盘数据
    stocks = load_prev_close_data(date)
    if not stocks:
        return {"error": "no_data"}
    
    # 2. 计算涨跌停价
    stocks = calculate_limits(stocks)
    
    # 3. 加载题材概念
    concepts = load_concepts(date)
    stocks = merge_concepts(stocks, concepts)
    
    # 4. 生成快照数据
    snapshot = {
        "date": date,
        "type": "pre_open",
        "generated_at": datetime.now().isoformat(),
        "stock_count": len(stocks),
        "stocks": stocks
    }
    
    # 5. 保存文件
    with open(output_file, 'w', encoding='utf-8') as f:
        json.dump(snapshot, f, ensure_ascii=False, indent=2)
    
    # 6. 生成元数据
    metadata = {
        "date": date,
        "snapshots": {
            "pre_open": {
                "file": "pre_open.json",
                "generated_at": snapshot["generated_at"],
                "stock_count": len(stocks)
            }
        }
    }
    
    metadata_file = output_dir / "metadata.json"
    with open(metadata_file, 'w', encoding='utf-8') as f:
        json.dump(metadata, f, ensure_ascii=False, indent=2)
    
    print(f"\n✅ 快照生成成功！")
    print(f"   股票数量: {len(stocks)}")
    print(f"   文件大小: {output_file.stat().st_size / 1024:.1f} KB")
    print(f"   快照路径: {output_file}")
    
    return snapshot


def verify_snapshot(date: str) -> dict:
    """验证快照文件完整性"""
    
    snapshot_dir = Path(f"/nas/qsg_monitor/snapshots/{date}")
    snapshot_file = snapshot_dir / "pre_open.json"
    
    result = {
        "date": date,
        "exists": snapshot_file.exists(),
        "checks": []
    }
    
    if not snapshot_file.exists():
        result["checks"].append({"check": "file_exists", "passed": False, "message": f"文件不存在: {snapshot_file}"})
        return result
    
    # 检查文件大小
    file_size = snapshot_file.stat().st_size
    result["file_size_kb"] = file_size / 1024
    result["checks"].append({
        "check": "file_size",
        "passed": file_size > 1024,  # 至少 1KB
        "message": f"文件大小: {file_size / 1024:.1f} KB"
    })
    
    # 检查 JSON 格式
    try:
        with open(snapshot_file, 'r', encoding='utf-8') as f:
            data = json.load(f)
        
        result["checks"].append({"check": "json_valid", "passed": True, "message": "JSON 格式正确"})
        
        # 检查必需字段
        required_fields = ['date', 'type', 'stock_count', 'stocks']
        missing = [f for f in required_fields if f not in data]
        
        result["checks"].append({
            "check": "required_fields",
            "passed": len(missing) == 0,
            "message": f"缺少字段: {missing}" if missing else "必需字段完整"
        })
        
        # 检查股票数量
        stock_count = len(data.get('stocks', []))
        result["stock_count"] = stock_count
        result["checks"].append({
            "check": "stock_count",
            "passed": stock_count > 0,
            "message": f"股票数量: {stock_count}"
        })
        
        # 检查股票数据完整性
        if stock_count > 0:
            sample = data['stocks'][0]
            required_stock_fields = ['code', 'name', 'prev_close', 'upper_limit', 'lower_limit']
            missing_stock_fields = [f for f in required_stock_fields if f not in sample]
            
            result["checks"].append({
                "check": "stock_fields",
                "passed": len(missing_stock_fields) == 0,
                "message": f"股票字段缺失: {missing_stock_fields}" if missing_stock_fields else "股票字段完整"
            })
    
    except json.JSONDecodeError as e:
        result["checks"].append({"check": "json_valid", "passed": False, "message": f"JSON 解析失败: {e}"})
    except Exception as e:
        result["checks"].append({"check": "general", "passed": False, "message": f"验证失败: {e}"})
    
    # 汇总
    result["all_passed"] = all(c["passed"] for c in result["checks"])
    
    return result


def main():
    parser = argparse.ArgumentParser(description="生成每日静态快照")
    parser.add_argument("--date", required=True, help="交易日期 YYYYMMDD")
    parser.add_argument("--force", action="store_true", help="强制覆盖已存在的快照")
    parser.add_argument("--verify", action="store_true", help="验证快照文件")
    
    args = parser.parse_args()
    
    if args.verify:
        result = verify_snapshot(args.date)
        print(f"\n📋 快照验证结果（{args.date}）\n")
        print(f"文件存在: {'✅' if result['exists'] else '❌'}")
        if result['exists']:
            print(f"文件大小: {result.get('file_size_kb', 0):.1f} KB")
            print(f"股票数量: {result.get('stock_count', 0)}")
            print(f"\n检查项目:")
            for check in result['checks']:
                status = "✅" if check['passed'] else "❌"
                print(f"  {status} {check['check']}: {check['message']}")
            print(f"\n总体结果: {'✅ 通过' if result['all_passed'] else '❌ 失败'}")
        sys.exit(0 if result.get('all_passed', False) else 1)
    
    else:
        snapshot = generate_snapshot(args.date, force=args.force)
        if 'error' in snapshot:
            sys.exit(1)


if __name__ == "__main__":
    main()
