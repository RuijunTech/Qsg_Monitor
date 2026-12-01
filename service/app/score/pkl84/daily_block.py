"""13 列日线因子：一次算完、按交易日缓存。

与 71 列共享内存因子不同，这 13 列**不来自 `.so`**，而是用 `score_src/` 下的
因子包 + `data/` 下的数据文件在本地算出来::

    f1_price_position            → 3 列   (mapping 12–14)
    f2_limit_state               → 3 列   (15–17)   日线后端，含主板 ST 5% 日期分段
    f3_below_ma                  → 1 列   (18)      比值口径 High/MA5
    f3_prev_bar                  → 2 列   (19–20)   日线后端
    f4_open_gap                  → 3 列   (21–23)
    f7_amt_ratio_ma20_factor_v2  → 1 列   (31)      amount_0925 的 20 日均值

**一天只算一次**：这 13 列全部只依赖 T-1 及更早（f7 依赖当日 9:25 的
`amount_0925`），盘中不变。按 `(交易日, 数据文件 mtime)` 缓存，同一交易日的
后续轮次只做一次字典查表。

数据文件（env 可覆盖；默认值来自模型 bundle 的 `feature_sources.json`，
未提供时回落到 `<repo>/data/`）::

    QSG_DAILY_K_PATH      → data/daily_k_150d.parquet
    QSG_ST_STATUS_PATH    → data/st_status.csv
    QSG_AMOUNT_0925_PATH  → data/amount_0925_last30.csv

**当日那一行来自实时快照段**（`MARKET_SNAPSHOT_SEGMENT`，由 quote-ingest 的
`MarketSnapshotStore` 写）。原因：日线 parquet 收盘后才生成，而 13 列里有 6 列
需要当日数据 —— `f1_ma120_dev`（当日 close）、`f1_close_rank120`（当日 high/low）、
`f4`×3（当日 open）、`f7`（当日 9:25 成交额）。快照段布局版本 ≥2 才带
open/high/low（旧写端读到 `None`），此时这 6 列按 NaN 处理，**不拿 T-1 顶替**
（口径不同会让模型收到"看起来有值但是错的"输入）。

当日值随 tick 变化，所以块缓存键里带一个刷新桶（`QSG_DAILY_BLOCK_REFRESH`
秒，默认 30）：同一天内每 30 秒最多重算一次，避免 10 秒轮次里每轮 1.7s 的重算。

因子文件/数据文件缺失 → **抛错**（不静默返回空表：13 列全 NaN 的模型能跑但
分数没有意义，比直接失败更难排查）。
"""
from __future__ import annotations

import importlib.util
import logging
import os
import threading
import warnings
from pathlib import Path
from types import ModuleType
from typing import Iterable, Mapping

import pandas as pd

from .feature_map import DAILY_FIELDS

logger = logging.getLogger(__name__)

#: 仓库根（`service/app/score/pkl84/daily_block.py` → 上 4 层）。
REPO_ROOT = Path(__file__).resolve().parents[4]

#: 包装名 → `score_src/<目录>/<文件>.py`（相对仓库根）。
FACTOR_MODULES: dict[str, str] = {
    "f1_price_position": "score_src/f1_price_position/f1_price_position.py",
    "f2_limit_state": "score_src/f2_limit_state/f2_limit_state_daily.py",
    "f3_below_ma": "score_src/f3_below_ma/f3_below_ma.py",
    "f3_prev_bar": "score_src/f3_prev_bar/f3_prev_bar_daily.py",
    "f4_open_gap": "score_src/f4_open_gap/f4_open_gap.py",
    "f7_amt_ratio_ma20_factor_v2": (
        "score_src/f7_amt_ratio_ma20_factor_v2/f7_amt_ratio_ma20.py"
    ),
}

#: 需要**全市场 universe** 才有稳定口径的因子（截面统计）：
#: f7 的缩尾是「按当日全市场分布的 p99 封顶」，只算子集会让封顶值随池子漂移。
CROSS_SECTIONAL_FACTORS: frozenset[str] = frozenset({"f7_amt_ratio_ma20_factor_v2"})

#: 实时快照段（当日开/高/低/量/昨收的唯一进程外来源）。
SNAPSHOT_SEGMENT = os.getenv(
    "MARKET_SNAPSHOT_SEGMENT", "/dev/shm/qsg_aggregation_snapshot"
)

#: 辅助列（**不进 84 维**，只做 shm 列的分母）：上一交易日累计成交量（股）。
# FeatSpec.divisor 指向它（目前只有 f5_unmatched_sell_ratio）。
PREV_VOLUME_COLUMN = "prev_day_volume"
#: 算 T-1 往前的自然日回看窗口（覆盖国庆等长假；只用交易日历里的交易日）。
PREV_VOLUME_LOOKBACK_DAYS = int(os.getenv("QSG_PREV_VOLUME_LOOKBACK_DAYS", "45"))
#: 当日叠加行的重算周期（秒）。当日值随 tick 变，块不可能"一天只算一次"。
REFRESH_SECONDS = max(1.0, float(os.getenv("QSG_DAILY_BLOCK_REFRESH", "30")))

