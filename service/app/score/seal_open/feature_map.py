"""12 列模型输入（``pkl/seal_open.pkl``）的**唯一事实来源**。

数据来源：``score_so/1204/seal_open.so``（信号名 ``limitup_seal_break_feats``，
一支 `.so` 的 12 个输出值）。数组顺序 = 训练 CSV 列序 = 模型输入顺序；
索引 i → ``huaxin_v1_i``。

**为什么必须照这个顺序**：booster 的 ``feature_names=None``，推理端只按位置取列，
自己按名字排序就等于把 12 维打乱。顺序来自训练侧（2026-12-09 换版权重），
改顺序必须同步换权重 / bundle 内的 ``feature_map.csv``，测试逐行比对。

**字段名与共享内存键**：``_group_by_symbol`` 把每条 SignalData 展开成
``{signal}.{field}``，所以第 i 列的取值键是
``limitup_seal_break_feats.<field>``。多数列的 ``field`` 就是列名，但第 9 列
``f_seal_amt`` 是信号的**主值**——``SignalData::scalar`` 把键固定写成 ``value``，
所以它的取值键是 ``limitup_seal_break_feats.value``（``_group_by_symbol`` 还会额外
落一个裸 ``limitup_seal_break_feats`` 别名）。见 :data:`FIELD_OVERRIDES`。

**缺失语义**：取不到一律 NaN，不填 0 —— XGBoost 原生吃 NaN。
"""
from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path

#: 产出这 12 个值的信号名（`.so` 的 `Signal::name()`）。
SIGNAL = "limitup_seal_break_feats"

#: 列名 → `.so` 共享内存字段名（只列**不一致**的；其余列名即字段名）。
#:
#: ``f_seal_amt`` 是 `SignalData::scalar` 的主值（key 恒为 ``value``），
#: 所以 shm 里没有 ``limitup_seal_break_feats.f_seal_amt`` 这个键。
FIELD_OVERRIDES: dict[str, str] = {
    "f_seal_amt": "value",
}

#: 12 列的**模型输入顺序**（训练 CSV 列序 = 权重列序）。
#:
#: 2026-12-09 换版：模型由 30 特征换成 12 特征，因子信号也从
#: ``limitup_break_feats`` 换成 ``limitup_seal_break_feats``。
#: 改这里必须同步换权重与 bundle 内 ``feature_map.csv``（加载期逐行校验会报错）。
FEATURE_ORDER: tuple[str, ...] = (
    "f_trade_amt_60s_ratio_seal_log",
    "f_trade_amt_300s_ratio_seal_log",
    "f_seal_amt_log",
    "f_seal_max_since_touch_ratio",
    "f_cum_trade_amt_ratio_seal",
    "f_bid_concentration",
    "f_ord_buy_cancel_ratio",
    "f_ask_present",
    "f_since_open_min",
    "f_seal_amt",
    "f_pre_amt",
    "f_vol_60s",
)

N_FEATURES = 12

#: bundle 内随权重一起放置的映射表文件名（部署自包含 + 加载期一致性校验）。
MAP_FILENAME = "feature_map.csv"

#: bundle 映射表的列名（`序号` 只做人读，未参与校验）。
MAP_COL_INDEX = "序号"
MAP_COL_MODEL = "模型列名"
MAP_COL_FIELD = "对应因子名称"
MAP_COL_SIGNAL = "信号名"


@dataclass(frozen=True)
class FeatureSpec:
    """一列特征：训练侧列名 ``name`` + `.so` 里的共享内存字段 ``field``。"""

    name: str

    @property
    def signal(self) -> str:
        return SIGNAL

    @property
    def field(self) -> str:
        """共享内存里的字段名（主值列是 ``value``，其余 = 列名）。"""
        return FIELD_OVERRIDES.get(self.name, self.name)

    @property
    def row_keys(self) -> tuple[str, ...]:
        """`rows` 里的候选键（主键优先；主值列额外兼容裸信号名）。"""
        keys = [f"{SIGNAL}.{self.field}"]
        if self.field == "value":
            keys.append(SIGNAL)
        return tuple(keys)

    @property
    def row_key(self) -> str:
        return self.row_keys[0]


