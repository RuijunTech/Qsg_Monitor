"""DuckDB 存储层：分钟 bar 数据存储与查询（#34）

支持：
- 创建 bars_1m 表
- 批量插入 bar 数据
- 按 code + 时间范围查询
"""

import duckdb
import pandas as pd
from pathlib import Path
from typing import Optional


class BarStorage:
    """分钟 bar 存储层（DuckDB）"""

    def __init__(self, db_path: str = "/nas/qsg_monitor/data/bars.duckdb"):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _init_db(self):
        """初始化数据库表"""
        with duckdb.connect(str(self.db_path)) as con:
            con.execute("""
                CREATE TABLE IF NOT EXISTS bars_1m (
                    code VARCHAR,
                    trade_date VARCHAR,
                    time VARCHAR,
                    open DOUBLE,
                    high DOUBLE,
                    low DOUBLE,
                    close DOUBLE,
                    volume BIGINT,
                    amount DOUBLE,
                    PRIMARY KEY (code, trade_date, time)
                );
            """)
            # 索引优化查询
            con.execute("""
                CREATE INDEX IF NOT EXISTS idx_bars_code_date 
                ON bars_1m (code, trade_date);
            """)

    def insert_bars(self, bars: pd.DataFrame, trade_date: str):
        """批量插入 bar 数据
        
        Args:
            bars: DataFrame with columns: code, time, open, high, low, close, volume, amount
            trade_date: 交易日期 YYYYMMDD
        """
        if bars.empty:
            return
        
        # 添加 trade_date 列，确保列顺序与表结构一致
        bars = bars.copy()
        bars['trade_date'] = trade_date
        bars = bars[['code', 'trade_date', 'time', 'open', 'high', 'low', 'close', 'volume', 'amount']]
        
        with duckdb.connect(str(self.db_path)) as con:
            # 删除当日旧数据（支持重新聚合）
            con.execute("DELETE FROM bars_1m WHERE trade_date = ?", [trade_date])
            # 插入新数据
            con.execute("INSERT INTO bars_1m SELECT * FROM bars")

    def query_bars(
        self,
        code: str,
        trade_date: str,
        start_time: Optional[str] = None,
        end_time: Optional[str] = None
    ) -> pd.DataFrame:
        """查询指定股票的分钟 bar
        
        Args:
            code: 股票代码（6位）
            trade_date: 交易日期 YYYYMMDD
            start_time: 起始时间 HH:MM:SS，默认 09:15:00
            end_time: 结束时间 HH:MM:SS，默认 15:00:00
        
        Returns:
            DataFrame with columns: time, open, high, low, close, volume, amount
        """
        start_time = start_time or "09:15:00"
        end_time = end_time or "15:00:00"
        
        with duckdb.connect(str(self.db_path)) as con:
            result = con.execute("""
                SELECT time, open, high, low, close, volume, amount
                FROM bars_1m
                WHERE code = ? 
                  AND trade_date = ?
                  AND time >= ?
                  AND time <= ?
                ORDER BY time
            """, [code, trade_date, start_time, end_time]).df()
        
        return result

    def get_available_dates(self) -> list[str]:
        """获取已存储的交易日期列表"""
        with duckdb.connect(str(self.db_path)) as con:
            result = con.execute("""
                SELECT DISTINCT trade_date
                FROM bars_1m
                ORDER BY trade_date DESC
            """).df()
        
        return result['trade_date'].tolist() if not result.empty else []
