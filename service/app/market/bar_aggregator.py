"""日内分钟 K 线聚合器（#34）

从 tick CSV 聚合生成分钟 bar（OHLCV）：
- 按 code + HH:MM 分组聚合，集合竞价 tick 也按其自身分钟成 bar（不做 09:15-09:25 特殊合并）
- Volume/Amount 按分钟取末条累计值，再按 code 做跨分钟差分得增量
"""

import pandas as pd
from pathlib import Path
from typing import Union


class BarAggregator:
    """分钟 bar 聚合器"""

    def aggregate_1m_from_csv(self, csv_input: Union[str, Path, object]) -> pd.DataFrame:
        """从 CSV 聚合 1 分钟 bar
        
        Args:
            csv_input: CSV 文件路径或 StringIO 对象
        
        Returns:
            DataFrame with columns: code, time, open, high, low, close, volume, amount
        """
        # 读取 CSV，强制 code 为字符串
        df = pd.read_csv(csv_input, dtype={'code': str})
        
        if df.empty:
            return pd.DataFrame(columns=['code', 'time', 'open', 'high', 'low', 'close', 'volume', 'amount'])
        
        # 提取分钟（HH:MM）
        df['minute'] = df['time'].str[:5] + ':00'
        
        # 按 code + minute 分组聚合
        bars = []
        for (code, minute), group in df.groupby(['code', 'minute'], sort=False):
            group = group.sort_values('time')
            
            # OHLC
            open_price = group.iloc[0]['price']
            high_price = group['high'].max()  # 使用 high 字段（最高价）
            low_price = group['low'].min()    # 使用 low 字段（最低价）
            close_price = group.iloc[-1]['price']
            
            # Volume/Amount: 取该分钟最后一条的累计值
            # 增量 = 当前分钟末累计值 - 上一分钟末累计值（跨分钟处理在后续优化）
            volume = group.iloc[-1]['acc_volume']
            amount = group.iloc[-1]['acc_turover']
            
            bars.append({
                'code': code,
                'time': minute,
                'open': open_price,
                'high': high_price,
                'low': low_price,
                'close': close_price,
                'volume': volume,
                'amount': amount,
            })
        
        result = pd.DataFrame(bars)
        
        # 计算增量（按 code 分组，volume/amount 差分）
        if not result.empty:
            result = result.sort_values(['code', 'time']).reset_index(drop=True)
            result['volume'] = result.groupby('code')['volume'].diff().fillna(result['volume'])
            result['amount'] = result.groupby('code')['amount'].diff().fillna(result['amount'])
        
        return result
    
    def aggregate_1m_from_file(self, csv_path: Union[str, Path]) -> pd.DataFrame:
        """从文件路径聚合 1 分钟 bar"""
        return self.aggregate_1m_from_csv(csv_path)
