"""实时 Bar 缓存（内存优化版本）

设计原则：
1. 只保留当前分钟窗口（清理已完成的分钟）
2. 每个股票只保留最新 20 个 tick（足够计算 OHLC）
3. 目标内存占用：< 100MB
"""

from dataclasses import dataclass, field
from typing import Dict, Optional
from datetime import datetime
import gc
import threading
import time

# 清理后 gc 的最小间隔（秒）：tick 窗口没有环引用，gc 只是兜底，
# 全量 gc 很贵（几十 ms），不能每次分钟切换都跑。
GC_MIN_INTERVAL_S = 30.0

from ..quote.models import QuoteTick


@dataclass
class MinuteWindow:
    """单个股票的分钟窗口（内存优化）"""
    code: str
    minute: str  # "HH:MM:00"
    ticks: list[QuoteTick] = field(default_factory=list)
    
    # 缓存 OHLC 避免重复计算
    _cached_bar: Optional[dict] = None
    _cache_valid: bool = False
    
    MAX_TICKS = 20  # 每个窗口最多保留 20 个 tick
    
    def add_tick(self, tick: QuoteTick):
        """添加 tick（限制数量）"""
        self.ticks.append(tick)
        
        # 限制 tick 数量（保留最新的）
        if len(self.ticks) > self.MAX_TICKS:
            self.ticks = self.ticks[-self.MAX_TICKS:]
        
        self._cache_valid = False
    
    def to_bar(self) -> Optional[dict]:
        """转换为 bar（带缓存）"""
        if not self.ticks:
            return None
        
        # 如果缓存有效，直接返回
        if self._cache_valid and self._cached_bar:
            return self._cached_bar
        
        # 重新计算
        self.ticks.sort(key=lambda t: t.time)
        first_tick = self.ticks[0]
        last_tick = self.ticks[-1]
        
        # 计算增量 volume/amount
        volume = last_tick.acc_volume - (self.ticks[-2].acc_volume if len(self.ticks) > 1 else 0)
        amount = last_tick.acc_turover - (self.ticks[-2].acc_turover if len(self.ticks) > 1 else 0)
        
        self._cached_bar = {
            "time": self.minute,
            "open": first_tick.price,
            "high": max(t.price for t in self.ticks if t.price > 0),  # 过滤 0 价格
            "low": min(t.price for t in self.ticks if t.price > 0),
            "close": last_tick.price,
            "volume": max(0, volume),  # 避免负数
            "amount": max(0.0, amount),
            "completed": False  # 标记为未完成
        }
        
        self._cache_valid = True
        return self._cached_bar
    
    def memory_size(self) -> int:
        """估算内存占用（字节）"""
        # 每个 tick 约 200 字节（保守估计）
        return len(self.ticks) * 200 + 1024  # + 1KB overhead


class RealtimeBarCache:
    """全局实时 Bar 缓存（线程安全，内存优化）
    
    内存占用估算：
    - 5000 只股票 × 20 tick × 200 字节 = 20MB
    - 实际运行时通常 < 1000 只活跃股票 = 4MB
    """
    
    def __init__(self):
        self.windows: Dict[str, MinuteWindow] = {}
        self.current_minute: Optional[str] = None
        self.lock = threading.RLock()  # 线程安全
        self._cleared_minute: Optional[str] = None  # 已清理到的分钟（只前进）
        self._last_gc: float = 0.0
        
    def update(self, tick: QuoteTick):
        """更新 tick（自动清理旧分钟）"""
        if tick.price <= 0:  # 过滤无效 tick
            return
        
        minute = tick.time[:5] + ":00"  # "HH:MM:00"
        
        with self.lock:
            # 检测分钟切换，清理旧窗口。
            # 回放的 tick 可能乱序（同一分钟内多条流交错），分钟**只允许前进**：
            # 若按“最后一条 tick 的分钟”回退，会反复触发全表清理（曾占总 CPU 8%）。
            if self.current_minute is None or minute > self.current_minute:
                self.current_minute = minute
                if self._cleared_minute is None or minute > self._cleared_minute:
                    self._cleared_minute = minute
                    self._clear_old_windows(minute)
            
            # 获取或创建窗口
            key = f"{tick.code}_{minute}"
            if key not in self.windows:
                self.windows[key] = MinuteWindow(tick.code, minute)
            
            self.windows[key].add_tick(tick)
    
    def _clear_old_windows(self, current_minute: str):
        """清理已完成的分钟窗口（释放内存）"""
        if not self.windows:
            return
        to_remove = [
            k for k, w in self.windows.items()
            if w.minute < current_minute
        ]
        
        for k in to_remove:
            del self.windows[k]
        
        # 清理后强制垃圾回收（可选）：窗口对象无环引用、删字典即释放，
        # gc 只做兜底，故按时间节流（全量 gc 会暂停所有线程）。
        if to_remove and len(to_remove) > 100:
            now = time.monotonic()
            if now - self._last_gc >= GC_MIN_INTERVAL_S:
                self._last_gc = now
                gc.collect()
    
    def get_current_bar(self, code: str) -> Optional[dict]:
        """获取指定股票的当前未完成 bar"""
        if not self.current_minute:
            return None
        
        key = f"{code}_{self.current_minute}"
        
        with self.lock:
            window = self.windows.get(key)
            return window.to_bar() if window else None
    
    def get_all_current_bars(self) -> list[dict]:
        """获取所有股票的当前未完成 bar（调试用）"""
        with self.lock:
            bars = []
            for window in self.windows.values():
                bar = window.to_bar()
                if bar:
                    bars.append(bar)
            return bars
    
    def get_stats(self) -> dict:
        """获取缓存统计信息（监控内存）"""
        with self.lock:
            total_ticks = sum(len(w.ticks) for w in self.windows.values())
            estimated_memory = sum(w.memory_size() for w in self.windows.values())
            
            return {
                "window_count": len(self.windows),
                "total_ticks": total_ticks,
                "estimated_memory_mb": estimated_memory / 1024 / 1024,
                "current_minute": self.current_minute,
            }
    
    def clear(self):
        """清空缓存（调试用）"""
        with self.lock:
            self.windows.clear()
            self.current_minute = None


# 全局单例
realtime_bar_cache = RealtimeBarCache()
