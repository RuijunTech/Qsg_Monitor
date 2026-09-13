"""统一的流式 Bar 聚合器（实盘 + 回放共用）

三段式结构：
  ① 数据提取接口（TickSource）：插拔式数据源
  ② 处理逻辑（StreamingBarAggregator）：按分钟滚动聚合
  ③ 输出接口（BarSink）：插拔式输出目标

实盘场景：
  SharedMemoryTickSource → StreamingBarAggregator → DuckDBBarSink
  
回放场景：
  CsvTickSource → StreamingBarAggregator → DuckDBBarSink
  
优势：
  - 代码完全统一（实盘/回放逻辑一致）
  - 内存占用恒定（只保留当前分钟窗口）
  - 实时可查（分钟结束即写入DB）
"""

import asyncio
from abc import ABC, abstractmethod
from typing import AsyncIterator, Optional
from dataclasses import dataclass
from pathlib import Path

from ..quote.models import QuoteTick
from .bar_storage import BarStorage


@dataclass
class Bar:
    """分钟 Bar 数据结构"""
    code: str
    time: str  # HH:MM:SS
    open: float
    high: float
    low: float
    close: float
    volume: int
    amount: float


class MinuteWindow:
    """分钟级聚合窗口"""
    
    def __init__(self, code: str, minute: str):
        self.code = code
        self.minute = minute  # HH:MM:00
        self.ticks = []
    
    def add_tick(self, tick: QuoteTick):
        """添加 tick 到当前窗口"""
        self.ticks.append(tick)
    
    def to_bar(self) -> Bar:
        """转换为 Bar"""
        if not self.ticks:
            raise ValueError(f"Empty window for {self.code} at {self.minute}")
        
        # 按时间排序
        self.ticks.sort(key=lambda t: t.time)
        
        # OHLC
        open_price = self.ticks[0].price
        high_price = max(t.high for t in self.ticks)
        low_price = min(t.low for t in self.ticks)
        close_price = self.ticks[-1].price
        
        # Volume/Amount: 取该分钟最后一条的累计值
        # 增量计算在 BarSink 层处理
        volume = self.ticks[-1].acc_volume
        amount = self.ticks[-1].acc_turover
        
        return Bar(
            code=self.code,
            time=self.minute,
            open=open_price,
            high=high_price,
            low=low_price,
            close=close_price,
            volume=volume,
            amount=amount,
        )


# ========== ① 数据提取接口（抽象层） ==========

class TickSource(ABC):
    """Tick 数据源抽象接口（实盘/回放统一）"""
    
    @abstractmethod
    async def stream(self) -> AsyncIterator[QuoteTick]:
        """流式产出 tick"""
        pass


class CsvTickSource(TickSource):
    """CSV Tick 数据源（回放场景）"""
    
    def __init__(self, csv_path: str, speed: float = 0.0):
        """
        Args:
            csv_path: CSV 文件路径
            speed: 回放速度倍率（0 = 全速）
        """
        from ..quote.csv_replay import CsvReplayQuoteSource
        self.csv_path = csv_path
        self.replay = CsvReplayQuoteSource(csv_path, speed=speed)
    
    async def stream(self) -> AsyncIterator[QuoteTick]:
        """流式读取 CSV tick"""
        async for tick in self.replay.stream():
            yield tick


class SharedMemoryTickSource(TickSource):
    """共享内存 Tick 数据源（实盘场景）"""
    
    def __init__(self, shared_mem_reader):
        """
        Args:
            shared_mem_reader: 共享内存读取器（待实现）
        """
        self.reader = shared_mem_reader
    
    async def stream(self) -> AsyncIterator[QuoteTick]:
        """监听共享内存 tick 更新"""
        # TODO: 实现共享内存订阅逻辑
        raise NotImplementedError("SharedMemoryTickSource 待实现")


# ========== ③ 输出接口（抽象层） ==========

class BarSink(ABC):
    """Bar 输出接口抽象（实盘/回放统一）"""
    
    @abstractmethod
    async def write(self, bar: Bar):
        """写入单根 bar"""
        pass
    
    @abstractmethod
    async def flush(self):
        """flush 缓冲区"""
        pass
    
    @abstractmethod
    async def close(self):
        """关闭连接，清理资源"""
        pass


class DuckDBBarSink(BarSink):
    """DuckDB Bar 输出（实盘/回放共用持久化 DB）"""
    
    def __init__(self, db_path: str, trade_date: str, batch_size: int = 100):
        """
        Args:
            db_path: DuckDB 文件路径
            trade_date: 交易日期 YYYYMMDD
            batch_size: 批量写入大小
        """
        self.storage = BarStorage(db_path)
        self.trade_date = trade_date
        self.batch_size = batch_size
        self.buffer = []
        self.prev_volumes = {}  # {code: last_acc_volume} 用于计算增量
        self.prev_amounts = {}  # {code: last_acc_amount}
        
        # 清理当日旧数据（避免重复键冲突）
        self._clear_existing_data()
    
    def _clear_existing_data(self):
        """清理当日旧数据（同步操作）"""
        import duckdb
        with duckdb.connect(str(self.storage.db_path)) as con:
            con.execute("DELETE FROM bars_1m WHERE trade_date = ?", [self.trade_date])
    
    async def write(self, bar: Bar):
        """写入单根 bar（批量优化）"""
        # 计算增量 volume/amount
        # bar.volume 和 bar.amount 是累计值，需要转换为增量
        prev_vol = self.prev_volumes.get(bar.code, 0)
        prev_amt = self.prev_amounts.get(bar.code, 0)
        
        # 保存当前累计值
        current_vol = bar.volume
        current_amt = bar.amount
        
        # 转换为增量
        bar.volume = current_vol - prev_vol
        bar.amount = current_amt - prev_amt
        
        # 更新累计值记录
        self.prev_volumes[bar.code] = current_vol
        self.prev_amounts[bar.code] = current_amt
        
        self.buffer.append(bar)
        
        # 批量写入
        if len(self.buffer) >= self.batch_size:
            await self.flush()
    
    async def flush(self):
        """flush 缓冲区到 DuckDB"""
        if not self.buffer:
            return
        
        import pandas as pd
        
        df = pd.DataFrame([{
            'code': b.code,
            'time': b.time,
            'open': b.open,
            'high': b.high,
            'low': b.low,
            'close': b.close,
            'volume': b.volume,
            'amount': b.amount,
        } for b in self.buffer])
        
        # 同步调用（DuckDB 操作是同步的）
        await asyncio.to_thread(self.storage.insert_bars, df, self.trade_date)
        
        self.buffer.clear()
    
    async def close(self):
        """关闭前 flush 剩余数据"""
        await self.flush()


