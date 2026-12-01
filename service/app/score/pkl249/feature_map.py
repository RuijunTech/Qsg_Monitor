"""249 列模型输入的**唯一事实来源**：`(signal, field)` → 训练列位次。

数据来源：`score_so/1130/model_param_factor_map.csv`（11 支 `.so`、249 个因子），
行序就是训练 CSV 的列序，也就是 `limit_up_b0_clf.pkl`（`num_feature=249`）的输入
顺序。索引 i → `huaxin_v1_i`。

**为什么必须照 CSV 行序**：booster 的 `feature_names=None`，推理端只按位置取列；
自己按名字排序就等于把 249 维打乱。改顺序必须同时改本文件与
`score_so/1130/model_param_factor_map.csv`，测试逐行比对。

**与 84 列模型（`app.score.pkl84`）的区别**：

- 249 列**全部来自共享内存**（11 支 `.so`），没有日线 Python 因子、没有除数列、
  没有截面缩尾 —— `_clip1` 之类的截断在 `.so` 内部已做。
- 列名 = `.so` 实际 emit 的字段名（`信号名` + `对应因子名称`），
  与 `_group_by_symbol` 生成的 `{signal}.{field}` 一一对应。
- 仓库里 249 列的字段总计：snap_large_orders=10, uz_features=25, snap_bid_total_diff=4, snap_depth_book=43, snap_px_location_speed=4, snap_px_up_share=12, snap_ma_momentum=67, snap_volatility=65, vwap_family=5, touch_price_baseline=4, trd_prev_bar_agg=10

**字段顺序与信号分发**：同一支 `.so` 的字段在 CSV 里连续出现（已验证），
所以 `SIGNAL_FIELDS` 的插入顺序 = 信号在模型输入里的先后顺序。
"""
from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path

