"""84 列模型输入的**唯一事实来源**：`(signal, field)` / 日线因子 → 训练侧列名。

84 列 = 71 列共享内存（8 支 `.so`）+ 13 列日线因子（`score_src/` + `data/`）。
列名与顺序见 :data:`FEATURE_ORDER`（训练 CSV 的列序，`score_so/mapping.txt` 的行序
与之逐行一致）：索引 i → `huaxin_v1_i`。

**顺序必须照训练 CSV，不能自己排**：pkl 里的 xgboost booster `feature_names=None`，
推理端只按位置取列。2026-11 之前的实现按列名字母序排 → 与训练 CSV 的列序在 83/84
个位置上都不同（唯一重合的是 index 52），喂进去的 84 维等于打乱，`seal_prob`/`score`
不可用。判定依据是模型 split 阈值的位置指纹（例：index 63 的切点是 9.25e7–1.44e8，
只有 `limit_up_time` 的 HHMMSSFFF 对得上；index 61 的 4.1–19.1 是
`limit_up_time_value` 的 ln 秒；index 24 的切点恰好是 2/3，是 `f2_limit_days_ago`）。

**取值规则（真数据实测后确定）**：部分 `.so` 同时 emit 主值 `value` 和同值的具名
字段（实测 `limit_up_jump.value == tick_jump_sum`、`limit_up_momentum.value ==
ret_600s`、`limit_up_strength.value == order_imbalance`）。因此这里**优先取具名
字段**，`value` 只作回落 —— 不同构建对主值是否改名不一致，回落让映射对两者都成立。
唯一必须用 `value` 的是 `limit_up_time`（它没有同名的具名字段）。

**信号名别名**：因子段里的 key 前缀来自 `.so` 的 `Signal::name()`，契约名写在本模块。
同一逻辑改过名（`limit_up_cancel` → `limit_up_cancel_v4`，为的是不与旧版原始口径串列），
而现网构建又退回了旧名。两边都接受（见 :data:`SIGNAL_ALIASES`）：列名规则仍按契约名
（`BARE_SIGNALS` → 裸字段名），所以 84 列的名字/顺序/权重都不变，只是取值多认一个前缀。

列名规则不统一（历史遗留，不能靠字符串拼）：

| signal | 规则 |
|---|---|
| `auction_cancel` / `limit_up_cancel_v4` / `f5_probe` / `f6_auction` | 直接用字段名 |
| `limit_up_jump` / `limit_up_momentum` / `limit_up_strength` | `{signal}_{field}` |
| `limit_up_time` | `value` → `limit_up_time_value`；`seconds_from_open` → `limit_up_time_seconds_from_open`；`limit_up_time` 不变 |
"""
from __future__ import annotations

from dataclasses import dataclass

#: 共享内存来源的信号 → 该信号 emit 的具名字段（照真因子段实测的 payload 字段表）。
#: 刻意**不含** `value`：它是同值具名字段的副本（见 :data:`FALLBACK_FIELDS`）。
SIGNAL_FIELDS: dict[str, tuple[str, ...]] = {
    "auction_cancel": (
        "auction_cancel_count_ratio",
        "auction_big_cancel_count_ratio",
        "auction_cancel_amount_ratio",
        "auction_big_cancel_amount_ratio",
        "auction_sell_cancel_count_ratio",
        "auction_sell_big_cancel_amount_ratio",
        "auction_max_1min_cancel_amount_ratio",
    ),
    "limit_up_cancel_v4": (
        "cancel_count_ratio",
        "big_cancel_count_ratio",
        "cancel_amount_ratio",
        "big_cancel_amount_ratio",
        "sell_cancel_count_ratio",
        "sell_big_cancel_amount_ratio",
        "max_1min_cancel_amount_ratio",
    ),
    "f5_probe": (
        "f5_min_price_ratio",
        "f5_max_price_ratio",
        "f5_recovery",
        "f5_unmatched_sell_ratio",
    ),
    "f6_auction": (
        "f6_auction_amp",
        "f6_auction_stable_flag",
        "f6_last_vs_first",
    ),
    "limit_up_jump": (
        "tick_jump_sum",
        "tick_jump_ewa_10s",
        "tick_jump_ewa_30s",
        "tick_jump_ewa_60s",
        "tick_jump_ewa_300s",
        "tick_jump_ewa_600s",
        "huge_jump_sum",
        "huge_jump_ewa_10s",
        "huge_jump_ewa_30s",
        "huge_jump_ewa_60s",
        "huge_jump_ewa_300s",
        "huge_jump_ewa_600s",
    ),
    "limit_up_momentum": (
        "ret_600s",
        "ret_3s",
        "ret_10s",
        "ret_30s",
        "turnover_share_3s",
        "turnover_share_10s",
        "turnover_share_30s",
        "turnover_share_600s",
    ),
    "limit_up_strength": (
        "order_imbalance",
        "active_imbalance",
        "price_deviation",
        "max_buy_order_num_3s",
        "max_buy_order_num_10s",
        "max_buy_order_num_30s",
        "max_buy_order_num_60s",
        "max_buy_order_amount_3s",
        "max_buy_order_amount_10s",
        "max_buy_order_amount_30s",
        "max_buy_order_amount_60s",
        "max_sell_order_num_3s",
        "max_sell_order_num_10s",
        "max_sell_order_num_30s",
        "max_sell_order_num_60s",
        "max_sell_order_amount_3s",
        "max_sell_order_amount_10s",
        "max_sell_order_amount_30s",
        "max_sell_order_amount_60s",
        "max_order_num_ratio_3s",
        "max_order_num_ratio_10s",
        "max_order_num_ratio_30s",
        "max_order_num_ratio_60s",
        "max_order_amount_ratio_3s",
        "max_order_amount_ratio_10s",
        "max_order_amount_ratio_30s",
        "max_order_amount_ratio_60s",
    ),
    "limit_up_time": (
        "value",
        "limit_up_time",
        "seconds_from_open",
    ),
}

