"""首板快照类端点的共享脚手架。

只放各表共用的**基础件**（数值解析、时间、SQLite 连接、读表组行、响应信封骨架），
不放任何单表的池规则 / 写入窗口——那些留在 ``first_board_auction.py`` /
``first_board_intraday.py``，以保持各表逻辑独立。

响应信封 ``{date, groups}`` 复用 `BoardPanels` 的 6 表结构，**不含** `market_time/session`
（2026-09 决策：新端点不再返回这两个字段）。
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Mapping

from . import groups, prev_pool, sources, value_cache
from .exclusions import (  # noqa: F401 - re-export：保持 `_snapshot_common.is_excluded` 等旧导入路径可用
    classify_name,
    delisting_codes,
    derive_exclusions,
    exclusion_sets,
    is_bj,
    is_excluded,
    set_exclusions,
    set_st_codes,
    st_codes,
    version as exclusion_version,
)
from ..persistence import snapshot_reader
from ..persistence.snapshot_reader import MarketSnapshotReader

logger = logging.getLogger(__name__)

SNAPSHOT_SEGMENT = os.getenv("MARKET_SNAPSHOT_SEGMENT", "/dev/shm/qsg_aggregation_snapshot")
# 09:30:00 的当日纳秒值：tick_time >= 该值即连续竞价（竞价表冻结、实时列刷新用）
AUCTION_END_NS = (9 * 3600 + 30 * 60) * 1_000_000_000
# 盘中表（首板盘中03 / 连板盘中06）入池窗口起点：09:31:00。
# 09:30:00 那一拍仍是开盘竞价撮合价的尾巴（09:25 撮合、09:30 首笔前常有竞价残留），
# 若把它当盘中 tick 会让「开盘即涨停」的票从触板通道漏进盘中池；
# 因此盘中表比竞价表晚 1 分钟起步（2026-12-10 由 09:30 调整为 09:31）。
INTRADAY_START_NS = (9 * 3600 + 31 * 60) * 1_000_000_000
# 09:25:00 集合竞价撮合时点：此后以撮合价（`price`）作为入池竞价价
AUCTION_MATCH_NS = (9 * 3600 + 25 * 60) * 1_000_000_000


# 竞价入池计算起点：09:20:00。09:15–09:20 只观察不判定（旧规则从 09:15 起判）。
AUCTION_POOL_START_NS = (9 * 3600 + 20 * 60) * 1_000_000_000
# 相对涨幅门槛 = 涨停幅度 × 该比例（0.7：10% 板要求 7%，20% 板要求 14%）。
AUCTION_POOL_LIMIT_RATIO = float(
    os.getenv("BOARD_AUCTION_POOL_LIMIT_RATIO", "0.7")
)
# 竞价窗口（与 `/market` 的 is_auction 口径一致）：09:15–09:30 开盘竞价、14:57–15:00 收盘竞价
AUCTION_RANGES_SEC = (
    (9 * 3600 + 15 * 60, 9 * 3600 + 30 * 60),
    (14 * 3600 + 57 * 60, 15 * 3600),
)

# 快照表的列（各表一致）
READ_COLUMNS = "ts_code, time, pct_chg, amount, price, auction_pct, auction_amount"

# 展示门槛：只有封板概率（seal_prob，[0,1]）>= 该值的行才进看板。
# 翘板模式除外——其池规则是「触板未封」，与封板概率门槛天然冲突（见 SEAL_PROB_EXEMPT_TABLES）。
MIN_SEAL_PROB = float(os.getenv("BOARD_MIN_SEAL_PROB", "0.75"))

# 竞价表（首板竞价01 / 连板竞价05）按“首次入池时间”分档设置封板概率门槛：
#   09:15–09:20 属早盘虚拟撮合，噪音大 → 更高门槛；
#   >=09:20 后撮合更接近真实 → 放宽。
# 阈值可用环境变量调整，不重启代码即可改配置（重启进程生效）。
# 新变量名：BOARD_AUCTION_*；旧的 BOARD_FIRST_AUCTION_* 仍兼容。
AUCTION_TABLES: frozenset[str] = frozenset(
    {"first_board_auction_snapshot", "consecutive_auction_snapshot"}
)
AUCTION_EARLY_CUTOFF = "09:20:00"
AUCTION_EARLY_MIN_SEAL_PROB = float(
    os.getenv("BOARD_AUCTION_EARLY_MIN_SEAL_PROB")
    or os.getenv("BOARD_FIRST_AUCTION_EARLY_MIN_SEAL_PROB", "0.82")
)
AUCTION_LATE_MIN_SEAL_PROB = float(
    os.getenv("BOARD_AUCTION_LATE_MIN_SEAL_PROB")
    or os.getenv("BOARD_FIRST_AUCTION_LATE_MIN_SEAL_PROB", "0.70")
)

# 盘中表（首板盘中03 / 连板盘中06）：新进看板要求更高封板概率。
INTRADAY_TABLES: frozenset[str] = frozenset(
    {"first_board_intraday_snapshot", "consecutive_intraday_snapshot"}
)
INTRADAY_MIN_SEAL_PROB = float(os.getenv("BOARD_INTRADAY_MIN_SEAL_PROB", "0.8"))

# 盘中表「分数驱动」入池（与触板通道并存，只增不删）：
#   距涨停价 <= ADMIT_LIMIT_DISTANCE（默认 3%，以涨停价为基准：price >= 涨停价 × 0.97）
#   且 seal_prob >= ADMIT_SEAL_PROB（默认 0.8，来自准入主模型）
ADMIT_LIMIT_DISTANCE = float(os.getenv("BOARD_INTRADAY_ADMIT_LIMIT_DISTANCE", "0.03"))
ADMIT_SEAL_PROB = float(os.getenv("BOARD_INTRADAY_ADMIT_SEAL_PROB", "0.8"))

# 盘中表排除「竞价涨停 + 开盘即涨停」（一字板 / 开盘封板）：
# 它的涨停在集合竞价就形成了，不是盘中形成的板，打板本就没有介入机会，不入盘中池。
# 判据见 ``sources.load_auction_open_limit``（严格版：09:25 竞价封住 ∧ 开盘撮合价在涨停，
# 两条都成立；竞价封住但开盘低于涨停、盘中再涨停的票**照常入池**）。
# 置 0 关闭（逃生阀：回滚不用改代码，但当天已写入的行不会自动删除）。
EXCLUDE_AUCTION_OPEN_LIMIT = os.getenv(
    "BOARD_INTRADAY_EXCLUDE_AUCTION_OPEN_LIMIT", "1"
).strip().lower() in ("1", "true", "yes", "on")


# 固定来源表（用户策略）不走口径：表里有什么就展示什么（写入链路待接口），无封板概率门槛。
SEAL_PROB_EXEMPT_TABLES: frozenset[str] = frozenset({"tipping_mode_snapshot", "user_strategy_snapshot"})
# 已入板记档（latch，2026-10-19）：门槛只决定「能不能**新进**看板」，
# 一旦某 (表, ts_code) 上过看板，**不再因概率跌破门槛/缺失而从看板消失**
# （已展示的数据不能删）。按交易日隔离，默认落盘到 immutable 库同目录。
ADMITTED_LATCH_ENABLED = os.getenv("BOARD_SEAL_PROB_LATCH", "1").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)
# 覆盖记档文件路径（可用 {date} 占位）；空 = `<immutable_db 目录>/board_admitted_<date>.json`
ADMITTED_PATH = os.getenv("BOARD_ADMITTED_PATH", "").strip()

_admitted_lock = threading.RLock()
# date -> {table -> {ts_code, ...}}
_admitted: dict[str, dict[str, set[str]]] = {}
_ADMITTED_MAX_DATES = 3


# 历史只读视图（2026-12-02）：按交易日读库展示时，**跳过封板概率门槛、已入板 latch
# 与竞价表冻结成员**——表里有多少行就展示多少行（口径 B）。只影响本线程的
# ``build_rows``，且不写任何东西（latch 关闭后 ``admit()`` 不会被调用）。
_SHOW_ALL = threading.local()


@contextmanager
def show_all_rows():
    """历史视图上下文：不过门槛、不 latch、不按冻结成员过滤（见上方说明）。"""
    stack = getattr(_SHOW_ALL, "stack", None)
    if stack is None:
        stack = _SHOW_ALL.stack = []
    stack.append(True)
    try:
        yield
    finally:
        stack.pop()


def showing_all_rows() -> bool:
    """当前是否处于历史只读视图（``show_all_rows`` 作用域内）。"""
    return bool(getattr(_SHOW_ALL, "stack", None))


def read_snapshots() -> dict[str, dict[str, Any]]:
    """读一次 shm 全市场快照（多张首板/连板表共用同一份，避免重复读）。

    **剔除北交所（`.BJ`）**：board 页不展示 BJ 股票，统一在此判据过滤（不影响
    `/market/*` 等其它页——它们直读 ``MarketSnapshotReader``，不走此包装）。
    """
    reader = MarketSnapshotReader(SNAPSHOT_SEGMENT)
    if not reader.open():
        return {}
    try:
        snaps = reader.read_snapshots()
    except Exception as exc:  # noqa: BLE001
        logger.warning("快照读取: 读共享内存快照失败: %s", exc)
        return {}
    finally:
        reader.close()
    return {k: v for k, v in snaps.items() if not is_bj(k)}


def market_tick_count() -> int:
    """行情快照累计 tick 数（“有没有新行情推送”的廉价信号）。

    只读 shm Meta（单次 struct.unpack），随每条 tick 单调 +1；没有新行情时不变。
    段不可用返回 -1（调用方应据此**不跳过**）。每次 open/close，规避段重建后 mmap 失效。
    """
    reader = MarketSnapshotReader(SNAPSHOT_SEGMENT)
    if not reader.open():
        return -1
    try:
        return reader.tick_count()
    finally:
        reader.close()


# 一轮更新的「共享列」= 定长 tuple，字段顺序见 ROW_FIELDS。
# 用普通 tuple 而非 NamedTuple/dataclass：5000+ 行 × 每轮构造一次，构造开销差 3~4 倍。
ROW_FIELDS = (
    "ts_code",      # 0
    "tick_ns",      # 1  tick 时间戳（ns）
    "price",        # 2  shm last_price（原始）
    "pre_close",    # 3
    "amount",       # 4  shm 累计成交额
    "bid_p1",       # 5  买一价
    "bid_v1",       # 6  买一量（竞价虚拟撮合金额用）
    "upper_limit",  # 7  涨停价
    "pct",          # 8  #6 涨幅（用原始 price）
)
Row = tuple[Any, ...]


def _make_row(ts_code: str, snap: dict[str, Any]) -> Row:
    price = number(snap.get("price"))
    pre_close = number(snap.get("pre_close"))
    return (
        ts_code,
        int(number(snap.get("tick_time_ns")) or 0),
        price,
        pre_close,
        number(snap.get("amount")),
        number(snap.get("bid_p1")),
        number(snap.get("bid_v1")),
        number(snap.get("upper_limit")),
        pct_chg(price, pre_close),
    )


def auction_fields(
    tick_ns: int,
    price: float | None,
    pre_close: float | None,
    bid_p1: float | None,
    bid_v1: float | None,
    amount: float | None,
) -> tuple[float | None, float | None, float | None]:
    """竞价口径三件套：`(有效价, 竞价涨幅, 金额)`。

    有效价：`<09:25` 无撮合价 → 虚拟撮合价 `bid_p1`；`[09:25, ...)` 用撮合价 `price`
    （缺失回落 `bid_p1`）。竞价涨幅用有效价算（竞价窗口内 shm `last_price` 恒 0）。
    金额：`<09:25` 尚未撮合、累计成交额恒 0 → 取虚拟撮合金额 `bid_p1 × bid_v1`
    （`bid_v1` 缺失 → NULL，契约 §2.1 不得 0.0 兜底；0 为合法值）；`>=09:25` 用真实累计成交额。
    """
    if tick_ns < AUCTION_MATCH_NS:
        return (
            bid_p1,
            pct_chg(bid_p1, pre_close),
            bid_p1 * bid_v1 if (bid_p1 is not None and bid_v1 is not None) else None,
        )
    eff_price = price if (price or 0) > 0 else bid_p1
    return eff_price, pct_chg(eff_price, pre_close), amount


def aligned_price_of(tick_ns: int, price: float | None, bid_p1: float | None) -> float | None:
    """竞价窗口内取 `bid_p1`（没有连续成交），其余取 `last_price`；`<=0` → None。"""
    if is_auction_ns(tick_ns):
        value = bid_p1 if (bid_p1 or 0) > 0 else price
    else:
        value = price if (price or 0) > 0 else bid_p1
    return value if (value or 0) > 0 else None


class SnapshotBatch:
    """一轮快照更新的共享上下文：共享列 + 单连接 + 各表已入表代码集。

    5 张表在同一轮里**共用一次取数与 ST 过滤、一个 SQLite 连接、一次 commit**（原先
    每张表各开一个连接、各 commit 一次 → WAL 下多次 fsync）。
    """

    __slots__ = (
        "trade_date",
        "rows",
        "_conn",
        "_limit_state",
        "_existing",
        "_float_mv",
        "_prev_amount",
        "_auction_open_limit",
        "_st_by_name",
    )

    def __init__(self, trade_date: str, rows: list[Row]) -> None:
        self.trade_date = trade_date
        self.rows = rows
        self._conn: sqlite3.Connection | None = None
        self._limit_state: dict[str, int | None] | None = None
        self._existing: dict[str, set[str]] = {}
        self._float_mv: dict[str, float] | None = None
        self._prev_amount: dict[str, float] | None = None
        self._auction_open_limit: frozenset[str] | None = None
        self._st_by_name: frozenset[str] | None = None

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = connect()
        return self._conn

    @property
    def limit_state(self) -> dict[str, int | None]:
        """首板/连板二值状态（最近实际交易日是否涨停）—— 5 张表共用，只查一次。"""
        if self._limit_state is None:
            self._limit_state = sources.load_limit_state(self.trade_date)
        return self._limit_state

    @property
    def float_mv(self) -> dict[str, float]:
        if self._float_mv is None:
            self._float_mv = sources.load_float_mv()
        return self._float_mv

    @property
    def prev_amount(self) -> dict[str, float]:
        if self._prev_amount is None:
            self._prev_amount = sources.load_prev_amount()
        return self._prev_amount

    @property
    def auction_open_limit(self) -> frozenset[str]:
        """竞价涨停 ∧ 开盘即涨停的标的（本轮盘中表排除集）。

        2 张盘中表共用，一轮只算一次（读 09:25 定稿快照，不读盘中行情）。
        开关关闭时返回空集（不排除任何标的）。
        """
        if self._auction_open_limit is None:
            self._auction_open_limit = (
                sources.load_auction_open_limit(self.trade_date)
                if EXCLUDE_AUCTION_OPEN_LIMIT
                else frozenset()
            )
        return self._auction_open_limit

    @property
    def st_by_name(self) -> frozenset[str]:
        """名称中带 ST 的标的（盘中表写侧兜底排除集，一轮只算一次）。

        ``begin_batch`` 已经按**已注入**的 ST 名单过滤，但回放/重建与名单未就绪时
        该名单为空；这里再按 ``stock_basic.name`` 判一次，保证「名称带 ST」的票
        不会因为名单不在而进入盘中池。只拦**新进**，已入表行仍只增不删。
        """
        if self._st_by_name is None:
            self._st_by_name = frozenset(
                str(code)
                for code, name in sources.load_names(self.trade_date).items()
                if classify_name(name) == "st"
            )
        return self._st_by_name

    def existing(self, table: str) -> set[str]:
        codes = self._existing.get(table)
        if codes is None:
            codes = self._existing[table] = existing_codes(self.conn, table, self.trade_date)
        return codes

    def commit(self) -> None:
        if self._conn is not None:
            self._conn.commit()

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None


def begin_batch(
    trade_date: str, snapshots: dict[str, dict[str, Any]] | None = None
) -> SnapshotBatch:
    """读一次 shm 快照并算好共享列（剔除北交所/ST 与无 tick 的空槽）。

    ``snapshots=None`` → 自己**列式**读共享内存（numpy 掩码 + 列切片，不组装 5226 个
    dict）；显式传快照字典 → 走字典路径（测试 / 单表直调 / 无 numpy 时）。两条路径
    产出的共享列逐字段一致（见 ``tests/test_snapshot_batch.py``）。
    """
    if snapshots is None:
        rows = _rows_from_shm(trade_date)
        if rows is not None:
            return SnapshotBatch(trade_date, rows)
        snapshots = read_snapshots()  # 列读不可用（无 numpy / 段打不开）→ 退回字典路径
    st, delisting = exclusion_sets(trade_date)
    rows = []
    append = rows.append
    for ts_code, snap in snapshots.items():
        if not ts_code or is_excluded(ts_code, trade_date, st, delisting):
            continue
        row = _make_row(ts_code, snap)
        if row[1] <= 0:
            continue  # 槽已登记 symbol 但本 tick 未写入，5 张表都会跳过
        append(row)
    return SnapshotBatch(trade_date, rows)


def begin_batch_from_tick_cache(trade_date: str) -> SnapshotBatch:
    """从 factor 链 stdout 维护的 ``tick_cache`` 构造 board 落库快照（不读 shm 快照段）。

    字段口径与 ``MarketSnapshotReader.read_snapshots()`` 对齐：
    - ``price`` = **原始** ``tick.price``（不是竞价对齐后的 ``StockSnapshot.price``）；
    - ``bid_p1/bid_v1`` 保留竞价虚拟撮合金额口径；
    - ``tick_time_ns`` 用 ``StockSnapshot.tick_ns``（当日纳秒）。

    读走 ``board_snapshots()``（锁内拷贝），避免 ``asyncio.to_thread`` 与行情消费任务并发
    读写同一个 ``StockSnapshot``。
    """
    from ..market import state as market_state

    snapshots = {
        ts_code: {
            "tick_time_ns": tick_ns,
            "price": raw_price,
            "pre_close": pre_close,
            "amount": amount,
            "bid_p1": bid_p1,
            "bid_v1": bid_v1,
            "upper_limit": upper_limit,
        }
        for (
            ts_code,
            tick_ns,
            raw_price,
            pre_close,
            amount,
            bid_p1,
            bid_v1,
            upper_limit,
        ) in market_state.tick_cache.board_snapshots()
    }
    return begin_batch(trade_date, snapshots)


# 保留槽掩码（北交所/ST/空槽）按「段 + 交易日 + ST 名单」缓存：symbols 在段生命周期内不变，
# 每轮重算这 5000+ 次字符串判断是纯浪费。
_KEEP_MASK_CACHE: dict[tuple[Any, ...], Any] = {}
_KEEP_MASK_CACHE_MAX = 8


def _rows_from_shm(trade_date: str) -> list[Row] | None:
    """列式读 shm → 共享列行；不可用（无 numpy / 段打不开 / 尺寸异常）返回 None 让调用方回退。"""
    if not snapshot_reader.numpy_available():
        return None
    reader = MarketSnapshotReader(SNAPSHOT_SEGMENT)
    if not reader.open():
        return None
    try:
        codes, cols = reader.read_columns()
        if not codes:
            return []
        return _rows_from_columns(trade_date, reader.unique_id, codes, cols)
    except Exception as exc:  # noqa: BLE001 - 段尺寸/映射异常 → 回退字典路径
        logger.warning("快照列读失败，回退逐槽 dict 路径: %s", exc)
        return None
    finally:
        reader.close()


def _rows_from_columns(trade_date: str, segment_id: str, codes: list[str], cols: dict) -> list[Row]:
    """ndarray 列 → 共享列行元组列表（掩码 + 列切片 + 一次 zip，全程 C 循环）。"""
    np = snapshot_reader._np  # noqa: SLF001 - 同一加速路径内部使用
    keep = cols["tick_time_ns"] > 0
    keep &= _keep_mask(trade_date, segment_id, codes)

    price = cols["price"][keep]
    pre_close = cols["pre_close"][keep]
    # #9 涨幅：与 pct_chg() 同口径（非正价格 → None）。除法交给 numpy（同一 IEEE754
    # 双精度运算，与 Python 逐元素结果逐位相同），**取整留给 Python round()**——避免
    # np.round 的 ×100→rint→÷100 二次取整与 CPython 正确舍入在边界值上分叉。
    with np.errstate(divide="ignore", invalid="ignore"):
        ratios = (price - pre_close) / pre_close * 100.0
    ratios = np.where((price > 0) & (pre_close > 0), ratios, np.nan).tolist()
    return list(
        zip(
            [code for code, ok in zip(codes, keep.tolist()) if ok],
            cols["tick_time_ns"][keep].tolist(),
            price.tolist(),
            pre_close.tolist(),
            cols["amount"][keep].tolist(),
            cols["bid_p1"][keep].tolist(),
            cols["bid_v1"][keep].tolist(),
            cols["upper_limit"][keep].tolist(),
            [round(r, 2) if r == r else None for r in ratios],
        )
    )


def _keep_mask(trade_date: str, segment_id: str, codes: list[str]) -> Any:
    """非空且非北交所、非 ST 的槽掩码（按段/交易日/ST 名单缓存，段重建即换键）。"""
    st, delisting = exclusion_sets(trade_date)
    # key 用名单版本号而不是集合本身：每次刷新都会 +1，避免对大 frozenset 反复哈希。
    key = (segment_id, len(codes), trade_date, exclusion_version())
    mask = _KEEP_MASK_CACHE.get(key)
    if mask is None:
        np = snapshot_reader._np  # noqa: SLF001
        mask = np.array(
            [
                bool(code) and not is_bj(code) and code not in st and code not in delisting
                for code in codes
            ],
            dtype=bool,
        )
        if len(_KEEP_MASK_CACHE) >= _KEEP_MASK_CACHE_MAX:
            _KEEP_MASK_CACHE.clear()
        _KEEP_MASK_CACHE[key] = mask
    return mask


def coerce_batch(trade_date: str, src: Any) -> tuple[SnapshotBatch, bool]:
    """统一成 Batch：返回 (batch, 是否本轮新建)。

    ``src`` 可以是快照字典（测试 / 单表直接调用，写完自行 commit+close），
    也可以是调用方建好的 ``SnapshotBatch``（一轮 5 表共用）。
    """
    if isinstance(src, SnapshotBatch):
        return src, False
    return begin_batch(trade_date, src), True


def relative_gain_ok(
    eff_price: float | None,
    pre_close: float | None,
    upper_limit: float | None,
    ratio_threshold: float,
) -> bool:
    """相对涨幅是否达到涨停幅度的 ``ratio_threshold``（见 ``auction_pool_relative_gain_ok``）。"""
    if eff_price is None or pre_close is None or upper_limit is None:
        return False
    if eff_price <= 0 or pre_close <= 0 or upper_limit <= pre_close:
        return False
    ratio = (eff_price - pre_close) / (upper_limit - pre_close)
    return ratio >= ratio_threshold - 1e-9


def within_limit_distance(
    price: float | None,
    upper_limit: float | None,
    distance: float,
) -> bool:
    """最新价距涨停价是否在 ``distance`` 以内（以涨停价为基准，含等号）。

    ``price >= upper_limit × (1 - distance)``，如 3% → ``price >= 涨停价 × 0.97``。
    用于盘中表「分数驱动」入池与 Runner 池外候选集（两处必须同口径）。
    """
    if price is None or upper_limit is None:
        return False
    if price <= 0 or upper_limit <= 0:
        return False
    return price >= upper_limit * (1.0 - distance) - 1e-9


def auction_pool_relative_gain_ok(
    eff_price: float | None,
    pre_close: float | None,
    upper_limit: float | None,
) -> bool:
    """相对涨幅是否达到涨停幅度的 `AUCTION_POOL_LIMIT_RATIO`（默认 0.7）。

    以涨停幅度为基准而不是固定 7%：10% 板要求 7%，20% 板要求 14%，
    ST 5% 板要求 3.5%。等价于：
    ``(eff_price - pre_close) / (upper_limit - pre_close) >= ratio``。
    """
    return relative_gain_ok(eff_price, pre_close, upper_limit, AUCTION_POOL_LIMIT_RATIO)


def _audit_admit(
    table: str,
    trade_date: str,
    ts_code: str,
    tick_ns: int,
    price: Any,
    pre_close: Any,
    upper_limit: Any,
    pct: Any,
    channel: str,
    score_used: Any = None,
) -> None:
    """首次 INSERT 时通知审计 worker（默认 no-op）。"""
    try:
        from ..audit.live_audit import emit_admit

        emit_admit(
            {
                "table": table,
                "trade_date": trade_date,
                "ts_code": ts_code,
                "tick_ns": int(tick_ns),
                "tick_time": ns_to_hms(int(tick_ns)),
                "price": number(price),
                "pre_close": number(pre_close),
                "upper_limit": number(upper_limit),
                "pct_chg": number(pct),
                "channel": channel,
                "score_used": number(score_used),
            }
        )
    except Exception:  # noqa: BLE001 - 审计失败不阻断看板写入
        pass


def write_auction_snapshot(
    table: str,
    trade_date: str,
    snapshots: dict[str, dict[str, Any]] | SnapshotBatch,
    eligible: Any,
    align_price: bool = False,
) -> int:
    """竞价类快照表写入：**只增不删**，09:20 起按「相对涨幅」入池。

    ``eligible(is_limit_up) -> bool`` 是各表自己的"昨日"池判据（首板 `== 0` / 连板 `== 1`；
    ``None``=未知，两边都不进）。

    入池窗口 ``[09:20, 09:30)``（09:15–09:20 只观察不判定）；新票须同时满足：

    1. 相对涨幅 ≥ 涨停幅度 × ``AUCTION_POOL_LIMIT_RATIO``（默认 0.7：10% 板→7%）；
    2. ``eligible(...)`` 池判据（昨日是否涨停）。

    封板概率不参与入池（展示层仍可按分数门槛过滤）；分数产出与入池解耦，
    避免「没分数→不入池→没池→Runner 不出分」的死循环。

    有效价：`<09:25` 用虚拟撮合价 `bid_p1`（无撮合价），
    `[09:25, 09:30)` 用撮合价 `price`（缺失回落 `bid_p1`）。

    - `09:20–09:25`：金额/竞价金额取**虚拟撮合金额** `bid_p1 × bid_v1`（尚未撮合，
      累计成交额恒 0）；
    - `09:25–09:30`：仍可新增（用撮合价判定）；对**所有已入表行**把冻结列
      `auction_pct/auction_amount` 更新为**09:25 撮合价 / 真实累计成交额**；
    - `>=09:30`：名单冻结——不再新增行，只更新已入表行的实时列，冻结列不动。

    ``align_price=True`` 时，``#11 最新价`` 按竞价价对齐（仅首板组两张表）；``#12 竞价涨幅``
    无论是否对齐都取竞价价：竞价窗口内 shm `last_price` 恒 0（没有连续成交），
    只有 `bid_p1`/撮合价有效，不能用原始 last_price 算（否则恒 null）。

    共享列由 ``begin_batch`` 一次算好；``snapshots`` 也可直接传快照字典（测试/单表调用）。
    """
    batch, owned = coerce_batch(trade_date, snapshots)
    written = 0
    try:
        limit_state = batch.limit_state
        conn = batch.conn
        existing = batch.existing(table)
        end_ns = AUCTION_END_NS
        for ts_code, tick_ns, price, pre_close, amount, bid_p1, bid_v1, upper_limit, pct in batch.rows:
            known = ts_code in existing
            if not known and tick_ns >= end_ns:
                continue  # >=09:30 名单冻结：名单外的票一律不新增
            if not known and tick_ns < AUCTION_POOL_START_NS:
                continue  # 09:20 前不计算入池
            if tick_ns < end_ns:
                eff_price, auction_pct, row_amount = auction_fields(
                    tick_ns, price, pre_close, bid_p1, bid_v1, amount
                )
            else:
                eff_price, auction_pct, row_amount = None, None, amount
            if not known:
                if not eligible(limit_state.get(ts_code)):
                    continue
                if not auction_pool_relative_gain_ok(eff_price, pre_close, upper_limit):
                    continue
            # 到这里的未知票已满足全部入池条件；已知票只做只增不删的实时更新。
            shown_price = (
                aligned_price_of(tick_ns, price, bid_p1) if align_price else price
            )  # #11 最新价
            if tick_ns < end_ns:
                # 09:15–09:30：写入/更新实时列 + 冻结列（冻结列 09:25 后定稿为撮合口径）
                if not known:
                    _audit_admit(
                        table, trade_date, ts_code, tick_ns, eff_price, pre_close,
                        upper_limit, auction_pct if auction_pct is not None else pct,
                        "auction_ratio",
                    )
                conn.execute(
                    f"INSERT INTO {table} "
                    "(trade_date, ts_code, time, pct_chg, amount, price, auction_pct, auction_amount) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(trade_date, ts_code) DO UPDATE SET "
                    "pct_chg=excluded.pct_chg, amount=excluded.amount, price=excluded.price, "
                    "auction_pct=excluded.auction_pct, auction_amount=excluded.auction_amount",
                    (
                        trade_date,
                        ts_code,
                        ns_to_hms(tick_ns),
                        pct,
                        row_amount,
                        shown_price,
                        auction_pct,
                        row_amount,
                    ),
                )
            else:
                # >=09:30 名单冻结——只更新已入表行的实时列，冻结列不动
                conn.execute(
                    f"UPDATE {table} SET pct_chg=?, amount=?, price=? "
                    "WHERE trade_date=? AND ts_code=?",
                    (pct, row_amount, shown_price, trade_date, ts_code),
                )
            existing.add(ts_code)
            written += 1
        return written
    finally:
        if owned:
            batch.commit()
            batch.close()


def write_intraday_snapshot(
    table: str,
    trade_date: str,
    snapshots: dict[str, dict[str, Any]] | SnapshotBatch,
    eligible: Any,
    align_price: bool = False,
    seal_probs: Mapping[str, float] | None = None,
    admit_distance: float | None = None,
    admit_seal_prob: float | None = None,
) -> int:
    """盘中类快照表写入（实时视图，**只增不删**）。

    入池有两条通道（取并集）：
    1. **触板**：`>=09:31`（``INTRADAY_START_NS``）且 `price >= 涨停价`；
    2. **分数驱动**：距涨停价 `<= admit_distance`（默认 3%，即 `price >= 涨停价×0.97`）**且**
       `seal_probs[ts_code] >= admit_seal_prob`（默认 0.8）—— 用于把「预测将封板」
       的票提前放进看板；`seal_probs` 为空时该通道不生效。
    入池后**只增不删**（分数/涨幅回落都不移出）。

    **排除**：竞价涨停∧开盘即涨停的标的（一字板 / 开盘封板）两条通道都不入池——
    它的涨停在集合竞价就形成了，不属于盘中形成的板（判据见
    ``sources.load_auction_open_limit``，开关 ``BOARD_INTRADAY_EXCLUDE_AUCTION_OPEN_LIMIT``）。
    **名称中带 ST** 的标的同样不入池（写侧兜底判据 ``SnapshotBatch.st_by_name``，
    读侧本就不展示；回放/重建未注入排除名单时也能拦住）。
    已入表的行不受影响（仍只增不删）；竞价数据缺失时不排除（fail-open）。

    入池判据仍用**原始** `price`；``align_price=True`` 时只把存入的 ``price``（#11）按 `/market` 口径对齐。
    未满足判据时**不删除**，只继续更新实时列 `pct_chg/amount/price`（`time` 冻结在首次入池；仅在有有效价时更新）。
    共享列由 ``begin_batch`` 一次算好；``snapshots`` 也可直接传快照字典（测试/单表调用）。
    """
    batch, owned = coerce_batch(trade_date, snapshots)
    written = 0
    try:
        limit_state = batch.limit_state
        conn = batch.conn
        existing = batch.existing(table)
        start_ns = INTRADAY_START_NS
        dist_th = ADMIT_LIMIT_DISTANCE if admit_distance is None else admit_distance
        seal_th = ADMIT_SEAL_PROB if admit_seal_prob is None else admit_seal_prob
        # 竞价涨停 ∧ 开盘即涨停：不是盘中形成的板，两条入池通道都不放行（9:25 定稿）。
        excluded = batch.auction_open_limit
        # 名称中带 ST：读侧本就隐藏，这里在写侧也拦掉新进（回放/名单未就绪时兜底）。
        st_by_name = batch.st_by_name
        for ts_code, tick_ns, price, pre_close, amount, bid_p1, _bid_v1, upper_limit, pct in batch.rows:
            if tick_ns < start_ns:
                continue  # <09:31（含 09:30 竞价撮合尾巴）不是盘中窗口，本表一个字节都不动
            if price is None or price <= 0:
                continue  # 无有效价，不动已入表行
            known = ts_code in existing
            if not known and ts_code in st_by_name:
                continue  # 名称带 ST：不入盘中池（已入表的不删）
            if not known and ts_code in excluded:
                continue  # 竞价涨停 + 开盘涨停：不入盘中池（已入表的不删）
            is_eligible = eligible(limit_state.get(ts_code))
            # 通道 1：触板（价 >= 涨停价）
            touch_ok = bool(
                upper_limit
                and upper_limit > 0
                and price >= upper_limit
                and is_eligible
            )
            # 通道 2：分数驱动（距涨停价足够近 + 准入模型预测封板）
            prob = seal_probs.get(ts_code) if (seal_probs and is_eligible) else None
            score_ok = bool(
                not touch_ok
                and prob is not None
                and prob >= seal_th
                and within_limit_distance(price, upper_limit, dist_th)
            )
            qualifies = touch_ok or score_ok
            if not known and not qualifies:
                # 名单外且两条通道都不满足：丢弃（榜单外绝大多数票在此结束）
                continue
            shown_price = aligned_price_of(tick_ns, price, bid_p1) if align_price else price  # #11
            if qualifies:
                if not known:
                    _audit_admit(
                        table, trade_date, ts_code, tick_ns, price, pre_close,
                        upper_limit, pct, "touch" if touch_ok else "score", prob,
                    )
                conn.execute(
                    f"INSERT INTO {table} "
                    "(trade_date, ts_code, time, pct_chg, amount, price) VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(trade_date, ts_code) DO UPDATE SET "
                    "pct_chg=excluded.pct_chg, amount=excluded.amount, price=excluded.price",
                    (trade_date, ts_code, ns_to_hms(tick_ns), pct, amount, shown_price),
                )
                existing.add(ts_code)
                written += 1
            elif known:
                # 只增不删：跌出涨停/炸板不再删除，继续更新实时列
                conn.execute(
                    f"UPDATE {table} SET pct_chg=?, amount=?, price=? "
                    "WHERE trade_date=? AND ts_code=?",
                    (pct, amount, shown_price, trade_date, ts_code),
                )
                written += 1
        return written
    finally:
        if owned:
            batch.commit()
            batch.close()


def number(value: Any) -> float | None:
    try:
        return float(value) if value is not None and value != "" else None
    except (TypeError, ValueError):
        return None


def int_(value: Any, default: int = 0) -> int:
    parsed = number(value)
    return int(parsed) if parsed is not None else default


def is_auction_ns(tick_ns: int) -> bool:
    """该 tick 是否落在竞价窗口（与 `/market` 一致）。"""
    secs = tick_ns // 1_000_000_000
    return any(start <= secs < end for start, end in AUCTION_RANGES_SEC)


def market_aligned_price(snap: dict[str, Any], tick_ns: int) -> float | None:
    """与 `/market` 对齐的「最新价」（仅首板组两张表用）。

    竞价窗口内用 `bid_p1`（无则 `price`），其余用 `price`（无则 `bid_p1`）；`≤0 → None`
    （非正价格不是合法成交价，按缺失处理）。
    """
    return aligned_price_of(
        tick_ns, number(snap.get("price")), number(snap.get("bid_p1"))
    )


def ns_to_hms(ns: int) -> str:
    if ns <= 0:
        return ""
    secs = ns // 1_000_000_000
    hour, rem = divmod(secs, 3600)
    minute, second = divmod(rem, 60)
    return f"{hour:02d}:{minute:02d}:{second:02d}"


def pct_chg(price: float | None, pre_close: float | None) -> float | None:
    """涨幅（%）。非正价格按缺失处理（0 不是合法成交价），不编造 -100%。"""
    if price is None or pre_close is None or price <= 0 or pre_close <= 0:
        return None
    return round((price - pre_close) / pre_close * 100, 2)


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(sources.immutable_db_path(), timeout=30)
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def existing_codes(conn: sqlite3.Connection, table: str, trade_date: str) -> set[str]:
    return {str(row[0]) for row in conn.execute(f"SELECT ts_code FROM {table} WHERE trade_date = ?", (trade_date,))}


# ── 已入板记档（latch）──────────────────────────────────────────────────────

def _admitted_file(trade_date: str) -> Path:
    if ADMITTED_PATH:
        return Path(ADMITTED_PATH.format(date=trade_date))
    return Path(sources.immutable_db_path()).parent / f"board_admitted_{trade_date}.json"


def _load_admitted(trade_date: str) -> dict[str, set[str]]:
    """读该交易日的记档（缺失/损坏都当作空，不影响展示）。"""
    path = _admitted_file(trade_date)
    try:
        with path.open(encoding="utf-8") as f:
            raw = json.load(f)
    except FileNotFoundError:
        return {}
    except Exception as exc:  # noqa: BLE001
        logger.warning("已入板记档: 读取 %s 失败: %s", path, exc)
        return {}
    out: dict[str, set[str]] = {}
    if isinstance(raw, dict):
        for table, codes in raw.items():
            if isinstance(codes, list):
                out[str(table)] = {str(c) for c in codes}
    return out


def _save_admitted(trade_date: str, data: dict[str, set[str]]) -> None:
    """落盘（原子替换）；失败只告警——记档是展示优化，不能拖垮看板。"""
    path = _admitted_file(trade_date)
    tmp = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(
            json.dumps({t: sorted(c) for t, c in data.items()}, ensure_ascii=False),
            encoding="utf-8",
        )
        tmp.replace(path)
    except Exception as exc:  # noqa: BLE001
        logger.warning("已入板记档: 写入 %s 失败: %s", path, exc)


def _admitted_for(trade_date: str) -> dict[str, set[str]]:
    """该交易日的记档（惰性加载，进程内缓存；按日隔离，末日淘汰）。"""
    with _admitted_lock:
        got = _admitted.get(trade_date)
        if got is not None:
            return got
        data = _load_admitted(trade_date)
        if len(_admitted) >= _ADMITTED_MAX_DATES:
            _admitted.pop(next(iter(_admitted)), None)
        _admitted[trade_date] = data
        return data


def admitted_codes(table: str, trade_date: str) -> frozenset[str]:
    """该表当日**已经上过看板**的代码（门槛只拦新进，不删已展示）。"""
    if not ADMITTED_LATCH_ENABLED:
        return frozenset()
    data = _admitted_for(trade_date)
    with _admitted_lock:
        return frozenset(data.get(table, ()))


def admit(table: str, trade_date: str, codes: Any) -> None:
    """把本次进板的代码记入 latch（有变化才落盘）。"""
    if not ADMITTED_LATCH_ENABLED:
        return
    with _admitted_lock:
        data = _admitted_for(trade_date)
        bucket = data.setdefault(table, set())
        before = len(bucket)
        bucket.update(str(c) for c in codes)
        changed = len(bucket) != before
        snapshot = {t: set(c) for t, c in data.items()} if changed else None
    if snapshot is not None:
        _save_admitted(trade_date, snapshot)


def reset_admitted_cache() -> None:
    """清空进程内缓存（测试/日期切换用；不删盘上文件）。"""
    with _admitted_lock:
        _admitted.clear()


def reset_admitted(trade_date: str) -> None:
    """清某交易日的 latch：内存缓存 + 盘上 ``board_admitted_<date>.json``。

    回放切换用：latch 按交易日持久化，不清会让回放继承实盘/上一次回放的名单，
    从而绕过当前门槛（回放会话必须自包含）。历史只读视图本来就不走 latch，
    删掉该日文件不影响历史展示。
    """
    if not trade_date:
        return
    with _admitted_lock:
        _admitted.pop(trade_date, None)
    if not ADMITTED_LATCH_ENABLED:
        return
    try:
        _admitted_file(trade_date).unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("board: 清理已入板记档失败 date=%s: %s", trade_date, exc)


def auction_min_seal_prob(table: str, row_time: Any) -> float:
    """竞价表按首次入池时间返回封板概率门槛；其它表用全局 MIN_SEAL_PROB。

    适用于 ``first_board_auction_snapshot`` 与 ``consecutive_auction_snapshot``：

    - time < 09:20:00 → ``BOARD_AUCTION_EARLY_MIN_SEAL_PROB``（默认 0.82）
    - time >= 09:20:00 或缺失 → ``BOARD_AUCTION_LATE_MIN_SEAL_PROB``（默认 0.70）
    """
    if table not in AUCTION_TABLES:
        return MIN_SEAL_PROB
    text = str(row_time or "")
    if text and text < AUCTION_EARLY_CUTOFF:
        return AUCTION_EARLY_MIN_SEAL_PROB
    return AUCTION_LATE_MIN_SEAL_PROB


def min_seal_prob_for(table: str, row_time: Any) -> float:
    """按表类型返回封板概率准入门槛。

    - 竞价表（首板竞价/连板竞价）：按首次入池时间分档（0.82 / 0.70）
    - 盘中表（首板盘中/连板盘中）：固定 ``BOARD_INTRADAY_MIN_SEAL_PROB``（默认 0.8）
    - 其它表：``BOARD_MIN_SEAL_PROB``（默认 0.75）
    """
    if table in AUCTION_TABLES:
        return auction_min_seal_prob(table, row_time)
    if table in INTRADAY_TABLES:
        return INTRADAY_MIN_SEAL_PROB
    return MIN_SEAL_PROB


def freeze_auction_tables(trade_date: str) -> dict[str, int]:
    """09:30 冻结两张竞价表的展示成员（幂等；已冻结的表跳过）。

    冻结的是“当时可见的 row_id 集合”，不是快照表所有行。冻结后：
    - 不再按后续 seal_prob 增减成员（09:25 后的分数不再影响竞价列表）
    - 空列表也会写 meta，表示该表已冻结且为空
    """
    from . import consecutive_auction, first_board_auction

    result: dict[str, int] = {}
    for table, builder in (
        (first_board_auction.TABLE, first_board_auction),
        (consecutive_auction.TABLE, consecutive_auction),
    ):
        if sources.load_auction_frozen(table, trade_date) is not None:
            continue
        rows = builder.build_rows(trade_date)
        codes = [str(row["row_id"]) for row in rows if row.get("row_id")]
        result[table] = sources.save_auction_frozen(table, trade_date, codes)
        logger.info(
            "board: 竞价表 09:30 冻结 table=%s date=%s rows=%d",
            table,
            trade_date,
            len(codes),
        )
    return result


def build_rows(
    table: str,
    trade_date: str,
    own_auction: bool = False,
) -> list[dict[str, Any]]:
    """读快照表 → 13 列行（tick 派生列取自表；非 tick 列从权威来源拼）。

    ``#12 竞价涨幅`` / ``#13 竞价金额`` 的来源**按表区分**（不是兑底）：
    - 竞价类表（``own_auction=True``，首板竞价01 / 连板竞价05）：用**表自己**的
      ``auction_pct/auction_amount``——写入端在 ``<09:30`` 从实时行情（shm）冻结；
    - 其余表（盘中×2 / 翘板 / 容量）：取全市场 09:25 竞价快照 ``auction_limit``。
    """
    st, delisting = exclusion_sets(trade_date)
    rows = [
        row
        for row in sources._select(table, READ_COLUMNS, "trade_date = ?", (trade_date,))
        if not is_excluded(str(row["ts_code"]), trade_date, st, delisting)
    ]
    # 竞价表 09:30 冻结后只展示冻结成员；不再按后续 seal_prob 增减。
    # 历史只读视图（show_all_rows）不走冻结：只展示表里实际落的行。
    frozen = (
        sources.load_auction_frozen(table, trade_date)
        if table in AUCTION_TABLES and not showing_all_rows()
        else None
    )
    if frozen is not None:
        rows = [row for row in rows if str(row["ts_code"]) in frozen]
    if not rows:
        return []
    names = sources.load_names(trade_date)
    lu_desc = sources.load_lu_desc()
    float_mv = sources.load_float_mv()
    float_shares = sources.load_float_shares()
    # 当日口径：daily_basic 盘中未发布 → 用「流通股本 × 最新价」现算；历史日期保持当日 circ_mv
    intraday_mv = trade_date == sources.panels_trade_date()
    scores = sources.load_strategy_scores(trade_date)
    # 历史视图：连已下线的模型列一起读（旧交易日只有 v1/v2/live_clf 出过分）。
    model_scores = sources.load_model_scores(
        trade_date, include_disabled=showing_all_rows()
    )
    # 模型分数的行情时刻（Runner 写入的因子行 ts_event；0/墙钟 = 无法对齐）。
    model_score_ts = sources.load_model_score_ts(trade_date)
    current_session = trade_date == sources.panels_trade_date()
    admission_key = sources.load_admission_output()
    # 历史视图：准入列当日无分时按新→旧模型兜底（口径与列名标注见
    # sources.resolve_seal_prob_column；实时口径只看准入列，行为不变）。
    seal_key, _seal_label = sources.resolve_seal_prob_column(
        trade_date, any_model=showing_all_rows()
    )
    # 竞价类表不关 auction_limit；其余表才读它
    auction = {} if own_auction else sources.load_auction(trade_date)
    codes = [str(row["ts_code"]) for row in rows]
    # HistCache 按窗口内 daily 反推全集：停牌跨窗口/复牌首日会整只缺席 → 读时按
    # ts_code 补一次 daily_basic（只补市值/股本，不回写 HistCache，不影响打分）。
    float_mv, float_shares = sources.with_float_fallback(float_mv, float_shares, codes)
    events = sources.load_event_contexts(codes)
    # 行级「当前是否封板」：stock_status.is_sealed（首封/回封=1，炸板=0）。
    # 无行 = 当日没产生过封板事件 = 未封。只供前端算表头封板率，不做后端预聚合。
    seal_status = sources.load_seal_status(trade_date)
    # 涨停价 / 封单金额：只供前端「隐藏涨停」过滤（当日实时 tick → 历史 stock_status）。
    limit_states = sources.load_limit_states(trade_date)
    manual_topics = sources.load_manual_topics()
    # 同花顺兜底是「当前」板块归属，历史日期不适用（避免把今天的题材贴到旧帧上）。
    fallback_topics = (
        sources.load_fallback_topics(codes) if trade_date == sources.panels_trade_date() else {}
    )
    # 已入板记档：门槛只决定「能不能新进」，已展示过的不再因跌破门槛而消失。
    # 竞价表一旦 09:30 冻结，成员固定，不再走门槛/latch。
    latch = table not in SEAL_PROB_EXEMPT_TABLES and frozen is None and not showing_all_rows()
    admitted = admitted_codes(table, trade_date) if latch else frozenset()
    newly_admitted: list[str] = []

    result: list[dict[str, Any]] = []
    for row in rows:
        ts_code = str(row["ts_code"])
        # 最新价 / 涨幅 / 成交额：内存实时缓存优先（tick 级），miss 才用落库值。
        # 缓存只服务当前摄入日（见 board/value_cache）：历史日期/刚启动天然 miss。
        row_price, row_pct_chg, row_amount = value_cache.pick(
            ts_code,
            trade_date,
            number(row["price"]),
            number(row["pct_chg"]),
            number(row["amount"]),
        )
        event = events.get(ts_code, {})
        score = scores.get(ts_code, {})
        limits = limit_states.get(ts_code) or {}
        model_values = dict(model_scores.get(ts_code, {}))
        # 快回放对齐：因子链/Runner 可能跑在 tick 消费端前面。
        # 只丢掉「比分母板当前 tick 还新」的分数；无法对齐（0/墙钟/历史）不过滤。
        board_tick_ns = 0
        admission_filtered = False
        if current_session:
            from ..market import state as market_state

            tick_snap = market_state.tick_cache.get(ts_code)
            if tick_snap is not None:
                board_tick_ns = tick_snap.tick_ns
        # 只有当前会话（live/回放）才做“未来分数”过滤；历史只读视图的分数是终值，
        # 行内 time 是首次入池时刻，用它比较会把后续合法分数误判为超前。
        score_ts = model_score_ts.get(ts_code, {}) if current_session else {}
        if score_ts and board_tick_ns > 0:
            for key in list(model_values):
                if sources.score_is_ahead(score_ts.get(key), board_tick_ns, trade_date):
                    if admission_key and key == admission_key:
                        admission_filtered = True
                    model_values.pop(key, None)
        # 兜底链选中的是旧模型列时，把值落到**准入列**上展示（列名已由
        # resolve_seal_prob_column 标成「封板概率(v2)」等）；原列键也保留。
        if seal_key and admission_key and seal_key not in (admission_key, sources.STRATEGY_SEAL_PROB):
            fallback_value = number(model_values.get(seal_key))
            if fallback_value is not None:
                model_values[admission_key] = fallback_value
        # 准入门槛改由 admission_output 指定的主模型字段驱动（D19）；
        # 兼容旧库（无多模型数据）时回落旧链路 strategy_score.seal_prob。
        seal_prob = number(model_values.get(admission_key or "limit_up_v1.seal_prob"))
        # 主模型分数因“超前”被丢弃时，不再回落旧链路 strategy_score（它没有
        # input_ts，无法对齐，回落会把未来分数重新带进看板）。
        if seal_prob is None and not admission_filtered:
            seal_prob = number(score.get("seal_prob"))
        min_seal_prob = min_seal_prob_for(table, row["time"])
        if latch and (seal_prob is None or seal_prob < min_seal_prob) and ts_code not in admitted:
            # 无封板概率（尚未出分）或低于门槛，且从未上过看板 → 不出现在看板。
            continue
        if latch and ts_code not in admitted:
            newly_admitted.append(ts_code)
        if own_auction:
            auction_pct = number(row["auction_pct"])
            auction_amount = number(row["auction_amount"])
        else:
            auc = auction.get(ts_code) or {}
            auction_pct = number(auc.get("pct_chg"))
            auction_amount = number(auc.get("amount"))
        if own_auction and row_pct_chg is None:
            # 竞价窗口内 shm last_price=0 → #6 实时涨幅缺失；按契约 §2 #6 降级用同源的竞价涨幅。
            row_pct_chg = auction_pct
        reason = lu_desc.get(ts_code) or event.get("reason")
        topics = (
            sources.load_topics(ts_code)
            or manual_topics.get(ts_code, [])
            or list(event.get("topics") or [])
        )
        if not topics:
            topics = sources.rank_topics_by_reason(fallback_topics.get(ts_code, []), reason)[:3]
        result.append(
            {
                "row_id": ts_code,
                "time": row["time"],
                "topics": topics,
                "reason": reason,
                "news": event.get("news"),
                "code": ts_code.split(".")[0],
                "name": names.get(ts_code) or ts_code.split(".")[0],
                "pct_chg": row_pct_chg,
                # 兼容键：旧链路两列继续可读（drawer/旧测试）；权威数据在 model_values。
                "score": model_values.get("limit_up_v1.score", score.get("score")),
                "seal_prob": seal_prob,
                "model_values": dict(model_values),
                "amount": row_amount,
                "float_mv": (
                    sources.intraday_float_mv(
                        float_mv.get(ts_code), float_shares.get(ts_code), row_price
                    )
                    if intraday_mv
                    else float_mv.get(ts_code)
                ),
                "price": row_price,
                "auction_pct": auction_pct,
                "auction_amount": auction_amount,
                "hidden": False,
                # 当前仍封（炸板后回落为 False）；前端按「过滤后的可见行」算封板率
                "is_sealed": bool((seal_status.get(ts_code) or {}).get("is_sealed")),
                # 涨停价 / 封单金额（元）：前端「隐藏涨停」= price >= upper_limit 且
                # seal_amount > 3000 万；非 13 列之一，后端不做过滤。
                "upper_limit": limits.get("upper_limit"),
                "seal_amount": limits.get("seal_amount"),
            }
        )
    if newly_admitted:
        admit(table, trade_date, newly_admitted)
    return result


def strategy_table(table_id: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
    spec = next((item for item in groups.STRATEGY_TABLES if item.id == table_id), None)
    name = spec.name if spec else groups.FIXED_TABLE_NAMES.get(table_id, table_id)
    return {
        "id": table_id,
        "name": name,
        "subtitle": "封板率",
        "seal_rate": None,
        "count": len(rows),
        "rows": rows,
    }


def group_metrics(
    rows_by_table: dict[str, list[dict[str, Any]]],
    table_ids: tuple[str, ...],
    day_prices: dict[str, dict[str, float | None]],
) -> dict[str, Any]:
    """组级四价（契约 §3.2）：组内**可见标的**去重后等权平均，口径实现见 ``sources.group_metrics``。

    与 board SSE（`_snapshot_common.envelope`）同一套口径：开/高/低 取 ``sources.load_day_prices``（当日内存 tick 快照
    优先 → ``stock_status`` 回落），收取行内「最新价」列（即行内「涨幅」列同一个价）。
    """
    visible = [
        row
        for table_id in table_ids
        for row in rows_by_table.get(table_id, [])
        if not row.get("hidden") and row.get("row_id")
    ]
    ts_codes = [str(row["row_id"]) for row in visible]
    close_prices = {str(row["row_id"]): number(row.get("price")) for row in visible}
    return sources.group_metrics(ts_codes, day_prices, close_prices)


def metrics_from_tables(
    tables: list[dict[str, Any]],
    day_prices: dict[str, dict[str, float | None]],
) -> dict[str, Any]:
    """按**已组装好的组内表**（合并后的 tables）算组级四价，供 merge 阶段重算使用。"""
    rows_by_table = {str(table["id"]): list(table.get("rows") or []) for table in tables}
    return group_metrics(rows_by_table, tuple(rows_by_table), day_prices)


def news_group() -> dict[str, Any]:
    return {
        "id": groups.NEWS_GROUP[0],
        "name": groups.NEWS_GROUP[1],
        "subtitle": groups.NEWS_GROUP[2],
        "tables": [
            {
                "id": "news_supplement",
                "name": "资讯补充",
                "subtitle": "",
                "seal_rate": None,
                "count": 0,
                "rows": [],
            }
        ],
        "metrics": sources.group_metrics([], {}, {}),
        "note": "",
    }


def envelope(date: str, rows_by_table: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """组装 `{date, groups}`：6 张策略表结构齐全，rows 由 rows_by_table 提供，其余为空。"""
    day_prices = sources.load_day_prices(date)
    result_groups: list[dict[str, Any]] = []
    for group_id, group_name, subtitle, table_ids in groups.GROUP_LAYOUT:
        tables = [strategy_table(table_id, rows_by_table.get(table_id, [])) for table_id in table_ids]
        for table in tables:
            if table["id"] in prev_pool.TABLES and table["id"] in rows_by_table:
                try:
                    table["prev_pool"] = prev_pool.metrics(date, table["id"])
                except Exception:  # noqa: BLE001 - 指标失败不能拖垮整帧
                    logger.warning("board: 计算 %s 的 prev_pool 失败", table["id"], exc_info=True)
                    table["prev_pool"] = None
        result_groups.append(
            {
                "id": group_id,
                "name": group_name,
                "subtitle": subtitle,
                "tables": tables,
                "metrics": metrics_from_tables(tables, day_prices),
            }
        )
    result_groups.append(news_group())
    return {"date": date, "groups": result_groups}