#: 11 支 `.so` 的信号名 → emit 的字段名（顺序 = CSV 行序）。
SIGNAL_FIELDS: dict[str, tuple[str, ...]] = {
    "snap_large_orders": (
        "x_count_large_ratio_w300s",
        "x_amount_large_ratio_w300s",
        "cxl_amount_large_w300s_buy",
        "cxl_count_large_w300s_buy",
        "cxl_amount_large_w300s_sell",
        "cxl_count_large_w300s_sell",
        "ord_amount_large_w300s_buy",
        "ord_count_large_w300s_buy",
        "ord_amount_large_w300s_sell",
        "ord_count_large_w300s_sell",
    ),
    "uz_features": (
        "uz_z_900s",
        "uz_z_300s",
        "uz_z_60s",
        "uz_potq_daily_vwap",
        "uz_potq_vwap300",
        "uz_potq_vwap60",
        "uz_potq_mid",
        "uz_potq_last",
        "uz_pot_daily_vwap",
        "uz_pot_vwap300",
        "uz_pot_vwap60",
        "uz_pot_mid",
        "uz_pot_last",
        "uz_zone_per_tick",
        "uz_alpha_spread",
        "uz_roll_spread_ticks",
        "uz_pi0",
        "uz_mid_gap_ticks",
        "uz_spread_ticks",
        "uz_hq_300s",
        "uz_hq_60s",
        "uz_hq",
        "uz_h_300s",
        "uz_h_60s",
        "uz_h",
    ),
    "snap_bid_total_diff": (
        "snap_depth_bid_total_diff_w60s",
        "snap_depth_bid_total_diff_w30s",
        "snap_depth_bid_total_diff_w15s",
        "snap_depth_bid_total_diff_w9s",
    ),
    "snap_depth_book": (
        "snap_bid1_px_ret_w180s",
        "snap_bid1_px_ret_w60s",
        "snap_bid1_px_ret_w15s",
        "snap_depth_net_total_abs_ratio_w3600s_clip1",
        "snap_depth_bid_total_ratio_w3600s_clip1",
        "snap_depth_bid_ask_imb_mean_w3600s",
        "snap_depth_net_total_abs_ratio_w1800s_clip1",
        "snap_depth_bid_total_ratio_w1800s_clip1",
        "snap_depth_bid_ask_imb_mean_w1800s",
        "snap_depth_net_total_abs_ratio_w1200s_clip1",
        "snap_depth_bid_total_ratio_w1200s_clip1",
        "snap_depth_bid_ask_imb_mean_w1200s",
        "snap_depth_net_total_abs_ratio_w600s_clip1",
        "snap_depth_bid_total_ratio_w600s_clip1",
        "snap_depth_bid_ask_imb_mean_w600s",
        "snap_depth_net_total_abs_ratio_w300s_clip1",
        "snap_depth_bid_total_ratio_w300s_clip1",
        "snap_depth_bid_ask_imb_mean_w300s",
        "snap_depth_net_total_abs_ratio_w165s_clip1",
        "snap_depth_bid_total_ratio_w165s_clip1",
        "snap_depth_bid_ask_imb_mean_w165s",
        "snap_depth_net_total_abs_ratio_w120s_clip1",
        "snap_depth_bid_total_ratio_w120s_clip1",
        "snap_depth_bid_ask_imb_mean_w120s",
        "snap_depth_net_total_abs_ratio_w90s_clip1",
        "snap_depth_bid_total_ratio_w90s_clip1",
        "snap_depth_bid_ask_imb_mean_w90s",
        "snap_depth_net_total_abs_ratio_w60s_clip1",
        "snap_depth_bid_total_ratio_w60s_clip1",
        "snap_depth_bid_ask_imb_mean_w60s",
        "snap_depth_net_total_abs_ratio_w30s_clip1",
        "snap_depth_bid_total_ratio_w30s_clip1",
        "snap_depth_bid_ask_imb_mean_w30s",
        "snap_depth_net_total_abs_ratio_w15s_clip1",
        "snap_depth_bid_total_ratio_w15s_clip1",
        "snap_depth_bid_ask_imb_mean_w15s",
        "snap_depth_net_total_abs_ratio_w9s_clip1",
        "snap_depth_bid_total_ratio_w9s_clip1",
        "snap_depth_bid_ask_imb_mean_w9s",
        "snap_depth_net_total_abs_ratio_w3s_clip1",
        "snap_depth_bid_total_ratio_w3s_clip1",
        "snap_depth_bid_ask_imb_mean_w3s",
        "snap_depth_bid_last_at_t0_l1",
    ),
    "snap_px_location_speed": (
        "snap_run_px_max_ret_w120s",
        "snap_px_ret_from_min_w3600s",
        "snap_px_ret_from_min_w1800s",
        "snap_px_ret_from_min_since_open",
    ),
    "snap_px_up_share": (
        "snap_px_up_share_60s_70bars",
        "snap_px_up_share_60s_30bars",
        "snap_px_up_share_60s_10bars",
        "snap_px_up_share_30s_70bars",
        "snap_px_up_share_30s_30bars",
        "snap_px_up_share_30s_10bars",
        "snap_px_up_share_15s_70bars",
        "snap_px_up_share_15s_30bars",
        "snap_px_up_share_15s_10bars",
        "snap_px_up_share_3s_70bars",
        "snap_px_up_share_3s_30bars",
        "snap_px_up_share_3s_10bars",
    ),
    "snap_ma_momentum": (
        "snap_px_ema_minus_ma_w300s",
        "snap_px_mean_since_open",
        "snap_px_ret_lag_w3600s",
        "snap_px_ema_w3600s",
        "snap_px_mean_w3600s",
        "snap_px_dev_ma_abs_w3600s",
        "snap_px_dev_ma_rel_w3600s",
        "snap_px_ret_lag_w1800s",
        "snap_px_ema_w1800s",
        "snap_px_mean_w1800s",
        "snap_px_dev_ma_abs_w1800s",
        "snap_px_dev_ma_rel_w1800s",
        "snap_px_ret_lag_w1200s",
        "snap_px_ema_w1200s",
        "snap_px_mean_w1200s",
        "snap_px_dev_ma_abs_w1200s",
        "snap_px_dev_ma_rel_w1200s",
        "snap_px_ret_lag_w600s",
        "snap_px_ema_w600s",
        "snap_px_mean_w600s",
        "snap_px_dev_ma_abs_w600s",
        "snap_px_dev_ma_rel_w600s",
        "snap_px_ret_lag_w300s",
        "snap_px_ema_w300s",
        "snap_px_mean_w300s",
        "snap_px_dev_ma_abs_w300s",
        "snap_px_dev_ma_rel_w300s",
        "snap_px_ret_lag_w165s",
        "snap_px_ema_w165s",
        "snap_px_mean_w165s",
        "snap_px_dev_ma_abs_w165s",
        "snap_px_dev_ma_rel_w165s",
        "snap_px_ret_lag_w120s",
        "snap_px_ema_w120s",
        "snap_px_mean_w120s",
        "snap_px_dev_ma_abs_w120s",
        "snap_px_dev_ma_rel_w120s",
        "snap_px_ret_lag_w90s",
        "snap_px_ema_w90s",
        "snap_px_mean_w90s",
        "snap_px_dev_ma_abs_w90s",
        "snap_px_dev_ma_rel_w90s",
        "snap_px_ret_lag_w60s",
        "snap_px_ema_w60s",
        "snap_px_mean_w60s",
        "snap_px_dev_ma_abs_w60s",
        "snap_px_dev_ma_rel_w60s",
        "snap_px_ret_lag_w30s",
        "snap_px_ema_w30s",
        "snap_px_mean_w30s",
        "snap_px_dev_ma_abs_w30s",
        "snap_px_dev_ma_rel_w30s",
        "snap_px_ret_lag_w15s",
        "snap_px_ema_w15s",
        "snap_px_mean_w15s",
        "snap_px_dev_ma_abs_w15s",
        "snap_px_dev_ma_rel_w15s",
        "snap_px_ret_lag_w9s",
        "snap_px_ema_w9s",
        "snap_px_mean_w9s",
        "snap_px_dev_ma_abs_w9s",
        "snap_px_dev_ma_rel_w9s",
        "snap_px_ret_lag_w3s",
        "snap_px_ema_w3s",
        "snap_px_mean_w3s",
        "snap_px_dev_ma_abs_w3s",
        "snap_px_dev_ma_rel_w3s",
    ),
    "snap_volatility": (
        "snap_px_natr_w1201bars",
        "trd_px_drawdown_w3600s",
        "trd_px_range_w3600s",
        "snap_px_drawdown_w3600s",
        "snap_px_range_w3600s",
        "snap_px_natr_w601bars",
        "trd_px_drawdown_w1800s",
        "trd_px_range_w1800s",
        "snap_px_drawdown_w1800s",
        "snap_px_range_w1800s",
        "snap_px_natr_w401bars",
        "trd_px_drawdown_w1200s",
        "trd_px_range_w1200s",
        "snap_px_drawdown_w1200s",
        "snap_px_range_w1200s",
        "snap_px_natr_w201bars",
        "trd_px_drawdown_w600s",
        "trd_px_range_w600s",
        "snap_px_drawdown_w600s",
        "snap_px_range_w600s",
        "snap_px_natr_w101bars",
        "trd_px_drawdown_w300s",
        "trd_px_range_w300s",
        "snap_px_drawdown_w300s",
        "snap_px_range_w300s",
        "snap_px_natr_w56bars",
        "trd_px_drawdown_w165s",
        "trd_px_range_w165s",
        "snap_px_drawdown_w165s",
        "snap_px_range_w165s",
        "snap_px_natr_w41bars",
        "trd_px_drawdown_w120s",
        "trd_px_range_w120s",
        "snap_px_drawdown_w120s",
        "snap_px_range_w120s",
        "snap_px_natr_w31bars",
        "trd_px_drawdown_w90s",
        "trd_px_range_w90s",
        "snap_px_drawdown_w90s",
        "snap_px_range_w90s",
        "snap_px_natr_w21bars",
        "trd_px_drawdown_w60s",
        "trd_px_range_w60s",
        "snap_px_drawdown_w60s",
        "snap_px_range_w60s",
        "snap_px_natr_w11bars",
        "trd_px_drawdown_w30s",
        "trd_px_range_w30s",
        "snap_px_drawdown_w30s",
        "snap_px_range_w30s",
        "snap_px_natr_w6bars",
        "trd_px_drawdown_w15s",
        "trd_px_range_w15s",
        "snap_px_drawdown_w15s",
        "snap_px_range_w15s",
        "snap_px_natr_w4bars",
        "trd_px_drawdown_w9s",
        "trd_px_range_w9s",
        "snap_px_drawdown_w9s",
        "snap_px_range_w9s",
        "snap_px_natr_w2bars",
        "trd_px_drawdown_w3s",
        "trd_px_range_w3s",
        "snap_px_drawdown_w3s",
        "snap_px_range_w3s",
    ),
    "vwap_family": (
        "snap_px_n_above_run_vwap_share_since_open",
        "snap_px_n_above_run_vwap_count_since_open",
        "x_px_over_vwap_at_t0",
        "x_px_dev_vwap_at_t0",
        "snap_vwap_last_at_t0",
    ),
    "touch_price_baseline": (
        "t0_at_t0",
        "limit_px_recorded",
        "trd_px_min_bar3s",
        "trd_px_max_bar3s",
    ),
    "trd_prev_bar_agg": (
        "trd_volume_share_prev_bar_sell",
        "trd_volume_share_prev_bar_buy",
        "trd_turnover_share_prev_bar_sell",
        "trd_turnover_share_prev_bar_buy",
        "trd_volume_sum_prev_bar_sell",
        "trd_volume_sum_prev_bar_buy",
        "trd_turnover_sum_prev_bar_sell",
        "trd_turnover_sum_prev_bar_buy",
        "trd_volume_sum_prev_bar",
        "trd_turnover_sum_prev_bar",
    ),
}

