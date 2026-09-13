"""
加载前一交易日的涨停数据

功能：
1. 从 tushare_db 本地 API 获取涨停数据
2. 写入本地缓存
3. 供盘前初始化使用

用法：
    python -m scripts.load_prev_limit_data 20260910
    
输出：
    /nas/qsg_monitor/cache/prev_limit/20260910.json
"""

import json
import sys
from pathlib import Path

def load_prev_limit_list(trade_date: str) -> dict[str, dict]:
    """从 tushare_db 本地 API 获取涨停列表
    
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
    # 导入本地 API 客户端
    try:
        from app.market.tushare_local import query_local, is_available
    except ImportError:
        print("❌ 无法导入 tushare_local 模块")
        print("请确保在 service 目录下运行")
        sys.exit(1)
    
    # 检查 tushare_db 是否可用
    if not is_available():
        print("❌ tushare_db 本地 API 不可用 (http://127.0.0.1:8000)")
        print("请确保 tushare_db 服务正在运行")
        print("启动方式: cd /srv/tushare_db && python -m uvicorn api:app --host 127.0.0.1 --port 8000")
        sys.exit(1)
    
    try:
        # 查询涨停列表（limit="U" 表示涨停）
        # tushare_db API 不支持 fields 过滤，返回所有字段
        rows = query_local(
            "limit_list_d",
            {"trade_date": trade_date, "limit": "U"}
        )
    except Exception as e:
        print(f"❌ 查询失败: {e}")
        sys.exit(1)
    
    if not rows:
        print(f"⚠️  {trade_date} 没有涨停数据")
        return {}
    
    result = {}
    for row in rows:
        ts_code = row['ts_code']
        result[ts_code] = {
            'limit_times': int(row.get('limit_times', 1) or 1),
            'first_time': str(row.get('first_time', '') or ''),
            'last_time': str(row.get('last_time', '') or ''),
            'fc_ratio': float(row.get('fc_ratio', 0) or 0),
            'fd_amount': float(row.get('fd_amount', 0) or 0),
        }
    
    return result

def save_prev_limit_cache(date: str) -> int:
    """保存到本地缓存"""
    data = load_prev_limit_list(date)
    
    cache_dir = Path('/nas/qsg_monitor/cache/prev_limit')
    cache_dir.mkdir(parents=True, exist_ok=True)
    
    cache_file = cache_dir / f'{date}.json'
    
    with open(cache_file, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    
    print(f'✅ 保存昨日涨停数据: {len(data)} 只')
    print(f'   路径: {cache_file}')
    return len(data)

if __name__ == '__main__':
    if len(sys.argv) < 2:
        print('用法: python -m scripts.load_prev_limit_data 20260910')
        print('示例: python -m scripts.load_prev_limit_data 20260910')
        sys.exit(1)
    
    date = sys.argv[1]
    
    # 验证日期格式
    if len(date) != 8 or not date.isdigit():
        print('❌ 日期格式错误，应为 YYYYMMDD，例如: 20260910')
        sys.exit(1)
    
    count = save_prev_limit_cache(date)
    print(f'✅ 完成，共 {count} 只涨停股票')