#: 列名直接用字段名的信号（不带 signal 前缀）。
BARE_SIGNALS: frozenset[str] = frozenset(
    {"auction_cancel", "limit_up_cancel_v4", "f5_probe", "f6_auction"}
)

#: 训练侧的显式改名（`(signal, field)` → 列名）。
RENAMES: dict[tuple[str, str], str] = {
    ("limit_up_time", "value"): "limit_up_time_value",
    ("limit_up_time", "limit_up_time"): "limit_up_time",
    ("limit_up_time", "seconds_from_open"): "limit_up_time_seconds_from_open",
}

#: 具名字段缺失时的回落字段（主值被改名/未改名的两代构建都要能取到）。
FALLBACK_FIELDS: dict[tuple[str, str], str] = {
    ("limit_up_jump", "tick_jump_sum"): "value",
    ("limit_up_momentum", "ret_600s"): "value",
    ("limit_up_strength", "order_imbalance"): "value",
}

#: 信号名别名：契约名 → 同一逻辑在其它构建里的 `Signal::name()`。
#:
#: `limit_up_cancel_v4` 的 `_v4` 后缀是故意加的——旧版 `limit_up_cancel` 发的是原始
#: 计数/金额，同名会让“指向旧段”的配置静默取到错误口径（见 `scoring/contracts.py`）。
#: 但 2026-11-25 那批新构建 emit 的仍是旧名 `limit_up_cancel`（7 个 `*_ratio` 字段
#: 不变），所以两边都认：主键优先，别名次之。别名只在字段名相同的构建间生效，
#: 若误放的是原始计数版（字段 `cancel_count` 等），别名也匹配不到 → 仍按缺失处理。
#:
#: `auction_cancel` 同理：那批构建里 `libauction_cancel.so` 的 `Signal::name()` 也是
#: `limit_up_cancel`（字段是 `auction_*`，与上面 7 个 `*_ratio` 不相交）。宿主侧
#: `SignalSink::emit` 已改为按字段合并，所以两组字段会同时出现在同一个
#: `limit_up_cancel.<symbol>` 槽里——这里靠别名把 `auction_*` 也读回来。
SIGNAL_ALIASES: dict[str, tuple[str, ...]] = {
    "limit_up_cancel_v4": ("limit_up_cancel",),
    "auction_cancel": ("limit_up_cancel",),
}

#: 需要除以日线列才能得到训练侧口径的 shm 字段。
# `f5_unmatched_sell_ratio`：段里给的是**未匹配卖量（股，9:20 快照 TotalAsk−TotalBid）**，
# 训练侧是「除以上一交易日累计成交量」的比值。分母 `prev_day_volume` 由
# `daily_block.build_block()` 按**交易日历** T-1 现算（见 `daily_block.PREV_VOLUME_COLUMN`），
# 分母缺失/<=0 → NaN（停牌、次新、数据缺日都不填 0、不回退更早的交易日）。
DIVISORS: dict[tuple[str, str], str] = {
    ("f5_probe", "f5_unmatched_sell_ratio"): "prev_day_volume",
}

