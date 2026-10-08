"""看板数据版本号：写入侧 bump，广播侧据此决定是否重建。

快照表（``first_board_*_snapshot`` 等）由 ``signal_ingest._update_board_snapshots``
写入；广播（``broadcast``）只在版本变化时才重建看板，避免无行情时空读 6 张表。

进程内单例（每个进程一个模块实例；写入/读取都在同一 uvicorn app 进程内）。
"""

from __future__ import annotations

import threading

_lock = threading.Lock()
_generation = 0


def bump() -> None:
    """写入侧调用：看板数据已变，通知广播需要重建。"""
    global _generation
    with _lock:
        _generation += 1


def generation() -> int:
    """读取当前版本号。"""
    with _lock:
        return _generation