#: 249 列的**训练 CSV 列序**（`huaxin_v1_0..248` 的位次）。顺序不做任何排序。
FEATURE_ORDER: tuple[str, ...] = (
    "x_count_large_ratio_w300s",
    "x_amount_large_ratio_w300s",
    "cxl_amount_large_w300s_buy",
    "cxl_count_large_w300s_buy",
    "cxl_amount_large_w300s_sell",
    "cxl_count_large_w300s_sell",
    "ord_amount_large_w300s_buy",
    "ord_count_large_w300s_buy",
    "ord_amount_large_w300s_sell",
    "ord_count_large_w300s_sell",
    "uz_z_900s",
    "uz_z_300s",
    "uz_z_60s",
    "uz_potq_daily_vwap",
    "uz_potq_vwap300",
    "uz_potq_vwap60",
    "uz_potq_mid",
    "uz_potq_last",
    "uz_pot_daily_vwap",
    "uz_pot_vwap300",
    "uz_pot_vwap60",
    "uz_pot_mid",
    "uz_pot_last",
    "uz_zone_per_tick",
    "uz_alpha_spread",
    "uz_roll_spread_ticks",
    "uz_pi0",
    "uz_mid_gap_ticks",
    "uz_spread_ticks",
    "uz_hq_300s",
    "uz_hq_60s",
    "uz_hq",
    "uz_h_300s",
    "uz_h_60s",
    "uz_h",
    "snap_depth_bid_total_diff_w60s",
    "snap_depth_bid_total_diff_w30s",
    "snap_depth_bid_total_diff_w15s",
    "snap_depth_bid_total_diff_w9s",
    "snap_bid1_px_ret_w180s",
    "snap_bid1_px_ret_w60s",
    "snap_bid1_px_ret_w15s",
    "snap_depth_net_total_abs_ratio_w3600s_clip1",
    "snap_depth_bid_total_ratio_w3600s_clip1",
    "snap_depth_bid_ask_imb_mean_w3600s",
    "snap_depth_net_total_abs_ratio_w1800s_clip1",
    "snap_depth_bid_total_ratio_w1800s_clip1",
    "snap_depth_bid_ask_imb_mean_w1800s",
    "snap_depth_net_total_abs_ratio_w1200s_clip1",
    "snap_depth_bid_total_ratio_w1200s_clip1",
    "snap_depth_bid_ask_imb_mean_w1200s",
    "snap_depth_net_total_abs_ratio_w600s_clip1",
    "snap_depth_bid_total_ratio_w600s_clip1",
    "snap_depth_bid_ask_imb_mean_w600s",
    "snap_depth_net_total_abs_ratio_w300s_clip1",
    "snap_depth_bid_total_ratio_w300s_clip1",
    "snap_depth_bid_ask_imb_mean_w300s",
    "snap_depth_net_total_abs_ratio_w165s_clip1",
    "snap_depth_bid_total_ratio_w165s_clip1",
    "snap_depth_bid_ask_imb_mean_w165s",
    "snap_depth_net_total_abs_ratio_w120s_clip1",
    "snap_depth_bid_total_ratio_w120s_clip1",
    "snap_depth_bid_ask_imb_mean_w120s",
    "snap_depth_net_total_abs_ratio_w90s_clip1",
    "snap_depth_bid_total_ratio_w90s_clip1",
    "snap_depth_bid_ask_imb_mean_w90s",
    "snap_depth_net_total_abs_ratio_w60s_clip1",
    "snap_depth_bid_total_ratio_w60s_clip1",
    "snap_depth_bid_ask_imb_mean_w60s",
    "snap_depth_net_total_abs_ratio_w30s_clip1",
    "snap_depth_bid_total_ratio_w30s_clip1",
    "snap_depth_bid_ask_imb_mean_w30s",
    "snap_depth_net_total_abs_ratio_w15s_clip1",
    "snap_depth_bid_total_ratio_w15s_clip1",
    "snap_depth_bid_ask_imb_mean_w15s",
    "snap_depth_net_total_abs_ratio_w9s_clip1",
    "snap_depth_bid_total_ratio_w9s_clip1",
    "snap_depth_bid_ask_imb_mean_w9s",
    "snap_depth_net_total_abs_ratio_w3s_clip1",
    "snap_depth_bid_total_ratio_w3s_clip1",
    "snap_depth_bid_ask_imb_mean_w3s",
    "snap_depth_bid_last_at_t0_l1",
    "snap_run_px_max_ret_w120s",
    "snap_px_ret_from_min_w3600s",
    "snap_px_ret_from_min_w1800s",
    "snap_px_ret_from_min_since_open",
    "snap_px_up_share_60s_70bars",
    "snap_px_up_share_60s_30bars",
    "snap_px_up_share_60s_10bars",
    "snap_px_up_share_30s_70bars",
    "snap_px_up_share_30s_30bars",
    "snap_px_up_share_30s_10bars",
    "snap_px_up_share_15s_70bars",
    "snap_px_up_share_15s_30bars",
    "snap_px_up_share_15s_10bars",
    "snap_px_up_share_3s_70bars",
    "snap_px_up_share_3s_30bars",
    "snap_px_up_share_3s_10bars",
    "snap_px_ema_minus_ma_w300s",
    "snap_px_mean_since_open",
    "snap_px_ret_lag_w3600s",
    "snap_px_ema_w3600s",
    "snap_px_mean_w3600s",
    "snap_px_dev_ma_abs_w3600s",
    "snap_px_dev_ma_rel_w3600s",
    "snap_px_ret_lag_w1800s",
    "snap_px_ema_w1800s",
    "snap_px_mean_w1800s",
    "snap_px_dev_ma_abs_w1800s",
    "snap_px_dev_ma_rel_w1800s",
    "snap_px_ret_lag_w1200s",
    "snap_px_ema_w1200s",
    "snap_px_mean_w1200s",
    "snap_px_dev_ma_abs_w1200s",
    "snap_px_dev_ma_rel_w1200s",
    "snap_px_ret_lag_w600s",
    "snap_px_ema_w600s",
    "snap_px_mean_w600s",
    "snap_px_dev_ma_abs_w600s",
    "snap_px_dev_ma_rel_w600s",
    "snap_px_ret_lag_w300s",
    "snap_px_ema_w300s",
    "snap_px_mean_w300s",
    "snap_px_dev_ma_abs_w300s",
    "snap_px_dev_ma_rel_w300s",
    "snap_px_ret_lag_w165s",
    "snap_px_ema_w165s",
    "snap_px_mean_w165s",
    "snap_px_dev_ma_abs_w165s",
    "snap_px_dev_ma_rel_w165s",
    "snap_px_ret_lag_w120s",
    "snap_px_ema_w120s",
    "snap_px_mean_w120s",
    "snap_px_dev_ma_abs_w120s",
    "snap_px_dev_ma_rel_w120s",
    "snap_px_ret_lag_w90s",
    "snap_px_ema_w90s",
    "snap_px_mean_w90s",
    "snap_px_dev_ma_abs_w90s",
    "snap_px_dev_ma_rel_w90s",
    "snap_px_ret_lag_w60s",
    "snap_px_ema_w60s",
    "snap_px_mean_w60s",
    "snap_px_dev_ma_abs_w60s",
    "snap_px_dev_ma_rel_w60s",
    "snap_px_ret_lag_w30s",
    "snap_px_ema_w30s",
    "snap_px_mean_w30s",
    "snap_px_dev_ma_abs_w30s",
    "snap_px_dev_ma_rel_w30s",
    "snap_px_ret_lag_w15s",
    "snap_px_ema_w15s",
    "snap_px_mean_w15s",
    "snap_px_dev_ma_abs_w15s",
    "snap_px_dev_ma_rel_w15s",
    "snap_px_ret_lag_w9s",
    "snap_px_ema_w9s",
    "snap_px_mean_w9s",
    "snap_px_dev_ma_abs_w9s",
    "snap_px_dev_ma_rel_w9s",
    "snap_px_ret_lag_w3s",
    "snap_px_ema_w3s",
    "snap_px_mean_w3s",
    "snap_px_dev_ma_abs_w3s",
    "snap_px_dev_ma_rel_w3s",
    "snap_px_natr_w1201bars",
    "trd_px_drawdown_w3600s",
    "trd_px_range_w3600s",
    "snap_px_drawdown_w3600s",
    "snap_px_range_w3600s",
    "snap_px_natr_w601bars",
    "trd_px_drawdown_w1800s",
    "trd_px_range_w1800s",
    "snap_px_drawdown_w1800s",
    "snap_px_range_w1800s",
    "snap_px_natr_w401bars",
    "trd_px_drawdown_w1200s",
    "trd_px_range_w1200s",
    "snap_px_drawdown_w1200s",
    "snap_px_range_w1200s",
    "snap_px_natr_w201bars",
    "trd_px_drawdown_w600s",
    "trd_px_range_w600s",
    "snap_px_drawdown_w600s",
    "snap_px_range_w600s",
    "snap_px_natr_w101bars",
    "trd_px_drawdown_w300s",
    "trd_px_range_w300s",
    "snap_px_drawdown_w300s",
    "snap_px_range_w300s",
    "snap_px_natr_w56bars",
    "trd_px_drawdown_w165s",
    "trd_px_range_w165s",
    "snap_px_drawdown_w165s",
    "snap_px_range_w165s",
    "snap_px_natr_w41bars",
    "trd_px_drawdown_w120s",
    "trd_px_range_w120s",
    "snap_px_drawdown_w120s",
    "snap_px_range_w120s",
    "snap_px_natr_w31bars",
    "trd_px_drawdown_w90s",
    "trd_px_range_w90s",
    "snap_px_drawdown_w90s",
    "snap_px_range_w90s",
    "snap_px_natr_w21bars",
    "trd_px_drawdown_w60s",
    "trd_px_range_w60s",
    "snap_px_drawdown_w60s",
    "snap_px_range_w60s",
    "snap_px_natr_w11bars",
    "trd_px_drawdown_w30s",
    "trd_px_range_w30s",
    "snap_px_drawdown_w30s",
    "snap_px_range_w30s",
    "snap_px_natr_w6bars",
    "trd_px_drawdown_w15s",
    "trd_px_range_w15s",
    "snap_px_drawdown_w15s",
    "snap_px_range_w15s",
    "snap_px_natr_w4bars",
    "trd_px_drawdown_w9s",
    "trd_px_range_w9s",
    "snap_px_drawdown_w9s",
    "snap_px_range_w9s",
    "snap_px_natr_w2bars",
    "trd_px_drawdown_w3s",
    "trd_px_range_w3s",
    "snap_px_drawdown_w3s",
    "snap_px_range_w3s",
    "snap_px_n_above_run_vwap_share_since_open",
    "snap_px_n_above_run_vwap_count_since_open",
    "x_px_over_vwap_at_t0",
    "x_px_dev_vwap_at_t0",
    "snap_vwap_last_at_t0",
    "t0_at_t0",
    "limit_px_recorded",
    "trd_px_min_bar3s",
    "trd_px_max_bar3s",
    "trd_volume_share_prev_bar_sell",
    "trd_volume_share_prev_bar_buy",
    "trd_turnover_share_prev_bar_sell",
    "trd_turnover_share_prev_bar_buy",
    "trd_volume_sum_prev_bar_sell",
    "trd_volume_sum_prev_bar_buy",
    "trd_turnover_sum_prev_bar_sell",
    "trd_turnover_sum_prev_bar_buy",
    "trd_volume_sum_prev_bar",
    "trd_turnover_sum_prev_bar",
)