#: 日线因子：(包装名, 因子输出字段, 训练侧列名)。
#: 包装名 → 实现文件的映射见 `daily_block.FACTOR_MODULES`。
DAILY_FIELDS: tuple[tuple[str, str, str], ...] = (
    ("f1_price_position", "f1_close_pctile120", "f1_close_pctile120"),
    ("f1_price_position", "f1_close_rank120", "f1_close_rank120"),
    ("f1_price_position", "f1_ma120_dev", "f1_ma120_dev"),
    ("f2_limit_state", "f2_has_limit_3d", "f2_has_limit_3d"),
    ("f2_limit_state", "f2_limit_days_ago", "f2_limit_days_ago"),
    ("f2_limit_state", "f2_limit_pos", "f2_limit_pos"),
    ("f3_below_ma", "f3_below_ma", "f3_below_ma"),
    ("f3_prev_bar", "f3_pullback_ratio", "f3_pullback_ratio"),
    ("f3_prev_bar", "f3_yin", "f3_yin"),
    ("f4_open_gap", "f4_intraday_ret", "f4_intraday_ret"),
    ("f4_open_gap", "f4_open_gap", "f4_open_gap"),
    ("f4_open_gap", "f4_open_gap_band", "f4_open_gap_band"),
    ("f7_amt_ratio_ma20_factor_v2", "value", "f7_amt_ratio_ma20_factor_v2"),
)

SOURCE_SHM = "shm"
SOURCE_DAILY = "daily"


@dataclass(frozen=True)
class FeatureSpec:
    """一列训练侧特征。"""

    name: str                        # 训练侧列名（FEATURE_ORDER / mapping.txt 里那一行）
    source: str                      # SOURCE_SHM | SOURCE_DAILY
    signal: str | None = None        # shm：信号名
    field: str | None = None         # shm：payload 里的字段名
    fallback_field: str | None = None  # shm：字段缺失时的回落字段
    factor: str | None = None        # daily：因子包名
    factor_field: str | None = None  # daily：因子输出字段
    divisor: str | None = None       # shm：需要除以的日线列（如 prev_day_volume）
                                     # 分母缺失/<=0 → 整列 NaN（不填 0、不缩窗口）

    @property
    def row_keys(self) -> tuple[str, ...]:
        """`rows` 里的候选键（按优先级；`pipeline._group_by_symbol` 生成 `signal.field`）。"""
        if self.source != SOURCE_SHM:
            return ()
        keys = [f"{self.signal}.{self.field}"]
        for alias in SIGNAL_ALIASES.get(self.signal, ()):
            keys.append(f"{alias}.{self.field}")
        if self.fallback_field:
            keys.append(f"{self.signal}.{self.fallback_field}")
        return tuple(keys)

    @property
    def row_key(self) -> str | None:
        keys = self.row_keys
        return keys[0] if keys else None


def column_name(signal: str, field: str) -> str:
    """`(signal, field)` → 训练侧列名。"""
    renamed = RENAMES.get((signal, field))
    if renamed is not None:
        return renamed
    if signal in BARE_SIGNALS:
        return field
    return f"{signal}_{field}"


#: 84 列的**训练 CSV 列序**（`huaxin_v1_0..83` 的位次）。顺序不做任何排序：
#: 它就是训练时喂进模型的那张表的表头顺序，`build_specs()` 严格照此排列。
#: 与 `score_so/mapping.txt` 的行序逐行一致（测试逐行比对，别单独改一边）。
FEATURE_ORDER: tuple[str, ...] = (
    "f3_below_ma", "f4_open_gap_band", "f4_intraday_ret", "f4_open_gap",
    "f1_close_pctile120", "f1_close_rank120", "f1_ma120_dev",
    "auction_max_1min_cancel_amount_ratio", "auction_sell_big_cancel_amount_ratio",
    "auction_sell_cancel_count_ratio", "auction_big_cancel_amount_ratio",
    "auction_cancel_amount_ratio", "auction_big_cancel_count_ratio",
    "auction_cancel_count_ratio", "f5_unmatched_sell_ratio", "f5_recovery",
    "f5_max_price_ratio", "f5_min_price_ratio", "f7_amt_ratio_ma20_factor_v2",
    "f6_last_vs_first", "f6_auction_stable_flag", "f6_auction_amp", "f3_pullback_ratio",
    "f3_yin", "f2_limit_days_ago", "f2_has_limit_3d", "f2_limit_pos",
    "max_1min_cancel_amount_ratio", "sell_big_cancel_amount_ratio",
    "sell_cancel_count_ratio", "big_cancel_amount_ratio", "cancel_amount_ratio",
    "big_cancel_count_ratio", "cancel_count_ratio",
    "limit_up_strength_max_order_amount_ratio_60s",
    "limit_up_strength_max_order_amount_ratio_30s",
    "limit_up_strength_max_order_amount_ratio_10s",
    "limit_up_strength_max_order_amount_ratio_3s",
    "limit_up_strength_max_order_num_ratio_60s",
    "limit_up_strength_max_order_num_ratio_30s",
    "limit_up_strength_max_order_num_ratio_10s",
    "limit_up_strength_max_order_num_ratio_3s",
    "limit_up_strength_max_sell_order_amount_60s",
    "limit_up_strength_max_sell_order_num_60s",
    "limit_up_strength_max_buy_order_amount_60s",
    "limit_up_strength_max_buy_order_num_60s",
    "limit_up_strength_max_sell_order_amount_30s",
    "limit_up_strength_max_sell_order_num_30s",
    "limit_up_strength_max_buy_order_amount_30s",
    "limit_up_strength_max_buy_order_num_30s",
    "limit_up_strength_max_sell_order_amount_10s",
    "limit_up_strength_max_sell_order_num_10s",
    "limit_up_strength_max_buy_order_amount_10s",
    "limit_up_strength_max_buy_order_num_10s",
    "limit_up_strength_max_sell_order_amount_3s",
    "limit_up_strength_max_sell_order_num_3s",
    "limit_up_strength_max_buy_order_amount_3s",
    "limit_up_strength_max_buy_order_num_3s", "limit_up_strength_price_deviation",
    "limit_up_strength_active_imbalance", "limit_up_strength_order_imbalance",
    "limit_up_time_value", "limit_up_time_seconds_from_open", "limit_up_time",
    "limit_up_jump_huge_jump_ewa_600s", "limit_up_jump_huge_jump_ewa_300s",
    "limit_up_jump_huge_jump_ewa_60s", "limit_up_jump_huge_jump_ewa_30s",
    "limit_up_jump_huge_jump_ewa_10s", "limit_up_jump_huge_jump_sum",
    "limit_up_jump_tick_jump_ewa_600s", "limit_up_jump_tick_jump_ewa_300s",
    "limit_up_jump_tick_jump_ewa_60s", "limit_up_jump_tick_jump_ewa_30s",
    "limit_up_jump_tick_jump_ewa_10s", "limit_up_jump_tick_jump_sum",
    "limit_up_momentum_turnover_share_600s", "limit_up_momentum_turnover_share_30s",
    "limit_up_momentum_turnover_share_10s", "limit_up_momentum_turnover_share_3s",
    "limit_up_momentum_ret_600s", "limit_up_momentum_ret_30s",
    "limit_up_momentum_ret_10s", "limit_up_momentum_ret_3s",
)


