"""涨停预测 —— 数据预处理（训练与推理共用的单一实现）。

推理侧（打包进发布件）：
    factors_df (原始因子表 schema)  --build_inference_features-->  (date/symbol + 77 特征)

训练侧（原 `src/experiments/limit_up_new` 复用）：
    factors + labels --build_dataset--> 清洗 + 交叉特征后的样本表

设计要点：
* 12 个交叉特征的定义只此一处（`CROSS_FEATURE_SPECS` / `add_cross_features`），
  训练与推理共用，避免口径漂移；
* 预处理是**无状态**的逐行变换（无跨行统计、无拟合参数），因此可直接打包；
* 推理时不主动剔除缺失行，而是交给上层标记/跳过（见 `missing_feature_mask`）。
"""

from __future__ import annotations

import argparse
import json
import os
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

# 因子表中每行的关联键
FACTOR_KEY_DATE = "date"
FACTOR_KEY_SYMBOL = "symbol"
# 标签表中的关联键
LABEL_KEY_DATE = "date"
LABEL_KEY_CODE = "stock_code"

# 两个预测目标
TARGET_CLF = "is_limit_close"
TARGET_REG = "next_open_to_limit_ratio"
LABEL_COLS = [TARGET_CLF, TARGET_REG]

# 8 个因子各自的事件时间戳列，信息已由 limit_up_time.seconds_from_open /
# limit_up_time.limit_up_time 覆盖，建模前丢弃。
TS_EVENT_SUFFIX = ".ts_event"

# `limit_up_amount.amount` 口径为万元，其余因子金额口径为元。
WAN_TO_YUAN = 1e4

# 输出里用于回填的标识列
ID_COLS = [FACTOR_KEY_DATE, FACTOR_KEY_SYMBOL]


# --------------------------------------------------------------------------- #
# 读取
# --------------------------------------------------------------------------- #
def _find_file(data_dir: str, prefix: str) -> str:
    names = sorted(n for n in os.listdir(data_dir)
                   if n.startswith(prefix) and n.endswith(".csv"))
    if not names:
        raise FileNotFoundError("在 %s 下找不到以 %s 开头的 csv" % (data_dir, prefix))
    if len(names) > 1:
        raise RuntimeError("在 %s 下找到多个候选文件：%s" % (data_dir, names))
    return os.path.join(data_dir, names[0])


def load_raw(data_dir: str) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """读取因子表与标签表（ts_event 列按字符串读入，避免混合类型告警）。"""
    factors = pd.read_csv(_find_file(data_dir, "factors_"), low_memory=False)
    labels = pd.read_csv(_find_file(data_dir, "limit_up_labels_"), low_memory=False)
    return factors, labels


def load_factors(path: str) -> pd.DataFrame:
    """读取原始因子表：可以是具体 csv 路径，也可以是含 factors_*.csv 的目录。"""
    if os.path.isdir(path):
        path = _find_file(path, "factors_")
    return pd.read_csv(path, low_memory=False)


# --------------------------------------------------------------------------- #
# 关联（训练用）
# --------------------------------------------------------------------------- #
def make_join_key(date: pd.Series, symbol: pd.Series) -> pd.Series:
    """统一关联键：日期 + 6 位代码（因子表小写 / 标签表大写，统一大写）。"""
    return date.astype(str) + "_" + symbol.astype(str).str.upper()


def merge_factors_labels(factors: pd.DataFrame, labels: pd.DataFrame) -> pd.DataFrame:
    """按 (date, stock_code) 内连接，返回带 `symbol` / 标签列的样本表。"""
    f = factors.copy()
    l = labels.copy()
    f["_key"] = make_join_key(f[FACTOR_KEY_DATE], f[FACTOR_KEY_SYMBOL])
    l["_key"] = make_join_key(l[LABEL_KEY_DATE], l[LABEL_KEY_CODE])
    if f["_key"].duplicated().any():
        raise RuntimeError("因子表存在重复 (date, symbol) 键")
    if l["_key"].duplicated().any():
        raise RuntimeError("标签表存在重复 (date, stock_code) 键")
    merged = f.merge(l, on="_key", how="inner", suffixes=("", "_label"))
    merged["date"] = merged[FACTOR_KEY_DATE].astype(int)
    merged["symbol"] = merged[FACTOR_KEY_SYMBOL].astype(str).str.upper()
    merged = merged.drop(columns=["_key", LABEL_KEY_DATE + "_label", LABEL_KEY_CODE],
                         errors="ignore")
    return merged


# --------------------------------------------------------------------------- #
# 特征列与交叉特征（训练/推理共用）
# --------------------------------------------------------------------------- #
def numeric_feature_columns(df: pd.DataFrame) -> List[str]:
    """全部数值因子列（排除键列与标签列）。"""
    drop = {"date", "symbol"} | set(LABEL_COLS)
    return [c for c in df.columns if c not in drop and not c.endswith(TS_EVENT_SUFFIX)]