#: 信号名别名：契约名 → 同一逻辑在其它构建里的 `Signal::name()`。
#: 249 列这批 `.so` 实测信号名与 CSV 完全一致（`qsg-signal-live` 启动日志可核），
#: 因此这里留空；将来若某支 `.so` 改回旧名，在此登记即可，不用动列序。
SIGNAL_ALIASES: dict[str, tuple[str, ...]] = {}


@dataclass(frozen=True)
class FeatureSpec:
    """一列训练侧特征。"""

    name: str        # 训练侧列名（= `.so` emit 的字段名）
    signal: str      # shm：信号名（= `Signal::name()`）

    @property
    def field(self) -> str:
        return self.name

    @property
    def row_key(self) -> str:
        """`rows` 里的主键（`pipeline._group_by_symbol` 生成 `signal.field`）。"""
        return f"{self.signal}.{self.name}"

    @property
    def row_keys(self) -> tuple[str, ...]:
        """候选键：主键优先，别名次之。"""
        keys = [self.row_key]
        for alias in SIGNAL_ALIASES.get(self.signal, ()):
            keys.append(f"{alias}.{self.name}")
        return tuple(keys)


def build_specs() -> tuple[FeatureSpec, ...]:
    """生成 249 条规格，**顺序 = `FEATURE_ORDER`**（= CSV 行序）。"""
    by_name: dict[str, FeatureSpec] = {}
    for signal, fields in SIGNAL_FIELDS.items():
        for field in fields:
            by_name[field] = FeatureSpec(name=field, signal=signal)
    missing = [name for name in FEATURE_ORDER if name not in by_name]
    extra = sorted(set(by_name) - set(FEATURE_ORDER))
    if missing or extra:
        raise AssertionError(
            f"FEATURE_ORDER 与 SIGNAL_FIELDS 不一致：缺 {missing}，多 {extra}"
        )
    return tuple(by_name[name] for name in FEATURE_ORDER)