#: 12 条规格，顺序即 pkl 特征顺序。
SPECS: tuple[FeatureSpec, ...] = tuple(FeatureSpec(name) for name in FEATURE_ORDER)

#: pkl 的特征名（位置对应 SPECS）。
FEATURE_NAMES: tuple[str, ...] = tuple(
    f"huaxin_v1_{index}" for index in range(len(SPECS))
)

#: 需要从 `rows` 读的键（本模型全部是 `signal.field` 具名键）。
SHM_ROW_KEYS: tuple[str, ...] = tuple(
    key for spec in SPECS for key in spec.row_keys
)


def load_bundle_map(path: str | Path) -> tuple[tuple[str, str], ...]:
    """读 bundle 里的映射 CSV → ``((信号名, 字段名), ...)``（行序即列序）。

    「对应因子名称」记的是 `.so` 的共享内存字段（主值列写 ``value``），
    「模型列名」记训练列名（如 ``f_seal_amt``）；后者可选，存在时逐行对照
    :data:`FEATURE_ORDER`，防“权重换了、映射表没同步”。

    其它列忽略；返回空行/缺信号的行走不到（部署事故当场报错更省事）。
    """
    text_path = Path(path)
    with text_path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            raise ValueError(f"{text_path} 没有表头")
        missing = [
            col
            for col in (MAP_COL_SIGNAL, MAP_COL_FIELD)
            if col not in reader.fieldnames
        ]
        if missing:
            raise ValueError(f"{text_path} 缺少列 {missing}")
        records = [
            row
            for row in reader
            if row.get(MAP_COL_SIGNAL) and row.get(MAP_COL_FIELD)
        ]
        rows = [
            (str(row[MAP_COL_SIGNAL]).strip(), str(row[MAP_COL_FIELD]).strip())
            for row in records
        ]
        if MAP_COL_MODEL in reader.fieldnames:
            names = tuple(str(row[MAP_COL_MODEL]).strip() for row in records)
            if names != FEATURE_ORDER:
                mismatch = next(
                    (
                        index
                        for index, (got, want) in enumerate(
                            zip(names, FEATURE_ORDER)
                        )
                        if got != want
                    ),
                    min(len(names), len(FEATURE_ORDER)),
                )
                got = names[mismatch] if mismatch < len(names) else None
                want = (
                    FEATURE_ORDER[mismatch]
                    if mismatch < len(FEATURE_ORDER)
                    else None
                )
                raise ValueError(
                    f"{text_path} 的「{MAP_COL_MODEL}」与代码规格不一致"
                    f"（行数 {len(names)} vs {len(FEATURE_ORDER)}，"
                    f"首个差异在第 {mismatch + 1} 行：{got} != {want}）"
                )
        return tuple(rows)


def _validate() -> None:
    if len(SPECS) != N_FEATURES:
        raise AssertionError(f"列数不符：得到 {len(SPECS)}，应为 {N_FEATURES}")
    if len(set(FEATURE_ORDER)) != len(FEATURE_ORDER):
        duplicated = sorted({n for n in FEATURE_ORDER if FEATURE_ORDER.count(n) > 1})
        raise AssertionError(f"列名重复：{duplicated}")
    if tuple(spec.name for spec in SPECS) != FEATURE_ORDER:
        raise AssertionError("SPECS 顺序必须等于 FEATURE_ORDER（训练 CSV 列序）")
    if set(FIELD_OVERRIDES) - set(FEATURE_ORDER):
        raise AssertionError(
            f"FIELD_OVERRIDES 有未知列：{sorted(set(FIELD_OVERRIDES) - set(FEATURE_ORDER))}"
        )


_validate()