def _safe_div(numerator: pd.Series, denominator: pd.Series) -> pd.Series:
    """安全除法：分母为 0（或非有限）时取 0，避免 inf/NaN 污染特征。"""
    num = pd.to_numeric(numerator, errors="coerce").astype(float)
    den = pd.to_numeric(denominator, errors="coerce").astype(float)
    out = pd.Series(0.0, index=num.index)
    ok = den.notna() & (den != 0)
    out.loc[ok] = num.loc[ok] / den.loc[ok]
    return out.replace([np.inf, -np.inf], 0.0).fillna(0.0)


def add_cross_features(df: pd.DataFrame) -> pd.DataFrame:
    """依据 `因子说明.md` 口径构造 12 个语义化交叉特征（逐行变换，无跨行统计）。"""
    d = df
    amount_yuan = d["limit_up_amount.amount"] * WAN_TO_YUAN          # 万元 -> 元
    cancel_amount = d["limit_up_cancel.cancel_amount"]
    matched = d["auction_metrics_0920.matched_amount"]
    unmatched = d["auction_metrics_0920.unmatched_amount"]
    tw_buy = d["tw_active_order_flow_decay10m.tw_buy"]
    tw_sell = d["tw_active_order_flow_decay10m.tw_sell"]
    order_imb = d["limit_up_strength.order_imbalance"]
    active_imb = d["limit_up_strength.active_imbalance"]

    out = df.copy()
    out["x_cancel_to_turnover"] = _safe_div(cancel_amount, amount_yuan)
    out["x_big_cancel_share"] = _safe_div(d["limit_up_cancel.big_cancel_amount"], cancel_amount)
    out["x_sell_big_cancel_share"] = _safe_div(
        d["limit_up_cancel.sell_big_cancel_amount"], cancel_amount)
    out["x_cancel_concentration"] = _safe_div(
        d["limit_up_cancel.max_1min_cancel_amount"], cancel_amount)
    out["x_auction_matched_share"] = _safe_div(matched, matched + unmatched.abs())
    out["x_auction_net_imb"] = _safe_div(unmatched, matched)
    out["x_tw_buy_share"] = _safe_div(tw_buy, tw_buy + tw_sell)
    out["x_tw_net_share"] = _safe_div(
        d["tw_active_order_flow_decay10m.value"], tw_buy + tw_sell)
    out["x_order_active_resonance"] = order_imb * active_imb
    out["x_imbalance_spread"] = order_imb - active_imb
    out["x_turnover_to_auction"] = _safe_div(amount_yuan, matched)
    out["x_auction_value_x_imb"] = d["auction_metrics_0920.value"] * order_imb
    return out


# (特征名, 公式, 语义) —— 与 `fast_test_20261007.md` 第四节口径一致
CROSS_FEATURE_SPECS = [
    ("x_cancel_to_turnover", "cancel_amount / (amount×1e4)", "撤单金额占涨停时累计成交额比例"),
    ("x_big_cancel_share", "big_cancel_amount / cancel_amount", "大额撤单占比"),
    ("x_sell_big_cancel_share", "sell_big_cancel_amount / cancel_amount", "卖出大额撤单占比"),
    ("x_cancel_concentration", "max_1min_cancel_amount / cancel_amount", "撤单集中度"),
    ("x_auction_matched_share", "matched / (matched + |unmatched|)", "竞价虚拟匹配占比"),
    ("x_auction_net_imb", "unmatched_amount / matched_amount", "竞价供需失衡度（有符号）"),
    ("x_tw_buy_share", "tw_buy / (tw_buy + tw_sell)", "竞价主动买委托占比"),
    ("x_tw_net_share", "tw.value / (tw_buy + tw_sell)", "竞价委托净额占比（有符号）"),
    ("x_order_active_resonance", "order_imbalance × active_imbalance", "委托/主动强弱共振"),
    ("x_imbalance_spread", "order_imbalance − active_imbalance", "委托与主动强弱背离"),
    ("x_turnover_to_auction", "amount×1e4 / matched_amount", "涨停成交额相对竞价匹配量（放量倍数）"),
    ("x_auction_value_x_imb", "auction.value × order_imbalance", "竞价涨幅 × 委托强弱"),
]

CROSS_FEATURE_NAMES = [name for name, _, _ in CROSS_FEATURE_SPECS]

# 构造交叉特征所需的最小原始列集合
CROSS_INPUT_COLUMNS = [
    "limit_up_amount.amount",
    "limit_up_cancel.cancel_amount",
    "limit_up_cancel.big_cancel_amount",
    "limit_up_cancel.sell_big_cancel_amount",
    "limit_up_cancel.max_1min_cancel_amount",
    "auction_metrics_0920.matched_amount",
    "auction_metrics_0920.unmatched_amount",
    "auction_metrics_0920.value",
    "tw_active_order_flow_decay10m.tw_buy",
    "tw_active_order_flow_decay10m.tw_sell",
    "tw_active_order_flow_decay10m.value",
    "limit_up_strength.order_imbalance",
    "limit_up_strength.active_imbalance",
]


