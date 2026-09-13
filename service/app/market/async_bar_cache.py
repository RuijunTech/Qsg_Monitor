"""异步 Bar 聚合器（不阻塞主循环）

设计原则：
1. 主循环不阻塞：tick 提交到队列立即返回
2. 后台处理：独立线程消费队列
3. 降级策略：队列满时丢弃 tick，不影响主流程
4. 可监控：统计队列大小和丢弃数量
"""

import logging
import threading
from queue import Empty, Full, Queue

from ..quote.models import QuoteTick
from .realtime_bar import realtime_bar_cache

logger = logging.getLogger(__name__)


class AsyncBarAggregator:
    """异步 Bar 聚合器（不阻塞主循环）
    
    使用场景：
    - 实时行情: 5,000 tick/s
    - 加速回放: 50,000 tick/s
    - 极速回放: 100,000-200,000 tick/s (可能丢tick)
    
    工作原理：
    1. 主线程调用 update(tick) 立即返回（无阻塞）
    2. tick 放入内存队列
    3. 后台线程从队列取出并聚合
    4. 队列满时丢弃 tick（降级策略）
    """
    
    def __init__(self, max_queue_size: int = 10000):
        """初始化异步聚合器
        
        Args:
            max_queue_size: 队列最大容量
                - 10,000: 实时行情（约 2 秒缓冲）
                - 50,000: 加速回放（约 1 秒缓冲）
        """
        self.queue = Queue(maxsize=max_queue_size)
        self.dropped_count = 0
        self.processed_count = 0
        self._running = True
        
        # 启动后台工作线程
        self.worker = threading.Thread(
            target=self._process_loop,
            name="BarAggregatorWorker",
            daemon=True
        )
        self.worker.start()
        logger.info(f"AsyncBarAggregator started, queue_size={max_queue_size}")
    
    def update(self, tick: QuoteTick):
        """非阻塞提交 tick（主线程调用）
        
        Args:
            tick: QuoteTick 对象
        
        Note:
            - 队列未满: 立即放入队列，返回
            - 队列满: 丢弃 tick，计数器+1，返回
            - 不会阻塞主循环
        """
        try:
            self.queue.put_nowait(tick)
        except Full:
            # 队列满时丢弃（降级策略）
            self.dropped_count += 1
            
            # 定期警告
            if self.dropped_count % 1000 == 0:
                logger.warning(
                    f"Bar aggregator queue full, dropped {self.dropped_count} ticks total, "
                    f"queue_size={self.queue.qsize()}"
                )
    
    def _process_loop(self):
        """后台聚合循环（工作线程）
        
        持续从队列取 tick 并聚合：
        1. 阻塞等待队列非空
        2. 取出 tick
        3. 调用 realtime_bar_cache.update(tick)
        4. 捕获异常，不中断循环
        """
        logger.info("Bar aggregator worker started")
        
        while self._running:
            try:
                # 阻塞等待，超时 1 秒（支持优雅退出）
                tick = self.queue.get(timeout=1.0)
                
                try:
                    realtime_bar_cache.update(tick)
                    self.processed_count += 1
                    
                    # 定期日志
                    if self.processed_count % 10000 == 0:
                        stats = self.get_stats()
                        logger.debug(
                            f"Bar aggregator processed {self.processed_count} ticks, "
                            f"queue={stats['queue_size']}, dropped={stats['dropped_count']}"
                        )
                
                except Exception:  # noqa: BLE001
                    logger.exception("Bar aggregation failed")
            
            except Empty:
                # 超时，继续循环
                continue
            
            except Exception:  # noqa: BLE001
                logger.exception("Bar aggregator loop error")
        
        logger.info("Bar aggregator worker stopped")
    
    def stop(self):
        """停止后台线程（优雅退出）"""
        logger.info("Stopping bar aggregator...")
        self._running = False
        
        if self.worker.is_alive():
            self.worker.join(timeout=5.0)
            
            if self.worker.is_alive():
                logger.warning("Bar aggregator worker did not stop cleanly")
            else:
                logger.info("Bar aggregator stopped")
    
    def get_stats(self) -> dict:
        """获取统计信息（监控）
        
        Returns:
            {
                "queue_size": 当前队列大小,
                "dropped_count": 累计丢弃数量,
                "processed_count": 累计处理数量,
                "cache_stats": realtime_bar_cache 统计
            }
        """
        cache_stats = realtime_bar_cache.get_stats()
        
        return {
            "queue_size": self.queue.qsize(),
            "queue_capacity": self.queue.maxsize,
            "dropped_count": self.dropped_count,
            "processed_count": self.processed_count,
            "drop_rate": self.dropped_count / max(self.processed_count, 1),
            **cache_stats
        }
    
    def get_health(self) -> dict:
        """健康检查
        
        Returns:
            {
                "healthy": bool,
                "issues": list[str],
                "stats": dict
            }
        """
        stats = self.get_stats()
        issues = []
        
        # 检查队列堆积
        if stats["queue_size"] > stats["queue_capacity"] * 0.8:
            issues.append(f"Queue almost full: {stats['queue_size']}/{stats['queue_capacity']}")
        
        # 检查丢弃率
        if stats["drop_rate"] > 0.01:  # 1% 丢弃率
            issues.append(f"High drop rate: {stats['drop_rate']:.2%}")
        
        # 检查工作线程
        if not self.worker.is_alive():
            issues.append("Worker thread dead")
        
        return {
            "healthy": len(issues) == 0,
            "issues": issues,
            "stats": stats
        }


# 全局单例
async_bar_aggregator = AsyncBarAggregator()
