"""59 列模型输入（``pkl/seal_open.pkl``）的**唯一事实来源**。

数据来源：``score_so/1130/seal_open_v2.so``（信号名 ``hx_limit_up_watch_v2``，
一支 `.so` 的 59 个输出字段）。数组顺序 = 训练 CSV 列序 = 模型输入顺序；
索引 i → ``huaxin_v1_i``。

**为什么必须照这个顺序**：booster 的 ``feature_names=None``，推理端只按位置取列，
自己按名字排序就等于把 59 维打乱。顺序来自训练侧（2026-12-03 提供），
改顺序必须同步换权重 / bundle 内的 ``feature_map.csv``，测试逐行比对。

**字段名与共享内存键**：``_group_by_symbol`` 把每条 SignalData 展开成
``{signal}.{field}``，所以第 i 列的取值键是
``hx_limit_up_watch_v2.<FEATURE_ORDER[i]>``。``value`` 这一列另外还有裸
``hx_limit_up_watch_v2`` 兼容键（见 :class:`FeatureSpec.row_keys`）。

**缺失语义**：取不到一律 NaN，不填 0 —— XGBoost 原生吃 NaN。
"""
from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path

#: 产出这 59 个字段的信号名（`.so` 的 `Signal::name()`）。
SIGNAL = "hx_limit_up_watch_v2"

#: 59 列的训练 CSV 列序（= 模型输入顺序）。
FEATURE_ORDER: tuple[str, ...] = (
    "value",
    "emit_mode",
    "high_risk",
    "price_gap_bps",
    "vwap_to_limit_bps",
    "secs_to_close",
    "secs_since_touch",
    "avg_bid1_amt",
    "avg_bid1_amt_change_60s",
    "seal_amt_ma_60s",
    "amt_1m",
    "cancel_amt_1m",
    "buy_cancel_amt_1m",
    "sell_cancel_amt_1m",
    "big_buy_cancel_amt_1m",
    "big_buy_cancel_ratio_1m",
    "active_buy_amt_1m",
    "active_sell_amt_1m",
    "cancel_to_amt_ratio_1m",
    "buy_cancel_ratio_1m",
    "net_buy_cancel_ratio_1m",
    "active_sell_ratio_1m",
    "net_active_flow_1m",
    "cum_net_active_flow_2m",
    "seal_net_change_1m",
    "seal_net_change_accel_1m",
    "net_drain_amt_1m",
    "drain_to_seal_ratio_1m",
    "active_sell_to_seal_ratio_1m",
    "time_to_break_est_1m",
    "amt_3s",
    "cancel_amt_3s",
    "cancel_z_12s",
    "buy_cancel_amt_3s",
    "sell_cancel_amt_3s",
    "big_buy_cancel_ratio_3s",
    "active_buy_amt_3s",
    "active_sell_amt_3s",
    "cancel_to_amt_ratio_3s",
    "buy_cancel_ratio_3s",
    "net_buy_cancel_ratio_3s",
    "active_sell_ratio_3s",
    "net_active_flow_3s",
    "cum_net_active_flow_6s",
    "seal_net_change_3s",
    "seal_net_change_accel_3s",
    "net_drain_amt_3s",
    "drain_to_seal_ratio_3s",
    "active_sell_to_seal_ratio_3s",
    "time_to_break_est_3s",
    "cancel_sell_synergy_3s",
    "intra_bar_pos_3s",
    "risk_score",
    "drain_to_seal_ratio_60s",
    "active_sell_to_seal_ratio_60s",
    "buy_cancel_burst_60s",
    "big_buy_cancel_ratio_60s",
    "seal_net_change_60s",
    "seal_net_change_accel_60s",
)

N_FEATURES = 59

#: bundle 内随权重一起放置的映射表文件名（部署自包含 + 加载期一致性校验）。
MAP_FILENAME = "feature_map.csv"


@dataclass(frozen=True)
class FeatureSpec:
    """一列特征：训练侧列名 = `.so` emit 的字段名。"""

    name: str

    @property
    def signal(self) -> str:
        return SIGNAL

    @property
    def row_keys(self) -> tuple[str, ...]:
        """`rows` 里的候选键（主键优先；`value` 兼容裸信号名）。"""
        keys = [f"{SIGNAL}.{self.name}"]
        if self.name == "value":
            keys.append(SIGNAL)
        return tuple(keys)

    @property
    def row_key(self) -> str:
        return self.row_keys[0]


#: 59 条规格，顺序即 pkl 特征顺序。
SPECS: tuple[FeatureSpec, ...] = tuple(FeatureSpec(name) for name in FEATURE_ORDER)

#: pkl 的特征名（位置对应 SPECS）。
FEATURE_NAMES: tuple[str, ...] = tuple(
    f"huaxin_v1_{index}" for index in range(len(SPECS))
)

#: 需要从 `rows` 读的键（含 `value` 的裸信号兼容键）。
SHM_ROW_KEYS: tuple[str, ...] = tuple(
    key for spec in SPECS for key in spec.row_keys
)


def load_bundle_map(path: str | Path) -> tuple[tuple[str, str], ...]:
    """读 bundle 里的映射 CSV → ``((signal, field), ...)``（行序即列序）。

    只认 ``信号名`` / ``对应因子名称`` 两列，其余列忽略；与 :data:`SPECS`
    逐行比对可发现“权重换了、映射表没同步”这类部署事故。
    """
    text_path = Path(path)
    with text_path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            raise ValueError(f"{text_path} 没有表头")
        missing = [
            col for col in ("信号名", "对应因子名称") if col not in reader.fieldnames
        ]
        if missing:
            raise ValueError(f"{text_path} 缺少列 {missing}")
        return tuple(
            (str(row["信号名"]).strip(), str(row["对应因子名称"]).strip())
            for row in reader
            if row.get("信号名") and row.get("对应因子名称")
        )


def _validate() -> None:
    if len(SPECS) != N_FEATURES:
        raise AssertionError(f"列数不符：得到 {len(SPECS)}，应为 {N_FEATURES}")
    if len(set(FEATURE_ORDER)) != len(FEATURE_ORDER):
        duplicated = sorted({n for n in FEATURE_ORDER if FEATURE_ORDER.count(n) > 1})
        raise AssertionError(f"列名重复：{duplicated}")
    if tuple(spec.name for spec in SPECS) != FEATURE_ORDER:
        raise AssertionError("SPECS 顺序必须等于 FEATURE_ORDER（训练 CSV 列序）")


_validate()