# --------------------------------------------------------------------------- #
# 训练侧管道
# --------------------------------------------------------------------------- #
def drop_incomplete(df: pd.DataFrame, feat_cols: List[str]) -> Tuple[pd.DataFrame, Dict[str, int]]:
    """剔除"无法因子"的记录：任一数值特征列为 NaN 即不完整。"""
    nan_mask = df[feat_cols].isna()
    any_nan = nan_mask.any(axis=1)
    all_nan = nan_mask.all(axis=1)

    groups: Dict[str, List[str]] = {}
    for c in feat_cols:
        groups.setdefault(c.split(".")[0], []).append(c)
    missing_by_factor = {g: int(df[cols].isna().all(axis=1).sum()) for g, cols in groups.items()}

    stats = {
        "rows_raw": int(len(df)),
        "rows_all_nan": int(all_nan.sum()),
        "rows_partial_nan": int((any_nan & ~all_nan).sum()),
        "rows_dropped": int(any_nan.sum()),
        "rows_kept": int((~any_nan).sum()),
        "all_nan_rows_by_factor": missing_by_factor,
    }
    return df.loc[~any_nan].reset_index(drop=True), stats


def build_dataset(data_dir: str, add_cross: bool = True) -> Tuple[pd.DataFrame, List[str], Dict]:
    """完整训练预处理管道：加载 -> 关联 -> 剔除无效记录 -> 特征交叉。"""
    factors, labels = load_raw(data_dir)
    merged = merge_factors_labels(factors, labels)

    base_cols = numeric_feature_columns(merged)
    cleaned, stats = drop_incomplete(merged, base_cols)

    ts_cols = [c for c in cleaned.columns if c.endswith(TS_EVENT_SUFFIX)]
    cleaned = cleaned.drop(columns=ts_cols)

    if add_cross:
        cleaned = add_cross_features(cleaned)

    feature_cols = [c for c in cleaned.columns
                    if c not in {"date", "symbol"} and c not in LABEL_COLS]

    stats.update({
        "rows_merged": int(len(merged)),
        "n_base_features": len(base_cols),
        "n_cross_features": len(CROSS_FEATURE_NAMES) if add_cross else 0,
        "n_features": len(feature_cols),
        "ts_event_cols_dropped": len(ts_cols),
        "n_trade_days": int(cleaned["date"].nunique()),
        "date_min": int(cleaned["date"].min()),
        "date_max": int(cleaned["date"].max()),
        "cross_feature_names": CROSS_FEATURE_NAMES if add_cross else [],
    })
    cleaned = cleaned.sort_values(["date", "symbol"]).reset_index(drop=True)
    return cleaned, feature_cols, stats


# --------------------------------------------------------------------------- #
# 推理侧管道
# --------------------------------------------------------------------------- #
def build_inference_features(factors: pd.DataFrame) -> Tuple[pd.DataFrame, Optional[pd.DataFrame]]:
    """把原始因子表转成建模特征（不做缺失剔除）。

    返回 `(features_df, ids_df)`：
    * `features_df`：含全部数值因子列 + 12 个交叉特征（ts_event 已丢弃）；
    * `ids_df`：若输入含 date/symbol 则返回其 `date`/`symbol` 列，否则 None。
    """
    d = factors.copy()

    missing_raw = [c for c in CROSS_INPUT_COLUMNS if c not in d.columns]
    if missing_raw:
        raise ValueError(
            "原始因子表缺少构造交叉特征所需的列：%s" % missing_raw)

    ts_cols = [c for c in d.columns if c.endswith(TS_EVENT_SUFFIX)]
    d = d.drop(columns=ts_cols)

    if FACTOR_KEY_SYMBOL in d.columns:
        d[FACTOR_KEY_SYMBOL] = d[FACTOR_KEY_SYMBOL].astype(str).str.upper()

    d = add_cross_features(d)

    ids = None
    if all(c in d.columns for c in ID_COLS):
        ids = d[ID_COLS].reset_index(drop=True)
    return d, ids


def missing_feature_mask(df: pd.DataFrame, feature_names: List[str]) -> Optional[pd.DataFrame]:
    """返回缺失（任一特征为 NaN）的掩码 Series；feature_names 必须都在 df 中。"""
    missing_cols = [c for c in feature_names if c not in df.columns]
    if missing_cols:
        raise ValueError("输入缺少特征列：%s" % missing_cols[:10])
    return df[feature_names].isna().any(axis=1)


def main() -> None:
    here = os.path.dirname(os.path.abspath(__file__))
    default_data = os.path.abspath(os.path.join(here, "..", "..", "limit_up_train"))
    p = argparse.ArgumentParser(description="涨停样本因子数据预处理")
    p.add_argument("--data-dir", default=default_data,
                   help="含 factors_*.csv 与 limit_up_labels_*.csv 的目录")
    p.add_argument("--out", default=None, help="可选：把预处理后的样本表写出为 csv")
    args = p.parse_args()

    df, feature_cols, stats = build_dataset(args.data_dir)
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    print("dataset shape:", df.shape, "n_features:", len(feature_cols))
    if args.out:
        df.to_csv(args.out, index=False)
        print("written:", args.out)


if __name__ == "__main__":
    main()