def build_specs() -> tuple[FeatureSpec, ...]:
    """生成 84 条规格，**顺序 = `FEATURE_ORDER`**（= `mapping.txt` 行序）。"""
    by_name: dict[str, FeatureSpec] = {}
    for signal, fields in SIGNAL_FIELDS.items():
        for field in fields:
            name = column_name(signal, field)
            by_name[name] = FeatureSpec(
                name=name,
                source=SOURCE_SHM,
                signal=signal,
                field=field,
                fallback_field=FALLBACK_FIELDS.get((signal, field)),
                divisor=DIVISORS.get((signal, field)),
            )
    for factor, factor_field, name in DAILY_FIELDS:
        by_name[name] = FeatureSpec(
            name=name,
            source=SOURCE_DAILY,
            factor=factor,
            factor_field=factor_field,
        )
    missing = [name for name in FEATURE_ORDER if name not in by_name]
    extra = sorted(set(by_name) - set(FEATURE_ORDER))
    if missing or extra:
        raise AssertionError(
            f"FEATURE_ORDER 与实际可算的列不一致：缺 {missing}，多 {extra}"
        )
    return tuple(by_name[name] for name in FEATURE_ORDER)


#: 84 条规格，顺序即 pkl 特征顺序。
SPECS: tuple[FeatureSpec, ...] = build_specs()

#: pkl 的特征名（位置对应 SPECS）。
FEATURE_NAMES: tuple[str, ...] = tuple(
    f"huaxin_v1_{index}" for index in range(len(SPECS))
)

#: 需要从 `rows` 读的键（71 列；含回落键）。
SHM_ROW_KEYS: tuple[str, ...] = tuple(
    key for spec in SPECS for key in spec.row_keys
)

#: 参与共享内存的信号名（8 支，顺序沿用 contracts.FACTOR_NAMES 的口径）。
SIGNALS: tuple[str, ...] = tuple(SIGNAL_FIELDS)


def _validate() -> None:
    names = [spec.name for spec in SPECS]
    if len(SPECS) != 84:
        raise AssertionError(f"84 列规格不完整：得到 {len(SPECS)} 条")
    if len(set(names)) != len(names):
        duplicated = sorted({n for n in names if names.count(n) > 1})
        raise AssertionError(f"列名重复：{duplicated}")
    if names != list(FEATURE_ORDER):
        raise AssertionError("SPECS 顺序必须等于 FEATURE_ORDER（训练 CSV 列序）")
    shm = sum(1 for spec in SPECS if spec.source == SOURCE_SHM)
    daily = sum(1 for spec in SPECS if spec.source == SOURCE_DAILY)
    if (shm, daily) != (71, 13):
        raise AssertionError(f"来源拆分错误：shm={shm} daily={daily}，应为 71/13")


_validate()
