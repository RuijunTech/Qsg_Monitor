"""进程内共享状态（M4 骨架用单例；M5+ 多进程部署时替换为 Redis/NATS）。"""

from .ingress.bus import RecordBus
from .subscriptions.store import InMemorySubscriptionStore

bus = RecordBus()
store = InMemorySubscriptionStore()
