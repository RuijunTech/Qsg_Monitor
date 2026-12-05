"""看板 SSE 广播：单生产者按拍构建全量看板，广播给所有订阅连接。

替代已删除的 ``GET /board/first-board-auction``（前端 2s AJAX 轮询）：
- 单一后台任务每拍（默认 0.5s，``BOARD_PUSH_INTERVAL`` 覆盖）构建一次
  （6 个 builder 读快照表 + merge），N 个连接共享同一帧，构建开销不随连接数增长；
- 无订阅者时跳过构建（省无人观看时的 CPU）；新订阅先拿最近一帧（latest 缓存），下一拍刷新；
- 帧去重：序列化后 hash 与上一帧相同则不推送（非交易时段不发冗余帧），
  SSE 连接由 sse-starlette 的 ping 帧保活；
- 单拍构建失败只记 WARNING 跳过该拍，不终止循环。

合并逻辑（原 ``router._merge_panels``）随迁至此：路由层只做 HTTP 适配。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time

from . import prev_pool, sources, value_cache
from . import state as board_state
from ._snapshot_common import metrics_from_tables, show_all_rows, showing_all_rows
from .capacity_mode import build_panels as build_capacity_mode_panels
from .consecutive_auction import build_panels as build_consecutive_auction_panels
from .consecutive_intraday import build_panels as build_consecutive_intraday_panels
from .first_board_auction import build_panels as build_auction_panels
from .first_board_intraday import build_panels as build_intraday_panels
from .tipping_mode import build_panels as build_tipping_mode_panels
from .user_strategy import build_panels as build_user_strategy_panels

logger = logging.getLogger(__name__)

# 推送间隔（秒）：与后端快照写入节奏（quote/signal_ingest.py::_poll_loop 0.5s）对齐
PUSH_INTERVAL = float(os.getenv("BOARD_PUSH_INTERVAL", "0.5"))
# 盘后终值变化探测节流（秒）：对齐 load_model_close_block 的 @_read_cached TTL，
# 避免「快照代次不变」的非交易时段每拍都查一次库。
CLOSE_PROBE_INTERVAL = float(os.getenv("BOARD_CLOSE_PROBE_INTERVAL", "30"))


def build_panels(trade_date: str | None = None, *, show_all: bool = False) -> dict:
    """全量看板：首板/连板竞价·盘中 + 翘板 + 容量 + 用户策略，只读各快照表。

    各表共用一次取数（名称/昨涨停/得分等，见 ``sources.read_scope``）。

    ``trade_date`` 为空 → 会话日（live 取今天 / replay 取回放日，SSE 用）；
    显式传入 → 按该交易日读库（``GET /board/panels?date=``）。
    ``show_all=True`` → 历史只读视图：跳过封板概率门槛 / latch / 竞价冻结，
    表里有多少行就展示多少行（口径 B，见 ``_snapshot_common.show_all_rows``）。

    每次调用先 ``value_cache.begin_frame()``：最新价/涨幅/成交额在一帧内只取一次
    tick（6 张表同值），下一帧必然重取 —— 展示值跟推帧节奏（0.5s）走，与 5s 的
    落库周期无关。
    """
    value_cache.begin_frame()
    date = trade_date or sources.panels_trade_date()
    if show_all:
        with show_all_rows():
            return _build_panels(date)
    return _build_panels(date)


def _build_panels(trade_date: str) -> dict:
    """按指定交易日组装一帧（不做门槛/冻结的策略选择，由调用方的上下文决定）。"""
    with sources.read_scope():
        payloads = [
            build_auction_panels(trade_date),
            build_intraday_panels(trade_date),
            build_consecutive_auction_panels(trade_date),
            build_consecutive_intraday_panels(trade_date),
            build_tipping_mode_panels(trade_date),
            build_capacity_mode_panels(trade_date),
            build_user_strategy_panels(trade_date),
        ]
        merged = _merge_panels(trade_date, payloads)
        # 日终终值表（issue #58）：有行才附带；无行时帧与之前完全一致。
        # 前端据此显示入口按钮 + 弹窗展示，不做打分/门槛二次计算。
        close_block = sources.load_model_close_block(trade_date)
        if close_block:
            merged["model_score_close"] = close_block
        # 全量列序（D18）：基础 11 列 + 模型列；帧 hash 去重天然覆盖列变化。
        # 历史视图封板概率若用了旧模型（当日无准入模型分），列名标实际模型。
        from .columns import panels_columns

        _, seal_label = sources.resolve_seal_prob_column(
            trade_date, any_model=showing_all_rows()
        )
        merged["columns"] = panels_columns(seal_prob_label=seal_label)
        return merged


def _merge_panels(trade_date: str, payloads: list[dict]) -> dict:
    """把多份同构 `{date, groups}` 合并成一份（各 builder 只填自己那张表）。

    以第一份 payload 的分组/表顺序为准，按 `table.id` 取"有 rows 的那份"。
    组级四价**必须在合并后重算**：各 builder 的信封里只带自己那张表的标的，
    直接沿用其中一份会把同组另一张表的标的漏掉（如首板组漏掉首板盘中03）。
    响应不含 `market_time/session`（新端点不返回这两个字段）。
    """
    chosen: dict[str, dict] = {}
    for payload in payloads:
        for group in payload["groups"]:
            for table in group["tables"]:
                current = chosen.get(table["id"])
                if current is None or (table["rows"] and not current.get("rows")):
                    chosen[table["id"]] = table
    base = payloads[0]
    day_prices = sources.load_day_prices(trade_date)
    groups = []
    for group in base["groups"]:
        tables = [chosen.get(table["id"], table) for table in group["tables"]]
        for table in tables:
            if table["id"] in prev_pool.TABLES and "prev_pool" not in table:
                try:
                    table["prev_pool"] = prev_pool.metrics(trade_date, table["id"])
                except Exception:  # noqa: BLE001 - 指标失败不能拖垮整帧
                    logger.warning("board: 计算 %s 的 prev_pool 失败", table["id"], exc_info=True)
                    table["prev_pool"] = None
        groups.append(
            {**group, "tables": tables, "metrics": metrics_from_tables(tables, day_prices)}
        )
    return {"date": trade_date, "groups": groups}


class BoardBroadcaster:
    """单生产者多订阅者：每拍构建一帧，内容变化才向所有订阅队列广播。"""

    def __init__(self, interval: float = PUSH_INTERVAL) -> None:
        self._interval = interval
        self._subscribers: set[asyncio.Queue[str]] = set()
        self._latest: str | None = None  # 最近一帧（序列化 JSON）
        self._latest_hash: str | None = None
        self._task: asyncio.Task | None = None
        self._last_gen = -1  # 上次构建时的看板代次（不变=数据未变，跳过构建）
        # 盘后终值表（model_score_close）变化探测状态
        self._last_close_sig: tuple[str, str] | None = None
        self._last_close_probe = 0.0

    def subscribe(self) -> asyncio.Queue[str]:
        """注册一个订阅队列；有最近帧时立即入队补发（新连接不用等下一拍）。"""
        queue: asyncio.Queue[str] = asyncio.Queue(maxsize=4)
        if self._latest is not None:
            queue.put_nowait(self._latest)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[str]) -> None:
        self._subscribers.discard(queue)

    async def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="board-broadcast")
            logger.info("board broadcast: 任务已启动 interval=%s", self._interval)

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None

    async def _run(self) -> None:
        tick = 0
        while True:
            await asyncio.sleep(self._interval)
            tick += 1
            if tick <= 3 or tick % 100 == 0:
                logger.debug("board broadcast: tick=%d 订阅者=%d", tick, len(self._subscribers))
            # 无订阅者且已有缓存帧时跳过构建（新订阅先拿 latest，下一拍刷新）；
            # latest 为空（刚启动）时无条件构建一次：预热 SQLite 冷缓存（首次构建可达数秒），
            # 避免首个用户连接后干等。
            if not self._subscribers and self._latest is not None:
                continue
            # 看板数据未变（写入侧无 bump）→ 跳过构建，省掉 6 张表的 SQLite 读。
            # latest is None（刚启动）时无条件构建一次，预热 SQLite 冷缓存。
            gen = board_state.generation()
            if gen == self._last_gen and self._latest is not None:
                # 快照代次没变（收盘后/非交易时段）。但盘后终值表由独立进程
                # close_main 直写库、不 bump 代次，这里节流探测一次，变了才重建。
                if not self._close_block_changed():
                    continue
            try:
                # 6 个 builder 是同步 SQLite 读，放线程池避免阻塞事件循环
                payload = await asyncio.to_thread(build_panels)
                self._last_gen = gen
                self._last_close_sig = self._sig_from_payload(payload)
            except Exception:  # noqa: BLE001
                logger.warning("board broadcast: 本拍构建失败，跳过", exc_info=True)
                continue
            # 与 Starlette JSONResponse 同样的紧凑序列化
            frame = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            digest = hashlib.md5(frame.encode()).hexdigest()
            if digest == self._latest_hash:
                continue  # 内容未变：不推冗余帧
            self._latest, self._latest_hash = frame, digest
            logger.info("board broadcast: 推送帧 tick=%d 字节=%d 订阅者=%d", tick, len(frame), len(self._subscribers))
            for queue in list(self._subscribers):
                try:
                    queue.put_nowait(frame)
                except asyncio.QueueFull:
                    # 消费慢：清空积压只留最新帧（配合去重，避免慢消费者漏掉后续变化）
                    while not queue.empty():
                        queue.get_nowait()
                    queue.put_nowait(frame)

    @staticmethod
    def _sig_from_payload(payload: dict) -> tuple[str, str]:
        """从构建出的帧提取终值表签名，作为下次「是否变化」的比较基准。"""
        block = payload.get("model_score_close")
        if not block:
            return ("0", "")
        return (str(block.get("rows") or 0), str(block.get("updated_at") or ""))

    def _close_block_changed(self) -> bool:
        """节流探测盘后终值表是否变化（``CLOSE_PROBE_INTERVAL`` 一次）。

        盘后终值由独立进程 close_main 直写 immutable.db，不 bump 看板代次；
        广播在「快照代次不变」时靠这个探测知道终值表变了、需要重建一帧。
        """
        now = time.monotonic()
        if now - self._last_close_probe < CLOSE_PROBE_INTERVAL:
            return False
        self._last_close_probe = now
        try:
            sig = sources.close_block_signature(sources.panels_trade_date())
        except Exception:  # noqa: BLE001 - 探测失败不阻断，下个周期再试
            return False
        if sig == self._last_close_sig:
            return False
        # 终值表变了：清跨轮次缓存，确保下一帧立即读到新值（不等 30s TTL）。
        sources.invalidate_board_reads()
        return True


# 进程级单例：路由订阅它，lifespan 负责启停
broadcaster = BoardBroadcaster()
