"""纯 Python 内存 Bar 存储 + Pub/Sub（零外部依赖）

设计：
- 内存存储已完成和当前 bar
- asyncio.Queue 实现 Pub/Sub
- 支持 SSE 推送
- 轻量级，< 50MB 内存
"""

import asyncio
import json
from typing import Dict, Set, Optional
from collections import defaultdict
from dataclasses import dataclass, field


@dataclass
class BarUpdate:
    """Bar 更新消息"""
    code: str
    trade_date: str
    bar: dict
    completed: bool


class MemoryBarStore:
    """纯 Python 内存 bar 存储 + Pub/Sub
    
    特性：
    - 一写多读（多个 SSE 客户端）
    - 自动清理断开的订阅者
    - 内存占用可控（< 50MB）
    """
    
    def __init__(self, max_bars_per_stock: int = 240):
        # 已完成的 bar：{code_date: [bars]}
        self.completed_bars: Dict[str, list[dict]] = defaultdict(list)
        
        # 当前未完成 bar：{code: bar}
        self.current_bars: Dict[str, dict] = {}
        
        # SSE 订阅者队列
        self.subscribers: Set[asyncio.Queue] = set()
        
        # 配置
        self.max_bars_per_stock = max_bars_per_stock
        
        # 统计
        self.total_updates = 0
    
    async def save_completed_bar(self, code: str, trade_date: str, bar: dict):
        """保存已完成的 bar"""
        key = f"{code}_{trade_date}"
        self.completed_bars[key].append(bar)
        
        # 限制数量（防止内存溢出）
        if len(self.completed_bars[key]) > self.max_bars_per_stock:
            self.completed_bars[key] = self.completed_bars[key][-self.max_bars_per_stock:]
        
        # 清理当前 bar
        self.current_bars.pop(code, None)
        
        # 通知订阅者
        await self._notify(code, trade_date, bar, completed=True)
    
    async def update_current_bar(self, code: str, trade_date: str, bar: dict):
        """更新当前未完成的 bar"""
        self.current_bars[code] = bar
        
        # 通知订阅者
        await self._notify(code, trade_date, bar, completed=False)
    
    async def _notify(self, code: str, trade_date: str, bar: dict, completed: bool):
        """通知所有 SSE 订阅者"""
        self.total_updates += 1
        
        update = BarUpdate(
            code=code,
            trade_date=trade_date,
            bar=bar,
            completed=completed
        )
        
        message = {
            'code': code,
            'trade_date': trade_date,
            'bar': bar,
            'completed': completed,
            'timestamp': bar.get('time', '')
        }
        
        # 发送给所有订阅者
        dead_queues = set()
        for queue in self.subscribers:
            try:
                queue.put_nowait(message)
            except asyncio.QueueFull:
                # 队列满了，说明客户端消费太慢，断开连接
                dead_queues.add(queue)
        
        # 清理断开的订阅者
        if dead_queues:
            self.subscribers -= dead_queues
    
    def get_completed_bars(self, code: str, trade_date: str) -> list[dict]:
        """获取已完成的 bar 列表"""
        key = f"{code}_{trade_date}"
        return self.completed_bars.get(key, []).copy()
    
    def get_current_bar(self, code: str) -> Optional[dict]:
        """获取当前未完成的 bar"""
        return self.current_bars.get(code)
    
    def get_realtime_bars(self, code: str, trade_date: str) -> list[dict]:
        """获取实时 bar 列表（已完成 + 当前未完成）"""
        bars = self.get_completed_bars(code, trade_date)
        
        # 添加当前未完成 bar
        current = self.get_current_bar(code)
        if current:
            bars.append(current)
        
        return bars
    
    def subscribe(self) -> asyncio.Queue:
        """创建新的 SSE 订阅（返回消息队列）"""
        queue = asyncio.Queue(maxsize=100)
        self.subscribers.add(queue)
        return queue
    
    def unsubscribe(self, queue: asyncio.Queue):
        """取消 SSE 订阅"""
        self.subscribers.discard(queue)
    
    def get_stats(self) -> dict:
        """获取存储统计信息"""
        total_bars = sum(len(bars) for bars in self.completed_bars.values())
        
        return {
            "completed_bars_count": total_bars,
            "current_bars_count": len(self.current_bars),
            "stock_count": len(self.completed_bars),
            "subscribers_count": len(self.subscribers),
            "total_updates": self.total_updates,
            "estimated_memory_mb": self._estimate_memory()
        }
    
    def _estimate_memory(self) -> float:
        """估算内存占用（MB）"""
        # 每个 bar 约 200 字节
        bars_size = sum(len(bars) for bars in self.completed_bars.values()) * 200
        current_size = len(self.current_bars) * 200
        overhead = len(self.subscribers) * 1024  # 每个订阅者约 1KB
        
        total_bytes = bars_size + current_size + overhead
        return total_bytes / 1024 / 1024
    
    def clear(self):
        """清空所有数据（调试用）"""
        self.completed_bars.clear()
        self.current_bars.clear()
        self.total_updates = 0


# 全局单例
memory_bar_store = MemoryBarStore()
