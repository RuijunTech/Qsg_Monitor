"""订阅存储（内存实现）。TODO(M5+)：替换为 Postgres 只换本实现，接口不变。"""

from collections import defaultdict
from typing import Dict, List
from uuid import UUID

from .models import Subscription


class InMemorySubscriptionStore:
    def __init__(self) -> None:
        self._subs: Dict[str, List[Subscription]] = defaultdict(list)

    def add(self, sub: Subscription) -> Subscription:
        self._subs[sub.user_id].append(sub)
        return sub

    def list(self, user_id: str) -> List[Subscription]:
        return list(self._subs[user_id])

    def remove(self, user_id: str, sub_id: UUID) -> bool:
        subs = self._subs[user_id]
        for i, s in enumerate(subs):
            if s.id == sub_id:
                subs.pop(i)
                return True
        return False