#: 快照字段 → 日线面板字段（`price` 当当日 close 用）。
SNAPSHOT_OVERLAY_FIELDS = {
    "open": "open",
    "high": "high",
    "low": "low",
    "close": "price",
    "pre_close": "pre_close",
    "volume": "acc_volume",
}

#: 数据文件 env → 默认相对路径。
SOURCE_ENVS: dict[str, tuple[str, str]] = {
    "daily_k": ("QSG_DAILY_K_PATH", "data/daily_k_150d.parquet"),
    "st_status": ("QSG_ST_STATUS_PATH", "data/st_status.csv"),
    "amount_0925": ("QSG_AMOUNT_0925_PATH", "data/amount_0925_last30.csv"),
}

_module_cache: dict[str, ModuleType] = {}
_lock = threading.Lock()
_layout_warned = False
_block_cache: dict[tuple[str, tuple], dict[str, dict[str, float]]] = {}


class DailyBlockError(RuntimeError):
    """日线因子块无法构建（因子文件或数据文件缺失）。"""


def _resolve_path(value: str | None, default_rel: str) -> Path:
    """路径解析：显式值 > 相对仓库根的默认值。"""
    if value:
        path = Path(value).expanduser()
        return path if path.is_absolute() else REPO_ROOT / path
    return REPO_ROOT / default_rel


def data_paths(sources: Mapping[str, str] | None = None) -> dict[str, Path]:
    """三个数据文件的最终路径（env 优先于 bundle 配置）。"""
    sources = sources or {}
    out: dict[str, Path] = {}
    for key, (env, default_rel) in SOURCE_ENVS.items():
        configured = os.getenv(env, "").strip() or str(sources.get(key) or "").strip()
        out[key] = _resolve_path(configured, default_rel)
    return out


def _apply_env(sources: Mapping[str, str] | None) -> None:
    """把 bundle 配置的路径透传成因子侧认的 env（因子包只读 env）。"""
    for key, (env, _default) in SOURCE_ENVS.items():
        if os.getenv(env, "").strip():
            continue
        value = str((sources or {}).get(key) or "").strip()
        if value:
            path = _resolve_path(value, SOURCE_ENVS[key][1])
            os.environ[env] = str(path)