#: 249 条规格，顺序即 pkl 特征顺序。
SPECS: tuple[FeatureSpec, ...] = build_specs()

#: pkl 的特征名（位置对应 SPECS）。
FEATURE_NAMES: tuple[str, ...] = tuple(
    f"huaxin_v1_{index}" for index in range(len(SPECS))
)

#: 需要从 `rows` 读的键（含别名键）。
SHM_ROW_KEYS: tuple[str, ...] = tuple(
    key for spec in SPECS for key in spec.row_keys
)

#: 参与共享内存的信号名（11 支，顺序沿用 CSV 口径）。
SIGNALS: tuple[str, ...] = tuple(SIGNAL_FIELDS)

#: 期望的列数（模型 `num_feature` 必须等于它）。
N_FEATURES = 249

#: bundle 内随权重一起放置的映射表文件名（部署自包含 + 加载期一致性校验）。
MAP_FILENAME = "feature_map.csv"


def load_bundle_map(path: str | Path) -> tuple[tuple[str, str], ...]:
    """读 bundle 里的映射 CSV → `((signal, field), ...)`（行序即列序）。

    只认 `信号名` / `对应因子名称` 两列，其余列忽略；与 :data:`SPECS` 逐行比对
    可发现"权重换了、映射表没同步"这类部署事故。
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
    names = [spec.name for spec in SPECS]
    if len(SPECS) != N_FEATURES:
        raise AssertionError(f"规格列数不符：得到 {len(SPECS)}，应为 {N_FEATURES}")
    if len(set(names)) != len(names):
        duplicated = sorted({n for n in names if names.count(n) > 1})
        raise AssertionError(f"列名重复：{duplicated}")
    if names != list(FEATURE_ORDER):
        raise AssertionError("SPECS 顺序必须等于 FEATURE_ORDER（训练 CSV 列序）")
    declared = sum(len(fields) for fields in SIGNAL_FIELDS.values())
    if declared != N_FEATURES:
        raise AssertionError(f"SIGNAL_FIELDS 字段总数 {declared}，应为 {N_FEATURES}")


_validate()
