"""看板数据版本号：写入侧 bump，广播侧据此决定是否重建。

快照表（``first_board_*_snapshot`` 等）由 ``signal_ingest._update_board_snapshots``
按 ``BOARD_SNAPSHOT_WRITE_S``（默认 5s）写入；广播（``broadcast``）只在版本变化时才
重建看板，避免无行情时空读 6 张表。帧内实时值（最新价/涨幅/成交额）由
``board.value_cache`` 的**帧级快照**供给（每帧重取 tick），与落库周期解耦。

进程内单例（每个进程一个模块实例；写入/读取都在同一 uvicorn app 进程内）。
"""

from __future__ import annotations

import threading

_lock = threading.Lock()
_generation = 0
# tick 快照（``market.tick_cache``）最近一次推进到时的时间（HH:MM:SS）
_last_cache_time = ""


def bump() -> None:
    """写入侧调用：看板数据已变，通知广播需要重建。"""
    global _generation
    with _lock:
        _generation += 1


def bump_for_tick_cache(cache_time: str) -> bool:
    """``tick_cache`` 推进时推进代次（仅重建看板帧，不重写快照表）。

    Python 消费端（``tick_cache``）与 Rust 摄入端（shm 快照）是**两条独立管线**：
    live 时两者同步走，但回放时 Rust 会先把全天 tick 跑完（shm ``tick_count``
    冻结），Python 还在继续消费。此时快照表无需重写，但看板帧必须重建——否则
    ``prev_pool``（昨日池今日）、行内「最新价」等 tick 口径列会冻在最后一帧。

    返回是否真的推进（时间未变或为空 → 不动，避免 0.5s 空转推帧）。
    """
    global _last_cache_time
    if not cache_time or cache_time == _last_cache_time:
        return False
    with _lock:
        _last_cache_time = cache_time
    bump()
    return True


def generation() -> int:
    """读取当前版本号。"""
    with _lock:
        return _generation
