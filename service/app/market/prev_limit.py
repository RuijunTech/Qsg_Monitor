"""前一交易日涨停数据管理

功能：
1. 从缓存加载昨日涨停数据
2. 提供查询接口
3. 供快照填充 prev_times 字段使用
"""

import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

# 全局缓存
prev_limit_dict: dict[str, dict] = {}

def load_prev_limit_from_cache(date: str) -> dict[str, dict]:
    """从缓存加载昨日涨停数据
    
    Args:
        date: 交易日期 YYYYMMDD
        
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
    global prev_limit_dict
    
    cache_file = Path(f'/nas/qsg_monitor/cache/prev_limit/{date}.json')
    
    if not cache_file.exists():
        logger.warning(f'⚠️  昨日涨停缓存不存在: {cache_file}')
        prev_limit_dict = {}
        return {}
    
    try:
        with open(cache_file, 'r', encoding='utf-8') as f:
            data = json.load(f)
        
        prev_limit_dict = data
        logger.info(f'✅ 加载昨日涨停数据: {len(data)} 只')
        return data
    
    except Exception as e:
        logger.error(f'❌ 加载昨日涨停数据失败: {e}')
        prev_limit_dict = {}
        return {}

def get_prev_limit_times(ts_code: str) -> int:
    """获取股票昨日连板次数
    
    Args:
        ts_code: 股票代码，如 "000001.SZ"
        
    Returns:
        昨日连板次数，0 表示未涨停
    """
    return prev_limit_dict.get(ts_code, {}).get('limit_times', 0)

def is_prev_limit(ts_code: str) -> bool:
    """是否昨日涨停
    
    Args:
        ts_code: 股票代码，如 "000001.SZ"
        
    Returns:
        True 表示昨日涨停
    """
    return ts_code in prev_limit_dict

def get_prev_limit_info(ts_code: str) -> dict | None:
    """获取昨日涨停详细信息
    
    Args:
        ts_code: 股票代码，如 "000001.SZ"
        
    Returns:
        昨日涨停详细信息，None 表示未涨停
    """
    return prev_limit_dict.get(ts_code)

def get_all_prev_limit() -> dict[str, dict]:
    """获取所有昨日涨停数据
    
    Returns:
        全部昨日涨停数据字典
    """
    return prev_limit_dict.copy()

def clear_cache():
    """清空缓存（用于测试或重新加载）"""
    global prev_limit_dict
    prev_limit_dict = {}
    logger.info('🗑️  已清空昨日涨停缓存')