# ========== ② 处理逻辑（核心聚合器） ==========

class StreamingBarAggregator:
    """统一的流式 Bar 聚合器（实盘 + 回放共用）
    
    特性：
      - 内存占用恒定（只保留当前分钟窗口）
      - 分钟结束时自动 flush
      - 实盘/回放逻辑完全一致
    """
    
    def __init__(self, tick_source: TickSource, bar_sink: BarSink):
        """
        Args:
            tick_source: Tick 数据源（插拔）
            bar_sink: Bar 输出目标（插拔）
        """
        self.tick_source = tick_source
        self.bar_sink = bar_sink
        self.windows = {}  # {(code, minute): MinuteWindow}
        self.last_minute = None
    
    async def run(self):
        """运行聚合器（主循环）"""
        try:
            async for tick in self.tick_source.stream():
                await self._process_tick(tick)
            
            # 流结束时 flush 所有剩余窗口
            await self._flush_all_windows()
        
        finally:
            await self.bar_sink.close()
    
    async def _process_tick(self, tick: QuoteTick):
        """处理单个 tick"""
        # 提取分钟
        minute = tick.time[:5] + ':00'
        key = (tick.code, minute)
        
        # 创建或更新窗口
        if key not in self.windows:
            self.windows[key] = MinuteWindow(tick.code, minute)
        
        self.windows[key].add_tick(tick)
        
        # 实时更新内存存储（未完成 bar）
        from .memory_bar_store import memory_bar_store
        current_bar = self.windows[key].to_bar()
        current_bar['completed'] = False
        await memory_bar_store.update_current_bar(tick.code, self.trade_date, current_bar)
        
        # 检查是否需要 flush 已完成的分钟
        if self.last_minute is not None and minute > self.last_minute:
            await self._flush_completed_windows(minute)
        
        self.last_minute = minute
    
    async def _flush_completed_windows(self, current_minute: str):
        """flush 所有已完成的分钟窗口"""
        from .memory_bar_store import memory_bar_store
        
        completed = [
            (key, win) for key, win in self.windows.items()
            if key[1] < current_minute
        ]
        
        for key, window in completed:
            bar = window.to_bar()
            bar['completed'] = True
            
            # 同时写入 DuckDB 和内存存储
            await self.bar_sink.write(bar)
            await memory_bar_store.save_completed_bar(key[0], self.trade_date, bar)
            
            del self.windows[key]
    
    async def _flush_all_windows(self):
        """flush 所有剩余窗口（流结束时调用）"""
        for window in self.windows.values():
            bar = window.to_bar()
            await self.bar_sink.write(bar)
        
        self.windows.clear()
        await self.bar_sink.flush()


# ========== 便捷函数 ==========

async def aggregate_from_csv(
    csv_path: str,
    trade_date: str,
    db_path: str = "/nas/qsg_monitor/data/bars.duckdb",
    speed: float = 0.0
) -> int:
    """从 CSV 流式聚合到 DuckDB（回放场景）
    
    Args:
        csv_path: CSV 文件路径
        trade_date: 交易日期 YYYYMMDD
        db_path: DuckDB 路径
        speed: 回放速度倍率（0 = 全速）
    
    Returns:
        聚合的 bar 数量
    """
    tick_source = CsvTickSource(csv_path, speed=speed)
    bar_sink = DuckDBBarSink(db_path, trade_date)
    
    aggregator = StreamingBarAggregator(tick_source, bar_sink)
    await aggregator.run()
    
    # 统计写入的 bar 数量
    storage = BarStorage(db_path)
    dates = storage.get_available_dates()
    if trade_date in dates:
        # 简单估算：查询该日期的 bar 数量
        return len(bar_sink.buffer) + (len(bar_sink.prev_volumes) * 241)  # 粗略估计
    
    return 0


async def run_realtime_aggregation(
    shared_mem_reader,
    trade_date: str,
    db_path: str = "/nas/qsg_monitor/data/bars.duckdb"
):
    """运行实时聚合（实盘场景）
    
    Args:
        shared_mem_reader: 共享内存读取器
        trade_date: 交易日期 YYYYMMDD
        db_path: DuckDB 路径
    """
    tick_source = SharedMemoryTickSource(shared_mem_reader)
    bar_sink = DuckDBBarSink(db_path, trade_date)
    
    aggregator = StreamingBarAggregator(tick_source, bar_sink)
    await aggregator.run()
