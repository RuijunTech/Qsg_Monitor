"""DuckDB 存储层：分钟 bar 数据存储与查询（#34）

支持：
- 创建 bars_1m 表
- 批量插入 bar 数据（从 DataFrame）
- DuckDB 直接从 CSV 聚合（零内存占用）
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
        """批量插入 bar 数据（使用 INSERT OR REPLACE 避免重复键冲突）
        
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
            # 使用 INSERT OR REPLACE 避免重复键冲突（流式聚合会多次调用）
            con.execute("INSERT OR REPLACE INTO bars_1m SELECT * FROM bars")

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
    
    def aggregate_from_csv_direct(self, csv_path: Path, trade_date: str) -> int:
        """DuckDB 直接从 CSV 聚合（零内存占用，适合大文件）
        
        Args:
            csv_path: CSV 文件路径
            trade_date: 交易日期 YYYYMMDD
        
        Returns:
            聚合的 bar 数量
        """
        with duckdb.connect(str(self.db_path)) as con:
            # 删除当日旧数据
            con.execute("DELETE FROM bars_1m WHERE trade_date = ?", [trade_date])
            
            # DuckDB 直接扫描 CSV 并聚合（流式处理，不加载到内存）
            con.execute(f"""
                INSERT INTO bars_1m
                WITH tick_data AS (
                    SELECT 
                        code,
                        substr(CAST(time AS VARCHAR), 1, 5) || ':00' as minute,
                        time,
                        price,
                        high,
                        low,
                        acc_volume,
                        acc_turover,
                        ROW_NUMBER() OVER (PARTITION BY code, substr(CAST(time AS VARCHAR), 1, 5) ORDER BY time ASC) as first_row,
                        ROW_NUMBER() OVER (PARTITION BY code, substr(CAST(time AS VARCHAR), 1, 5) ORDER BY time DESC) as last_row
                    FROM read_csv_auto('{csv_path}', types={{'code': 'VARCHAR'}})
                ),
                minute_bars AS (
                    SELECT
                        code,
                        minute,
                        MAX(CASE WHEN first_row = 1 THEN price END) as open,
                        MAX(high) as high,
                        MIN(low) as low,
                        MAX(CASE WHEN last_row = 1 THEN price END) as close,
                        MAX(acc_volume) as max_volume,
                        MAX(acc_turover) as max_amount
                    FROM tick_data
                    GROUP BY code, minute
                ),
                with_increments AS (
                    SELECT
                        code,
                        minute,
                        open,
                        high,
                        low,
                        close,
                        max_volume - LAG(max_volume, 1, 0) OVER (PARTITION BY code ORDER BY minute) as volume,
                        max_amount - LAG(max_amount, 1, 0) OVER (PARTITION BY code ORDER BY minute) as amount
                    FROM minute_bars
                )
                SELECT
                    code,
                    '{trade_date}' as trade_date,
                    minute as time,
                    open,
                    high,
                    low,
                    close,
                    volume,
                    amount
                FROM with_increments
                ORDER BY code, time
            """)
            
            # 获取插入的行数
            result = con.execute("""
                SELECT COUNT(*) as count
                FROM bars_1m
                WHERE trade_date = ?
            """, [trade_date]).fetchone()
            
            return result[0] if result else 0