def _load_module(relpath: str) -> ModuleType:
    module = _module_cache.get(relpath)
    if module is not None:
        return module
    full = REPO_ROOT / relpath
    if not full.is_file():
        raise DailyBlockError(f"因子文件不存在：{full}")
    name = "qsg_daily_" + full.stem
    spec = importlib.util.spec_from_file_location(name, full)
    if spec is None or spec.loader is None:  # pragma: no cover - 正常不会发生
        raise DailyBlockError(f"无法加载因子文件：{full}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _module_cache[relpath] = module
    return module


def _to_qlib_code(value: str) -> str:
    """`600000.SH` → `SH600000`（快照段是 Tushare 形式，日线面板是 qlib 码）。"""
    text = str(value or "").strip()
    if not text or "." not in text:
        return text
    body, _, exchange = text.partition(".")
    return f"{exchange.upper()}{body.zfill(6)}"


def snapshot_overlay(segment: str | None = None) -> tuple[dict[str, dict[str, float]], int]:
    """读实时快照段，返回 ``({字段: {qlib 码: 值}}, market_time_ns)``。

    段不可用 / 布局版本 < 2（旧写端不带 open/high/low）→ 返回 ``({}, 0)``，
    调用方据此把那 6 列按 NaN 处理。
    """
    from ...persistence.snapshot_reader import MarketSnapshotReader

    global _layout_warned
    path = (segment or SNAPSHOT_SEGMENT).strip() or SNAPSHOT_SEGMENT
    reader = MarketSnapshotReader(path)
    if not reader.open():
        return {}, 0
    try:
        if not reader.has_ohlc():
            # 每 30 秒重建一次块，这条只该说一次，不能刷日志
            if not _layout_warned:
                logger.warning(
                    "日线块：快照段布局版本 %s < 2（quote-ingest 未升级），"
                    "当日开/高/低不可用 → f1 两列与 f4 三列按 NaN 处理",
                    reader.layout_version(),
                )
                _layout_warned = True
            return {}, 0
        snapshots = reader.read_snapshots()
        market_time = reader.market_time_ns()
    except Exception as exc:  # noqa: BLE001 - 读段失败不阻断打分
        logger.warning("日线块：读快照段失败：%s", exc)
        return {}, 0
    finally:
        reader.close()

    overlay: dict[str, dict[str, float]] = {}
    for symbol, snap in snapshots.items():
        code = _to_qlib_code(symbol)
        if not code:
            continue
        for field, key in SNAPSHOT_OVERLAY_FIELDS.items():
            value = snap.get(key)
            if value is None:
                continue
            try:
                numeric = float(value)
            except (TypeError, ValueError):
                continue
            if numeric != numeric or numeric <= 0.0:  # 0/负值 = 尚无成交
                continue
            overlay.setdefault(field, {})[code] = numeric
    return overlay, market_time


class _TodayOverlayLoader:
    """把当日快照行叠加到日线 loader 上（因子代码看到的仍是标准 panel）。"""

    def __init__(self, base, today: str, overlay: dict[str, dict[str, float]]) -> None:
        self._base = base
        self._today = today
        self._overlay = overlay

    def get_trade_calendar(self, start_date: str, end_date: str) -> list[str]:
        days = list(self._base.get_trade_calendar(start_date, end_date))
        lo = str(start_date).replace("-", "")
        hi = str(end_date).replace("-", "")
        if self._overlay and lo <= self._today <= hi and self._today not in days:
            days.append(self._today)
            days.sort()
        return days

    def load_daily_panel(self, fields, start_date, end_date, stock_codes=None):
        panel = self._base.load_daily_panel(
            fields, start_date, end_date, stock_codes=stock_codes
        )
        if not self._overlay:
            return panel
        days = self.get_trade_calendar(start_date, end_date)
        if self._today not in days:
            return panel
        stamp = pd.Timestamp(self._today)
        for field in fields:
            frame = panel.get(field)
            if frame is None:
                continue
            # **每个字段都补今日行**（缺值填 NaN）：否则各字段行数不一致，
            # 因子里的 shift(1)/rolling 会按不同对齐算，静默错位。
            values = self._overlay.get(field) or {}
            row = pd.Series(values, dtype="float64")
            if frame.shape[1]:
                row = row.reindex(frame.columns)
            frame.loc[stamp] = row.to_numpy()
            panel[field] = frame.sort_index()
        return panel


def _loader(path: Path):
    """加载 `tools/daily_k_loader.py`（它不是包，按文件加载）。"""
    module = _load_module("tools/daily_k_loader.py")
    if not path.is_file():
        raise DailyBlockError(
            f"日线 parquet 不存在：{path}"
            f"（生成：tools/build_daily_k_parquet.py；env QSG_DAILY_K_PATH 可覆盖）"
        )
    return module.DailyKLoader(path)


def _fingerprint(paths: Mapping[str, Path]) -> tuple:
    marks: list[tuple[str, float]] = []
    for key in sorted(paths):
        try:
            marks.append((key, paths[key].stat().st_mtime))
        except OSError:
            marks.append((key, -1.0))
    return tuple(marks)


def _attach_prev_day_volume(
    block: dict[str, dict[str, float]], loader, trade_date: str
) -> None:
    """把 T-1 累计成交量写进 block（辅助列，不进 84 维）。

    **T-1 = 交易日历里 trade_date 的前一个交易日**，不是自然日前一天：单纯
    `trade_date - 1day` 会落到周末/节假日；而直接在 parquet 原始行上 `shift(1)`
    又会跨过缺口（某天构建失败/上游缺日时，静默取到更早的那天当 T-1）。
    所以先 `reindex` 到交易日历（缺口变 NaN），再 `shift(1)`。

    只接受 >0 的值：停牌（0）与缺日（NaN）一律不落表 → 分母缺失 → 比值 NaN。
    取不到（文件缺列/单元格异常）不抛错：该辅助列缺席时，依赖它的列按 NaN 处理。
    """
    try:
        hist_start = (
            pd.Timestamp(str(trade_date))
            - pd.Timedelta(days=PREV_VOLUME_LOOKBACK_DAYS)
        ).strftime("%Y%m%d")
        calendar = [str(day) for day in
                    loader.get_trade_calendar(hist_start, str(trade_date))]
        if not calendar:
            return
        # base loader 的日历只到 T-1（parquet 收盘后才生成今日行）：显式补上 T，
        # 让 shift(1) 落在「上一交易日」上，而不是 .loc[T] 直接 KeyError。
        today = str(trade_date).replace("-", "")
        if today not in calendar:
            calendar.append(today)
            calendar.sort()
        panel = loader.load_daily_panel(
            ["volume"], hist_start, str(trade_date),
            stock_codes=list(block) or None,
        )
        volume = panel.get("volume")
        if volume is None or volume.empty:
            return
        volume = volume.copy()
        volume.index = pd.to_datetime(pd.Index(volume.index).astype(str))
        index = pd.DatetimeIndex([pd.Timestamp(day) for day in calendar])
        # 缺口显式变 NaN，shift(1) 才是「上一交易日」
        previous = volume.reindex(index=index).shift(1).loc[pd.Timestamp(str(trade_date))]
        for code, value in previous.items():
            try:
                numeric = float(value)
            except (TypeError, ValueError):
                continue
            if not (numeric > 0.0) or numeric != numeric:
                continue
            block.setdefault(str(code), {})[PREV_VOLUME_COLUMN] = numeric
    except (DailyBlockError, FileNotFoundError, ValueError, KeyError) as exc:
        logger.warning("日线块：%s 不可用，依赖它的列按 NaN 处理：%s",
                       PREV_VOLUME_COLUMN, exc)


def build_block(
    trade_date: str,
    sources: Mapping[str, str] | None = None,
    codes: Iterable[str] | None = None,
) -> dict[str, dict[str, float]]:
    """算 13 列日线因子，返回 ``{qlib_code: {列名: 值}}``。

    当日那一行取自实时快照段（见模块文档）；快照不可用时 6 个当日相关列
    按 NaN 处理（其余 7 列仍按 T-1 计算）。

    ``codes``（可选，ts_code 或 qlib 码都行）：只算这些标的的日线因子。
    打分链路只关心本轮要出分的池内票（几十只），全市场 5500+ 只每次都全量重算
    要 7~8 秒，会把 5 秒一轮的 runner 饿死。传了 ``codes`` 就按它收窄 universe，
    并把它并入缓存 key（不同子集不互相复用）。
    """
    _apply_env(sources)
    paths = data_paths(sources)
    segment = str((sources or {}).get("snapshot") or "").strip() or None
    overlay, market_time = snapshot_overlay(segment)
    bucket = int(market_time // int(REFRESH_SECONDS * 1_000_000_000))
    wanted_codes: tuple[str, ...] | None = None
    if codes is not None:
        picked = sorted({_to_qlib_code(c) for c in codes if _to_qlib_code(c)})
        wanted_codes = tuple(picked)
    key = (str(trade_date), _fingerprint(paths), bucket, wanted_codes)
    with _lock:
        cached = _block_cache.get(key)
        if cached is not None:
            return cached
        _block_cache.clear()  # 只保留最新一份，避免跨日累积

    base_loader = _loader(paths["daily_k"])
    loader = base_loader
    universe = list(loader.symbols)
    if overlay:
        loader = _TodayOverlayLoader(loader, str(trade_date), overlay)
        extra = set(overlay.get("close", {})) | set(overlay.get("open", {}))
        universe = sorted(set(universe) | extra)
    # 全市场 universe（f7 的截面 p99 缩尾必须用它，否则封顶值随子集漂移）
    full_universe = universe
    wanted_set: set[str] | None = None
    if wanted_codes is not None:
        # 只保留目标票；交集为空时退全市场（宁慢勿错，日志只提示一次）
        keep = set(universe) & set(wanted_codes)
        if keep:
            wanted_set = set(keep)
            universe = sorted(keep)
        else:
            logger.warning(
                "日线块：codes(%d) 与 universe 无交集，退回全市场计算",
                len(wanted_codes),
            )

    block: dict[str, dict[str, float]] = {}
    for factor, relpath in FACTOR_MODULES.items():
        module = _load_module(relpath)
        # 截面统计的因子（目前只有 f7 的当日 p99 缩尾）必须用全市场 universe；
        # 逐票时序因子用收窄后的 universe 即可（打分层只要池内票）。
        factor_universe = (
            full_universe if factor in CROSS_SECTIONAL_FACTORS else universe
        )
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            frame = module.Factor(loader).compute(
                start_date=str(trade_date), end_date=str(trade_date),
                universe=factor_universe,
            )
        for item in caught:
            logger.warning("日线因子 %s: %s", factor, item.message)

        wanted = [
            (field, name) for pkg, field, name in DAILY_FIELDS if pkg == factor
        ]
        missing = [field for field, _ in wanted if field not in frame.columns]
        if missing:
            raise DailyBlockError(
                f"因子 {factor} 缺少输出字段 {missing}（实际 {list(frame.columns)}）"
            )
        for field, name in wanted:
            series = frame.set_index("symbol")[field]
            for symbol, value in series.items():
                if wanted_set is not None and str(symbol) not in wanted_set:
                    continue
                try:
                    numeric = float(value)
                except (TypeError, ValueError):
                    continue
                if numeric != numeric:  # NaN 不落表：取不到即 NaN
                    continue
                block.setdefault(str(symbol), {})[name] = numeric

    # 辅助列（分母）用 base loader 算：当日叠加行不参与，只要 T-1 的成交量。
    _attach_prev_day_volume(block, base_loader, str(trade_date))
    with _lock:
        _block_cache[key] = block
    return block
