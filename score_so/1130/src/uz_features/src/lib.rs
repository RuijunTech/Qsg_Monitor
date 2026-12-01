//! factor-uz：UZ（不确定性区间）特征族 — 原生 hlib 逐事件流式实现。
//!
//! 每个（交易日, 证券）一个 Signal 实例，按时间顺序消费 3 秒快照与逐笔成交：
//!
//! - 由快照 `high_limit` 记录当日涨停价（平台按昨收×板块涨跌幅派生）；
//! - 首个 `Price == 涨停价` 的成交为触板事件，令 `t0` = 严格大于触板时刻的最小 3 秒整点；
//! - 有效快照 bar：`Price > 0`、`Time_ms >= 09:25:00`、`Time_ms <= t0`（t0 当根计入）；
//! - 有效逐笔成交：`Price > 0`、`Time <= t0`（含 09:25 集合竞价成交，`Price==0` 为撤单剔除）；
//! - 输出 25 个字段（SPREAD 10、ZONE 2、POTENTIAL 10、Z 3），仅在触板事件输出、不补零。
//!
//! 输出（事件时钟坐标 `ts_event=t0`，仅触板事件输出）：见 `OUTPUT_NAMES`。
//!
//! 内存约定（有界）：仅保留最近 300 根有效 bar、最近 100 根有效报价，
//! 全天价差与逐笔增量只保留运行和；涨停价未知时按价位压缩暂存首触候选；
//! 输出后释放缓冲；跨日自动重置。
//!
//! 计算语义：`order_sensitive=true`（t0 取首个触板成交）、
//! `stateful_per_event=true`（从 09:25 起的全天价差累计、最近 300 根 bar 与逐笔 delta 是
//! 后续事件的必要输入）、`end_of_day_batchable=false`（输出绑定首个触板时点并在事件流中
//! emit，未触板不输出）。

use std::collections::{BTreeMap, VecDeque};
use std::ffi::{c_char, c_void, CStr};

use market_data_types::{price_to_fixed, SignalData, Tick, Transaction};
use signal::{impl_signal_factory, Signal, SignalContext, SignalFactory};

const NS_PER_MS: i64 = 1_000_000;
const NS_PER_SEC: i64 = 1_000_000_000;

/// 盘中滚动 emit 节拍（10 秒，事件驱动分桶：跨桶后的第一个事件触发）。
const EMIT_NS: i64 = 10 * NS_PER_SEC;
const BAR_NS: i64 = 3 * NS_PER_SEC;
const DAY_NS: i64 = 86_400 * NS_PER_SEC;
const CN_OFFSET_NS: i64 = 8 * 3600 * NS_PER_SEC;
const OPEN_DAY_MS: i64 = 33_900_000; // 09:25:00
const DELTA: f64 = 0.01; // A 股价格网格 δ（元）
const CLIP: f64 = 300.0;
/// 平台原生快照喂入的 `turnover` / `acc_turnover` 以「万元」计量（规范要求「元」），
/// 故 `Turnover/Volume`、`AccTurnover/AccVolume` 比以元计的口径小 1e4 倍。乘 1e4 归一到元。
/// 已用原始 3 秒快照 Parquet 的 `Turnover(元)/Volume(股)`、`AccTurnover(元)/AccVolume(股)`
/// 在验证事件上核对，比值精确 = 10000（与 VWAP 族因子同一平台口径）。
const TURNOVER_TO_YUAN: f64 = 10_000.0;
/// 有效 bar 环形缓冲长度（最大 Z 窗口 900s = 300 根）。
const KEEP_BARS: usize = 300;
/// 有效报价（卖一>0）环形缓冲长度（最大价差窗口 300s = 100 根）。
const QUOTE_KEEP: usize = 100;
/// 涨停价未知时按价位压缩暂存的首触候选上限（仅防御异常行情）。
const EARLY_LEVEL_CAP: usize = 65_536;

/// 25 个输出字段，顺序与 `compute_values` 一致。
const OUTPUT_NAMES: [&str; 25] = [
    "uz_h",
    "uz_h_60s",
    "uz_h_300s",
    "uz_hq",
    "uz_hq_60s",
    "uz_hq_300s",
    "uz_spread_ticks",
    "uz_mid_gap_ticks",
    "uz_pi0",
    "uz_roll_spread_ticks",
    "uz_alpha_spread",
    "uz_zone_per_tick",
    "uz_pot_last",
    "uz_pot_mid",
    "uz_pot_vwap60",
    "uz_pot_vwap300",
    "uz_pot_daily_vwap",
    "uz_potq_last",
    "uz_potq_mid",
    "uz_potq_vwap60",
    "uz_potq_vwap300",
    "uz_potq_daily_vwap",
    "uz_z_60s",
    "uz_z_300s",
    "uz_z_900s",
];

#[inline]
fn day_ms(ts: i64) -> i64 {
    (ts + CN_OFFSET_NS).rem_euclid(DAY_NS) / NS_PER_MS
}

#[inline]
fn day_index(ts: i64) -> i64 {
    (ts + CN_OFFSET_NS).div_euclid(DAY_NS)
}

#[inline]
fn right_align_3s(ts: i64) -> i64 {
    (ts / BAR_NS + 1) * BAR_NS
}

/// 中点定义：卖一>0 用买卖中点；否则退化为买一 + δ/2（涨停/停牌）。
#[inline]
fn mid_of(bid: f64, ask: f64) -> f64 {
    if ask > 0.0 {
        (bid + ask) / 2.0
    } else {
        bid + DELTA / 2.0
    }
}

#[derive(Clone, Copy)]
struct QuoteStat {
    /// |P_i − mid_i|
    absdev: f64,
    /// (ask_i − bid_i)/2
    halfspread: f64,
    /// 中点
    mid: f64,
    /// ask_i − bid_i（元）
    spread: f64,
}

#[derive(Clone, Copy)]
struct Bar {
    price: f64,
    volume: f64,
    turnover: f64,
    acc_volume: f64,
    acc_turnover: f64,
    /// 该 bar 是否“卖一>0”，是则附带报价统计。
    quote: Option<QuoteStat>,
}

#[derive(Clone)]
struct UzFeatures {
    /// 当前交易日序号（`i64::MIN` 表示尚未初始化）。
    day: i64,
    /// 当日涨停价（分）；0 表示尚未由快照取得。
    limit_fixed: i64,
    /// 涨停价未知时暂存的成交价（分）→ 该价位最早成交时间，用于首触检测。
    early_first: BTreeMap<i64, i64>,
    /// 首触后右对齐 3 秒的决策时点。
    t0_ns: Option<i64>,
    /// 已产出结果。
    done: bool,
    /// 上次滚动 emit 的 10 秒桶号（`i64::MIN` = 还没 emit 过）。
    last_emit_bk: i64,
    /// 最近 `KEEP_BARS` 根有效 bar。
    bars: VecDeque<Bar>,
    /// 最近 `QUOTE_KEEP` 根卖一>0 bar 的价差统计。
    quotes: VecDeque<QuoteStat>,
    /// 最后一个卖一>0 bar 的报价统计。
    last_quote: Option<QuoteStat>,
    /// 全天 |P−mid| 和与计数。
    h_sum: f64,
    h_cnt: u64,
    /// 全天 (ask−bid)/2 和与计数。
    hq_sum: f64,
    hq_cnt: u64,
    /// 最后一根 bar 的时间戳（用于同一时点重复快照覆盖）。
    last_bar_ts: i64,
    /// 上一笔成交价。
    last_px: Option<f64>,
    /// 上一个 delta（用于 Roll 相邻 delta 对）。
    delta_prev: Option<f64>,
    /// delta 个数（相邻成交对数）。
    delta_count: u64,
    /// 零 delta 个数。
    zero_delta: u64,
    /// Roll 相邻 delta 对数。
    pair_count: u64,
    /// Roll：Σ d_t。
    sum_d1: f64,
    /// Roll：Σ d_{t−1}。
    sum_d2: f64,
    /// Roll：Σ d_t·d_{t−1}。
    sum_d1d2: f64,
}

impl UzFeatures {
    fn new() -> Self {
        Self {
            day: i64::MIN,
            limit_fixed: 0,
            early_first: BTreeMap::new(),
            t0_ns: None,
            done: false,
            last_emit_bk: i64::MIN,
            bars: VecDeque::with_capacity(KEEP_BARS),
            quotes: VecDeque::with_capacity(QUOTE_KEEP),
            last_quote: None,
            h_sum: 0.0,
            h_cnt: 0,
            hq_sum: 0.0,
            hq_cnt: 0,
            last_bar_ts: i64::MIN,
            last_px: None,
            delta_prev: None,
            delta_count: 0,
            zero_delta: 0,
            pair_count: 0,
            sum_d1: 0.0,
            sum_d2: 0.0,
            sum_d1d2: 0.0,
        }
    }

    fn from_json(_json: &str) -> Self {
        Self::new()
    }

    /// 跨交易日重置全部当日状态，释放缓冲。
    fn reset_day(&mut self) {
        self.limit_fixed = 0;
        self.early_first.clear();
        self.t0_ns = None;
        self.done = false;
        self.bars.clear();
        self.quotes.clear();
        self.last_quote = None;
        self.h_sum = 0.0;
        self.h_cnt = 0;
        self.hq_sum = 0.0;
        self.hq_cnt = 0;
        self.last_bar_ts = i64::MIN;
        self.last_px = None;
        self.delta_prev = None;
        self.delta_count = 0;
        self.zero_delta = 0;
        self.pair_count = 0;
        self.sum_d1 = 0.0;
        self.sum_d2 = 0.0;
        self.sum_d1d2 = 0.0;
    }

    fn roll_day(&mut self, ts: i64) {
        let d = day_index(ts);
        if d != self.day {
            self.reset_day();
            self.day = d;
        }
    }

    fn set_t0(&mut self, ts: i64) {
        if self.t0_ns.is_none() {
            self.t0_ns = Some(right_align_3s(ts));
        }
    }

    /// 涨停价未知时记录成交价位的最早时间（按价位压缩）。
    fn note_early(&mut self, ts: i64, fx: i64) {
        if fx == 0 || self.early_first.contains_key(&fx) {
            return;
        }
        if self.early_first.len() >= EARLY_LEVEL_CAP {
            return;
        }
        self.early_first.insert(fx, ts);
    }

    /// 追加一根有效 bar；同一时点重复快照按最后一笔覆盖。
    fn push_bar(&mut self, tick: &Tick) {
        let bid = tick.bid_price[0];
        let ask = tick.ask_price[0];
        let quote = if ask > 0.0 {
            let mid = mid_of(bid, ask);
            Some(QuoteStat {
                absdev: (tick.last_price - mid).abs(),
                halfspread: (ask - bid) / 2.0,
                mid,
                spread: ask - bid,
            })
        } else {
            None
        };

        if self.last_bar_ts == tick.data_time {
            if let Some(old) = self.bars.pop_back() {
                if let Some(q) = old.quote {
                    if self.h_cnt > 0 {
                        self.h_sum -= q.absdev;
                        self.h_cnt -= 1;
                    }
                    if self.hq_cnt > 0 {
                        self.hq_sum -= q.halfspread;
                        self.hq_cnt -= 1;
                    }
                    self.quotes.pop_back();
                    self.last_quote = self.quotes.back().copied();
                }
            }
        }

        if self.bars.len() == KEEP_BARS {
            self.bars.pop_front();
        }
        self.bars.push_back(Bar {
            price: tick.last_price,
            volume: tick.volume as f64,
            turnover: tick.turnover,
            acc_volume: tick.acc_volume as f64,
            acc_turnover: tick.acc_turnover,
            quote,
        });
        self.last_bar_ts = tick.data_time;

        if let Some(q) = quote {
            self.h_sum += q.absdev;
            self.h_cnt += 1;
            self.hq_sum += q.halfspread;
            self.hq_cnt += 1;
            if self.quotes.len() == QUOTE_KEEP {
                self.quotes.pop_front();
            }
            self.quotes.push_back(q);
            self.last_quote = Some(q);
        }
    }

    /// 更新逐笔成交价序列的 π0 / Roll 运行量。
    fn update_trade_price(&mut self, px: f64) {
        if let Some(prev) = self.last_px {
            let d = px - prev;
            self.delta_count += 1;
            if d == 0.0 {
                self.zero_delta += 1;
            }
            if let Some(dp) = self.delta_prev {
                self.pair_count += 1;
                self.sum_d1 += d;
                self.sum_d2 += dp;
                self.sum_d1d2 += d * dp;
            }
            self.delta_prev = Some(d);
        }
        self.last_px = Some(px);
    }

    /// 最近 k 根有效报价的均值（is_h=true 取 |P−mid|，否则取半价差）。
    fn mean_quote(&self, k: usize, is_h: bool) -> f64 {
        let len = self.quotes.len();
        if len == 0 {
            return f64::NAN;
        }
        let take = len.min(k);
        let mut s = 0.0;
        for q in self.quotes.iter().skip(len - take) {
            s += if is_h { q.absdev } else { q.halfspread };
        }
        s / take as f64
    }

    /// 最近 k 根 bar 的 VWAP（逐 bar 成交额/成交量之和）。
    fn vwap(&self, k: usize) -> f64 {
        let n = self.bars.len();
        if n == 0 {
            return f64::NAN;
        }
        let take = n.min(k);
        let mut vol = 0.0;
        let mut turn = 0.0;
        for b in self.bars.iter().skip(n - take) {
            vol += b.volume;
            turn += b.turnover;
        }
        if vol > 0.0 { turn * TURNOVER_TO_YUAN / vol } else { f64::NAN }
    }

    /// Roll 1984 报价恢复价差（tick）；−cov ≤ 0 或有效对数不足记 NaN。
    fn roll_spread(&self) -> f64 {
        if self.pair_count < 2 {
            return f64::NAN;
        }
        let n = self.pair_count as f64;
        let ma = self.sum_d1 / n;
        let mb = self.sum_d2 / n;
        let cov = self.sum_d1d2 / n - ma * mb;
        if cov < 0.0 {
            2.0 * (-cov).sqrt() / DELTA
        } else {
            f64::NAN
        }
    }

    /// Z 特征：最后 k 根 bar 的均值与对数收益总体标准差。
    fn z_value(&self, k: usize, p_t0: f64) -> f64 {
        let n = self.bars.len();
        if n < 2 || !p_t0.is_finite() {
            return f64::NAN;
        }
        let take = n.min(k);
        if take < 2 {
            return f64::NAN;
        }
        let start = n - take;
        let mut sum = 0.0;
        for b in self.bars.iter().skip(start) {
            sum += b.price;
        }
        let mean = sum / take as f64;

        let mut rets = Vec::with_capacity(take - 1);
        let mut rsum = 0.0;
        for i in (start + 1)..n {
            let r = (self.bars[i].price / self.bars[i - 1].price).ln();
            rets.push(r);
            rsum += r;
        }
        let m = rets.len() as f64;
        let rmean = rsum / m;
        let mut var = 0.0;
        for r in &rets {
            let d = r - rmean;
            var += d * d;
        }
        var /= m; // 总体方差（ddof=0）
        let sigma = var.sqrt();
        if sigma > 0.0 && sigma.is_finite() {
            ((p_t0 - mean) / sigma).clamp(-CLIP, CLIP)
        } else {
            f64::NAN
        }
    }

    /// 计算 25 个字段（顺序与 `OUTPUT_NAMES` 一致）。
    fn compute_values(&self) -> Vec<(&'static str, f64)> {
        let n = self.bars.len();
        let p_t0 = self.bars.back().map(|b| b.price).unwrap_or(f64::NAN);
        let h = if self.h_cnt > 0 {
            self.h_sum / self.h_cnt as f64
        } else {
            f64::NAN
        };
        let hq = if self.hq_cnt > 0 {
            self.hq_sum / self.hq_cnt as f64
        } else {
            f64::NAN
        };

        let h_60 = self.mean_quote(20, true);
        let h_300 = self.mean_quote(100, true);
        let hq_60 = self.mean_quote(20, false);
        let hq_300 = self.mean_quote(100, false);

        let (spread_ticks, mid_gap) = match self.last_quote {
            Some(q) => (q.spread / DELTA, (p_t0 - q.mid) / DELTA),
            None => (f64::NAN, f64::NAN),
        };

        let pi0 = if self.delta_count > 0 {
            self.zero_delta as f64 / self.delta_count as f64
        } else {
            f64::NAN
        };
        let roll = self.roll_spread();

        let alpha = if h.is_finite() {
            (h / DELTA).min(1.0)
        } else {
            f64::NAN
        };
        let zone = if h.is_finite() && h > 0.0 {
            DELTA / h
        } else {
            f64::NAN
        };

        let x_last = if n >= 2 { self.bars[n - 2].price } else { f64::NAN };
        let x_mid = self.last_quote.map(|q| q.mid).unwrap_or(f64::NAN);
        let x_vwap60 = self.vwap(20);
        let x_vwap300 = self.vwap(100);
        let x_daily = self
            .bars
            .back()
            .map(|b| {
                if b.acc_volume > 0.0 {
                    b.acc_turnover * TURNOVER_TO_YUAN / b.acc_volume
                } else {
                    f64::NAN
                }
            })
            .unwrap_or(f64::NAN);

        let pot = |x: f64, denom: f64| -> f64 {
            if p_t0.is_finite() && x.is_finite() && denom.is_finite() && denom > 0.0 {
                ((p_t0 - x) / denom).clamp(-CLIP, CLIP)
            } else {
                f64::NAN
            }
        };

        vec![
            (OUTPUT_NAMES[0], h),
            (OUTPUT_NAMES[1], h_60),
            (OUTPUT_NAMES[2], h_300),
            (OUTPUT_NAMES[3], hq),
            (OUTPUT_NAMES[4], hq_60),
            (OUTPUT_NAMES[5], hq_300),
            (OUTPUT_NAMES[6], spread_ticks),
            (OUTPUT_NAMES[7], mid_gap),
            (OUTPUT_NAMES[8], pi0),
            (OUTPUT_NAMES[9], roll),
            (OUTPUT_NAMES[10], alpha),
            (OUTPUT_NAMES[11], zone),
            (OUTPUT_NAMES[12], pot(x_last, h)),
            (OUTPUT_NAMES[13], pot(x_mid, h)),
            (OUTPUT_NAMES[14], pot(x_vwap60, h)),
            (OUTPUT_NAMES[15], pot(x_vwap300, h)),
            (OUTPUT_NAMES[16], pot(x_daily, h)),
            (OUTPUT_NAMES[17], pot(x_last, hq)),
            (OUTPUT_NAMES[18], pot(x_mid, hq)),
            (OUTPUT_NAMES[19], pot(x_vwap60, hq)),
            (OUTPUT_NAMES[20], pot(x_vwap300, hq)),
            (OUTPUT_NAMES[21], pot(x_daily, hq)),
            (OUTPUT_NAMES[22], self.z_value(20, p_t0)),
            (OUTPUT_NAMES[23], self.z_value(100, p_t0)),
            (OUTPUT_NAMES[24], self.z_value(300, p_t0)),
        ]
    }

    /// 收敛：计算 25 个字段并输出一次；无首触不输出。
    /// 以 `right` 为窗口右端算一遍并 emit（触板 = t0；滚动 = 现在）。
    fn emit_at(&mut self, ctx: &mut SignalContext, t0: i64) {
        self.early_first.clear();

        let mut sd = SignalData::scalar(self.name(), ctx.symbol, t0, 0.0);
        sd.values.clear();
        for (name, v) in self.compute_values() {
            sd.values.push((name.to_string(), v));
        }
        ctx.emit(sd);
    }

    /// 触板：emit 终值并冻结（此后不再 emit、不再维护状态）。
    fn finalize(&mut self, ctx: &mut SignalContext) {
        let Some(t0) = self.t0_ns.take() else {
            return;
        };
        self.done = true;
        self.emit_at(ctx, t0);
        self.release_buffers();
    }

    /// 盘中滚动 emit：每个 10 秒桶最多一次（触板后 `done` 不再 emit）。
    fn maybe_emit_rolling(&mut self, ctx: &mut SignalContext, ts: i64) {
        if self.done || self.t0_ns.is_some() {
            return;
        }
        let bk = ts.div_euclid(EMIT_NS);
        if self.last_emit_bk == bk {
            return;
        }
        self.last_emit_bk = bk;
        self.emit_at(ctx, ts);
    }

    fn release_buffers(&mut self) {
        self.bars.clear();
        self.bars.shrink_to_fit();
        self.quotes.clear();
        self.quotes.shrink_to_fit();
    }
}

impl Signal for UzFeatures {
    fn name(&self) -> &str {
        "uz_features"
    }

    fn on_tick(&mut self, tick: &Tick, ctx: &mut SignalContext) {
        self.roll_day(tick.data_time);
        if self.done {
            return;
        }

        // 首个有效 high_limit 记录涨停价，并由暂存首触候选确定 t0。
        if self.limit_fixed == 0 && tick.high_limit > 0.0 {
            let lim = price_to_fixed(tick.high_limit);
            if lim != 0 {
                self.limit_fixed = lim;
                if let Some(&ts) = self.early_first.get(&lim) {
                    self.set_t0(ts);
                }
                self.early_first.clear();
            }
        }

        // 快照有效性：Price>0 且不早于 09:25。
        if tick.last_price <= 0.0 || day_ms(tick.data_time) < OPEN_DAY_MS {
            return;
        }
        // t0 之后的 bar 不参与（t0 当根计入）。
        if let Some(t0) = self.t0_ns {
            if tick.data_time > t0 {
                return;
            }
        }
        self.push_bar(tick);
        self.maybe_emit_rolling(ctx, tick.data_time);
    }

    fn on_transaction(&mut self, t: &Transaction, ctx: &mut SignalContext) {
        self.roll_day(t.data_time);
        if self.done {
            return;
        }
        if let Some(t0) = self.t0_ns {
            if t.data_time > t0 {
                return;
            }
        }
        // Price==0 为深市撤单，不是成交。
        if t.price <= 0.0 {
            return;
        }

        // π0 / Roll 使用全部 Time<=t0 的有效成交（含 09:25 集合竞价）。
        self.update_trade_price(t.price);

        if self.t0_ns.is_none() && day_ms(t.data_time) >= OPEN_DAY_MS {
            let fx = price_to_fixed(t.price);
            if self.limit_fixed != 0 {
                if fx == self.limit_fixed {
                    self.set_t0(t.data_time);
                }
            } else {
                self.note_early(t.data_time, fx);
            }
        }
        self.maybe_emit_rolling(ctx, t.data_time);
    }

    fn on_stop(&mut self, ctx: &mut SignalContext) {
        // 仅对已首触但尚未收敛者兜底；无首触不输出（未触板当日不 emit）。
        if !self.done && self.t0_ns.is_some() {
            self.finalize(ctx);
        }
    }
}

impl_signal_factory!(UzFeatures);

#[unsafe(no_mangle)]
pub extern "C" fn create_signal_factory(p: *const c_char) -> *mut c_void {
    let json = if p.is_null() {
        "{}"
    } else {
        unsafe { CStr::from_ptr(p) }.to_str().unwrap_or("{}")
    };
    Box::into_raw(Box::new(UzFeatures::from_json(json))) as *mut c_void
}

#[unsafe(no_mangle)]
pub extern "C" fn factory_create_signal(f: *mut c_void) -> *mut c_void {
    Box::into_raw(Box::new(unsafe { &*(f as *const UzFeatures) }.create())) as *mut c_void
}

#[unsafe(no_mangle)]
pub extern "C" fn destroy_signal_factory(f: *mut c_void) {
    if !f.is_null() {
        unsafe {
            drop(Box::from_raw(f as *mut UzFeatures));
        }
    }
}

#[unsafe(no_mangle)]
pub extern "C" fn destroy_signal(s: *mut c_void) {
    if !s.is_null() {
        unsafe {
            drop(Box::from_raw(s as *mut Box<dyn Signal>));
        }
    }
}#[cfg(test)]
mod tests {
    use super::*;
    use market_data_types::{BsFlag, TradeKind};

    const SYM: &str = "000001.sz";

    /// 北京时间 → 事件纳秒时间戳。
    fn bj(h: i64, m: i64, s: i64, ms: i64) -> i64 {
        (h * 3_600_000 + m * 60_000 + s * 1_000 + ms) * NS_PER_MS - CN_OFFSET_NS
    }

    fn bar_ts(i: usize) -> i64 {
        bj(9, 25, 0, 0) + (i as i64) * BAR_NS
    }

    #[allow(clippy::too_many_arguments)]
    fn mk_tick(
        sym: &str,
        ts: i64,
        px: f64,
        lim: f64,
        bid: f64,
        ask: f64,
        vol: i64,
        turn: f64,
        acc_vol: i64,
        acc_turn: f64,
    ) -> Tick {
        Tick {
            symbol: sym.to_string(),
            data_time: ts,
            last_price: px,
            pre_close: 0.0,
            open: 0.0,
            high: 0.0,
            low: 0.0,
            high_limit: lim,
            low_limit: 0.0,
            bid_price: [bid; 10],
            ask_price: [ask; 10],
            bid_volume: [0; 10],
            ask_volume: [0; 10],
            volume: vol,
            acc_volume: acc_vol,
            // 测试以「元」传入；模拟平台快照以「万元」喂入（因子内部乘 1e4 归一到元）。
            turnover: turn / TURNOVER_TO_YUAN,
            acc_turnover: acc_turn / TURNOVER_TO_YUAN,
            match_items: 0,
            total_bid_vol: 0,
            total_ask_vol: 0,
        }
    }

    fn mk_bar(sym: &str, ts: i64, px: f64, lim: f64, bid: f64, ask: f64) -> Tick {
        mk_tick(sym, ts, px, lim, bid, ask, 100, 1000.0, 0, 0.0)
    }

    fn mk_trd(sym: &str, ts: i64, px: f64) -> Transaction {
        Transaction {
            symbol: sym.to_string(),
            data_time: ts,
            index: 1,
            bid_order: 1,
            ask_order: 2,
            trade_kind: TradeKind::Trade,
            bs_flag: BsFlag::Unknown,
            price: px,
            volume: 100,
        }
    }

    fn seed_limit(s: &mut UzFeatures, lim: f64) {
        let t = mk_tick(SYM, bj(9, 24, 0, 0), 0.0, lim, 0.0, 0.0, 0, 0.0, 0, 0.0);
        let mut buf = Vec::new();
        let mut ctx = SignalContext::new(SYM, t.data_time, &mut buf);
        s.on_tick(&t, &mut ctx);
    }

    fn on_tick(s: &mut UzFeatures, t: Tick) {
        let mut buf = Vec::new();
        let mut ctx = SignalContext::new(&t.symbol, t.data_time, &mut buf);
        s.on_tick(&t, &mut ctx);
    }

    fn on_t(s: &mut UzFeatures, t: &Transaction) {
        let mut buf = Vec::new();
        let mut ctx = SignalContext::new(&t.symbol, t.data_time, &mut buf);
        s.on_transaction(t, &mut ctx);
    }

    fn stop(s: &mut UzFeatures, sym: &str) -> Vec<SignalData> {
        let mut buf = Vec::new();
        let mut ctx = SignalContext::new(sym, 0, &mut buf);
        s.on_stop(&mut ctx);
        buf
    }

    fn get(sd: &SignalData, key: &str) -> f64 {
        sd.values
            .iter()
            .find(|(n, _)| n == key)
            .unwrap_or_else(|| panic!("missing field {key}"))
            .1
    }

    fn close(a: f64, b: f64) -> bool {
        (a - b).abs() < 1e-9
    }

    #[test]
    fn field_names_and_order() {
        let mut s = UzFeatures::new();
        seed_limit(&mut s, 10.02);
        on_tick(&mut s, mk_bar(SYM, bar_ts(0), 10.0, 10.02, 9.98, 10.0));
        on_tick(&mut s, mk_bar(SYM, bar_ts(1), 10.01, 10.02, 10.0, 10.02));
        on_t(&mut s, &mk_trd(SYM, bar_ts(1) + NS_PER_MS, 10.02));
        let out = stop(&mut s, SYM);
        assert_eq!(out.len(), 1);
        let names: Vec<&str> = out[0].values.iter().map(|(n, _)| n.as_str()).collect();
        assert_eq!(names, OUTPUT_NAMES.to_vec());
    }

    #[test]
    fn mid_fallback_when_ask_zero() {
        assert!(close(mid_of(9.98, 0.0), 9.985));
        assert!(close(mid_of(9.98, 10.00), 9.99));
    }

    #[test]
    fn h_hq_simple() {
        let lim = 10.02;
        let mut s = UzFeatures::new();
        seed_limit(&mut s, lim);
        on_tick(&mut s, mk_tick(SYM, bar_ts(0), 10.00, lim, 9.99, 10.01, 100, 1000.0, 100, 1000.0));
        on_tick(&mut s, mk_tick(SYM, bar_ts(1), 10.00, lim, 9.98, 10.00, 100, 1000.0, 200, 2000.0));
        on_tick(&mut s, mk_tick(SYM, bar_ts(2), 10.02, lim, 10.00, 10.02, 100, 1002.0, 300, 3002.0));
        on_t(&mut s, &mk_trd(SYM, bj(9, 25, 7, 0), lim));
        let out = stop(&mut s, SYM);
        let sd = &out[0];
        let h = (0.0 + 0.01 + 0.01) / 3.0;
        assert!(close(get(sd, "uz_h"), h));
        assert!(close(get(sd, "uz_h_60s"), h));
        assert!(close(get(sd, "uz_h_300s"), h));
        assert!(close(get(sd, "uz_hq"), 0.01));
        assert!(close(get(sd, "uz_hq_60s"), 0.01));
        assert!(close(get(sd, "uz_hq_300s"), 0.01));
        assert!(close(get(sd, "uz_spread_ticks"), 2.0));
        assert!(close(get(sd, "uz_mid_gap_ticks"), 1.0));
        assert!(close(get(sd, "uz_alpha_spread"), h / DELTA));
        assert!(close(get(sd, "uz_zone_per_tick"), DELTA / h));
        assert!(close(get(sd, "uz_pot_last"), (10.02 - 10.00) / h));
        assert!(close(get(sd, "uz_pot_mid"), (10.02 - 10.01) / h));
        assert!(close(get(sd, "uz_pot_vwap60"), (10.02 - 3002.0 / 300.0) / h));
        assert!(close(get(sd, "uz_pot_daily_vwap"), (10.02 - 3002.0 / 300.0) / h));
        assert!(close(get(sd, "uz_potq_last"), (10.02 - 10.00) / 0.01));
        assert!(close(get(sd, "uz_potq_mid"), (10.02 - 10.01) / 0.01));
    }

    #[test]
    fn rolling_h_windows() {
        let lim = 10.10;
        let mut s = UzFeatures::new();
        seed_limit(&mut s, lim);
        for i in 0..25usize {
            let mid = 10.0 - 0.001 * (i as f64 + 1.0);
            on_tick(
                &mut s,
                mk_bar(SYM, bar_ts(i), 10.00, lim, mid - 0.01, mid + 0.01),
            );
        }
        on_t(&mut s, &mk_trd(SYM, bar_ts(24) + NS_PER_MS, lim));
        let out = stop(&mut s, SYM);
        let sd = &out[0];
        assert!(close(get(sd, "uz_h"), 0.013));
        assert!(close(get(sd, "uz_h_60s"), 0.0155));
        assert!(close(get(sd, "uz_h_300s"), 0.013));
        assert!(close(get(sd, "uz_hq"), 0.01));
    }

    #[test]
    fn spread_ticks_last_valid() {
        let lim = 10.02;
        let mut s = UzFeatures::new();
        seed_limit(&mut s, lim);
        on_tick(&mut s, mk_bar(SYM, bar_ts(0), 10.00, lim, 9.99, 10.01));
        on_tick(&mut s, mk_bar(SYM, bar_ts(1), 10.01, lim, 10.00, 10.04));
        on_tick(&mut s, mk_bar(SYM, bar_ts(2), 10.02, lim, 10.02, 0.0));
        on_t(&mut s, &mk_trd(SYM, bj(9, 25, 7, 0), lim));
        let out = stop(&mut s, SYM);
        let sd = &out[0];
        assert!(close(get(sd, "uz_spread_ticks"), 4.0));
        assert!(close(get(sd, "uz_mid_gap_ticks"), 0.0));
        assert!(close(get(sd, "uz_h"), 0.005));
    }

    #[test]
    fn mid_gap_ticks() {
        let lim = 10.02;
        let mut s = UzFeatures::new();
        seed_limit(&mut s, lim);
        on_tick(&mut s, mk_bar(SYM, bar_ts(0), 10.00, lim, 9.99, 10.01));
        on_tick(&mut s, mk_bar(SYM, bar_ts(1), 10.02, lim, 10.02, 0.0));
        on_t(&mut s, &mk_trd(SYM, bj(9, 25, 4, 0), lim));
        let out = stop(&mut s, SYM);
        assert!(close(get(&out[0], "uz_mid_gap_ticks"), 2.0));
    }#[test]
    fn pi0_ratio() {
        let lim = 10.20;
        let mut s = UzFeatures::new();
        seed_limit(&mut s, lim);
        on_t(&mut s, &mk_trd(SYM, bj(9, 25, 0, 0), 10.00));
        on_t(&mut s, &mk_trd(SYM, bj(9, 25, 1, 0), 10.00));
        on_t(&mut s, &mk_trd(SYM, bj(9, 25, 2, 0), 10.10));
        on_t(&mut s, &mk_trd(SYM, bj(9, 25, 3, 0), lim));
        let out = stop(&mut s, SYM);
        assert!(close(get(&out[0], "uz_pi0"), 1.0 / 3.0));
    }

    #[test]
    fn roll_spread_known() {
        let lim = 10.10;
        let mut s = UzFeatures::new();
        seed_limit(&mut s, lim);
        on_t(&mut s, &mk_trd(SYM, bj(9, 25, 0, 0), 10.00));
        on_t(&mut s, &mk_trd(SYM, bj(9, 25, 1, 0), 10.10));
        on_t(&mut s, &mk_trd(SYM, bj(9, 25, 2, 0), 10.00));
        on_t(&mut s, &mk_trd(SYM, bj(9, 25, 3, 0), 10.10));
        let out = stop(&mut s, SYM);
        assert!(close(get(&out[0], "uz_roll_spread_ticks"), 20.0));
    }

    #[test]
    fn roll_spread_nan_when_nonnegative_cov() {
        let lim = 10.30;
        let mut s = UzFeatures::new();
        seed_limit(&mut s, lim);
        on_t(&mut s, &mk_trd(SYM, bj(9, 25, 0, 0), 10.00));
        on_t(&mut s, &mk_trd(SYM, bj(9, 25, 1, 0), 10.10));
        on_t(&mut s, &mk_trd(SYM, bj(9, 25, 2, 0), 10.20));
        on_t(&mut s, &mk_trd(SYM, bj(9, 25, 3, 0), 10.30));
        let out = stop(&mut s, SYM);
        assert!(get(&out[0], "uz_roll_spread_ticks").is_nan());
    }

    #[test]
    fn alpha_and_zone() {
        let lim = 10.02;
        let mut s = UzFeatures::new();
        seed_limit(&mut s, lim);
        on_tick(&mut s, mk_bar(SYM, bar_ts(0), 10.00, lim, 9.99, 9.995));
        on_t(&mut s, &mk_trd(SYM, bj(9, 25, 1, 0), lim));
        let out = stop(&mut s, SYM);
        let sd = &out[0];
        assert!(close(get(sd, "uz_h"), 0.0075));
        assert!(close(get(sd, "uz_alpha_spread"), 0.75));
        assert!(close(get(sd, "uz_zone_per_tick"), 4.0 / 3.0));
    }

    #[test]
    fn pot_last_uses_previous_bar() {
        let lim = 10.10;
        let mut s = UzFeatures::new();
        seed_limit(&mut s, lim);
        on_tick(&mut s, mk_tick(SYM, bar_ts(0), 10.00, lim, 9.98, 10.00, 100, 1000.0, 100, 1000.0));
        on_tick(&mut s, mk_tick(SYM, bar_ts(1), 10.10, lim, 10.10, 0.0, 100, 1010.0, 200, 2010.0));
        on_t(&mut s, &mk_trd(SYM, bj(9, 25, 4, 0), lim));
        let out = stop(&mut s, SYM);
        let sd = &out[0];
        assert!(close(get(sd, "uz_pot_last"), 10.0));
        assert!(close(get(sd, "uz_pot_mid"), 11.0));
        assert!(close(get(sd, "uz_pot_vwap60"), 5.0));
        assert!(close(get(sd, "uz_pot_vwap300"), 5.0));
        assert!(close(get(sd, "uz_pot_daily_vwap"), 5.0));
        assert!(close(get(sd, "uz_potq_last"), 10.0));
    }

    #[test]
    fn pot_mid_and_potq_mid() {
        let lim = 10.10;
        let mut s = UzFeatures::new();
        seed_limit(&mut s, lim);
        on_tick(&mut s, mk_bar(SYM, bar_ts(0), 9.985, lim, 9.98, 10.00));
        on_tick(&mut s, mk_bar(SYM, bar_ts(1), 10.10, lim, 10.10, 0.0));
        on_t(&mut s, &mk_trd(SYM, bj(9, 25, 4, 0), lim));
        let out = stop(&mut s, SYM);
        let sd = &out[0];
        assert!(close(get(sd, "uz_h"), 0.005));
        assert!(close(get(sd, "uz_hq"), 0.01));
        assert!(close(get(sd, "uz_pot_mid"), 22.0));
        assert!(close(get(sd, "uz_potq_mid"), 11.0));
        assert!(close(get(sd, "uz_alpha_spread"), 0.5));
        assert!(close(get(sd, "uz_zone_per_tick"), 2.0));
    }

    #[test]
    fn pot_vwap_windows() {
        let lim = 10.10;
        let mut s = UzFeatures::new();
        seed_limit(&mut s, lim);
        let mut acc_turn = 0.0;
        let mut acc_vol = 0i64;
        for i in 0..21usize {
            let turn = 1000.0 + 10.0 * i as f64;
            acc_turn += turn;
            acc_vol += 100;
            on_tick(
                &mut s,
                mk_tick(SYM, bar_ts(i), 10.00, lim, 9.98, 10.00, 100, turn, acc_vol, acc_turn),
            );
        }
        on_t(&mut s, &mk_trd(SYM, bar_ts(20) + NS_PER_MS, lim));
        let out = stop(&mut s, SYM);
        let sd = &out[0];
        assert!(close(get(sd, "uz_pot_vwap60"), -105.0));
        assert!(close(get(sd, "uz_pot_vwap300"), -100.0));
        assert!(close(get(sd, "uz_pot_daily_vwap"), -100.0));
        assert!(close(get(sd, "uz_pot_last"), 0.0));
        assert!(close(get(sd, "uz_pot_mid"), 1.0));
    }

    #[test]
    fn vwap_normalizes_wan_yuan_turnover() {
        // 平台按「万元」喂入 turnover/acc_turnover：1.0 万元 / 1000 股 = 10 元/股。
        let lim = 10.10;
        let mut s = UzFeatures::new();
        seed_limit(&mut s, lim);
        let tick = mk_tick(SYM, bar_ts(0), lim, lim, 9.99, 10.01, 1000, 0.0, 1000, 0.0);
        // mk_tick 以元传入；这里覆写为平台口径（万元），验证 ×1e4 归一。
        let mut tick = tick;
        tick.turnover = 1.0;
        tick.acc_turnover = 1.0;
        on_tick(&mut s, tick);
        on_t(&mut s, &mk_trd(SYM, bj(9, 25, 4, 0), lim));
        let out = stop(&mut s, SYM);
        let sd = &out[0];
        // P_t0=10.10（涨停价）、VWAP=10.00、mid=10.00 → h=0.10，pot=(0.10)/0.10=1。
        assert!(close(get(sd, "uz_h"), 0.10));
        assert!(close(get(sd, "uz_pot_vwap60"), 1.0));
        assert!(close(get(sd, "uz_pot_daily_vwap"), 1.0));
    }

    #[test]
    fn pot_clip_upper() {
        let lim = 10.10;
        let mut s = UzFeatures::new();
        seed_limit(&mut s, lim);
        on_tick(&mut s, mk_bar(SYM, bar_ts(0), 10.00, lim, 9.9998, 10.00));
        on_tick(&mut s, mk_bar(SYM, bar_ts(1), 10.10, lim, 10.10, 0.0));
        on_t(&mut s, &mk_trd(SYM, bj(9, 25, 4, 0), lim));
        let out = stop(&mut s, SYM);
        assert!(close(get(&out[0], "uz_pot_last"), 300.0));
        assert!(close(get(&out[0], "uz_potq_last"), 300.0));
    }

    #[test]
    fn pot_clip_lower() {
        let lim = 10.30;
        let mut s = UzFeatures::new();
        seed_limit(&mut s, lim);
        on_tick(&mut s, mk_bar(SYM, bar_ts(0), 10.10, lim, 10.0998, 10.10));
        on_tick(&mut s, mk_bar(SYM, bar_ts(1), 10.00, lim, 10.00, 0.0));
        on_t(&mut s, &mk_trd(SYM, bj(9, 25, 4, 0), lim));
        let out = stop(&mut s, SYM);
        assert!(close(get(&out[0], "uz_pot_last"), -300.0));
    }#[test]
    fn z_windows() {
        let lim = 10.20;
        let mut s = UzFeatures::new();
        seed_limit(&mut s, lim);
        for (i, px) in [10.0f64, 10.1, 9.9].iter().enumerate() {
            on_tick(&mut s, mk_bar(SYM, bar_ts(i), *px, lim, px - 0.02, *px));
        }
        on_t(&mut s, &mk_trd(SYM, bj(9, 25, 7, 0), lim));
        let out = stop(&mut s, SYM);
        let sd = &out[0];
        let r1 = (10.1f64 / 10.0).ln();
        let r2 = (9.9f64 / 10.1).ln();
        let mr = (r1 + r2) / 2.0;
        let var = ((r1 - mr).powi(2) + (r2 - mr).powi(2)) / 2.0;
        let expected = (9.9 - 10.0) / var.sqrt();
        assert!(close(get(sd, "uz_z_60s"), expected));
        assert!(close(get(sd, "uz_z_300s"), expected));
        assert!(close(get(sd, "uz_z_900s"), expected));
    }

    #[test]
    fn z_nan_when_constant() {
        let lim = 10.20;
        let mut s = UzFeatures::new();
        seed_limit(&mut s, lim);
        for i in 0..3 {
            on_tick(&mut s, mk_bar(SYM, bar_ts(i), 10.0, lim, 9.98, 10.0));
        }
        on_t(&mut s, &mk_trd(SYM, bj(9, 25, 7, 0), lim));
        let out = stop(&mut s, SYM);
        assert!(get(&out[0], "uz_z_60s").is_nan());
        assert!(get(&out[0], "uz_z_300s").is_nan());
        assert!(get(&out[0], "uz_z_900s").is_nan());
    }

    fn eqv(a: f64, b: f64) -> bool {
        (a.is_nan() && b.is_nan()) || (a - b).abs() < 1e-9
    }

    #[test]
    fn bars_after_t0_excluded() {
        let lim = 10.02;
        let mut s = UzFeatures::new();
        seed_limit(&mut s, lim);
        for i in 0..3 {
            on_tick(&mut s, mk_bar(SYM, bar_ts(i), 10.0, lim, 9.98, 10.0));
        }
        on_t(&mut s, &mk_trd(SYM, bj(9, 25, 7, 0), lim));
        let before = s.compute_values();
        on_tick(&mut s, mk_tick(SYM, bj(9, 25, 12, 0), 20.0, lim, 20.0, 0.0, 999, 999.0, 999, 999.0));
        on_t(&mut s, &mk_trd(SYM, bj(9, 25, 10, 0), 20.0));
        let after = s.compute_values();
        for ((n, a), (_, b)) in before.iter().zip(after.iter()) {
            assert!(eqv(*a, *b), "{n}");
        }
    }

    #[test]
    fn late_tick_at_or_before_t0_included() {
        let lim = 10.10;
        let mut s = UzFeatures::new();
        seed_limit(&mut s, lim);
        on_tick(&mut s, mk_bar(SYM, bar_ts(0), 10.00, lim, 9.98, 10.00));
        on_tick(&mut s, mk_bar(SYM, bar_ts(1), 10.05, lim, 10.05, 0.0));
        on_t(&mut s, &mk_trd(SYM, bj(9, 25, 4, 0), lim));
        on_tick(&mut s, mk_bar(SYM, bj(9, 25, 6, 0), 10.10, lim, 10.10, 0.0));
        let out = stop(&mut s, SYM);
        assert!(close(get(&out[0], "uz_pot_last"), 5.0));
    }

    #[test]
    fn transaction_price_zero_excluded() {
        let lim = 10.10;
        let mut s = UzFeatures::new();
        seed_limit(&mut s, lim);
        on_t(&mut s, &mk_trd(SYM, bj(9, 25, 0, 0), 10.00));
        on_t(&mut s, &mk_trd(SYM, bj(9, 25, 1, 0), 0.0));
        on_t(&mut s, &mk_trd(SYM, bj(9, 25, 2, 0), lim));
        let out = stop(&mut s, SYM);
        assert!(close(get(&out[0], "uz_pi0"), 0.0));
        assert!(get(&out[0], "uz_roll_spread_ticks").is_nan());
    }

    #[test]
    fn no_quote_bars_all_nan() {
        let lim = 10.02;
        let mut s = UzFeatures::new();
        seed_limit(&mut s, lim);
        on_tick(&mut s, mk_bar(SYM, bar_ts(0), 10.00, lim, 10.00, 0.0));
        on_tick(&mut s, mk_bar(SYM, bar_ts(1), 10.00, lim, 10.00, 0.0));
        on_t(&mut s, &mk_trd(SYM, bj(9, 25, 4, 0), lim));
        let out = stop(&mut s, SYM);
        let sd = &out[0];
        for f in [
            "uz_h",
            "uz_h_60s",
            "uz_h_300s",
            "uz_hq",
            "uz_hq_60s",
            "uz_hq_300s",
            "uz_spread_ticks",
            "uz_mid_gap_ticks",
            "uz_alpha_spread",
            "uz_zone_per_tick",
            "uz_pot_last",
            "uz_pot_mid",
            "uz_pot_vwap60",
            "uz_potq_daily_vwap",
        ] {
            assert!(get(sd, f).is_nan(), "{f} should be NaN");
        }
    }

    #[test]
    fn no_touch_no_emit() {
        let lim = 10.02;
        let mut s = UzFeatures::new();
        seed_limit(&mut s, lim);
        for i in 0..6 {
            on_tick(&mut s, mk_bar(SYM, bar_ts(i), 10.0, lim, 9.98, 10.0));
        }
        assert!(stop(&mut s, SYM).is_empty());
    }

    #[test]
    fn limit_unknown_no_emit() {
        let mut s = UzFeatures::new();
        for i in 0..6 {
            on_tick(&mut s, mk_bar(SYM, bar_ts(i), 10.0, 0.0, 9.98, 10.0));
        }
        on_t(&mut s, &mk_trd(SYM, bj(9, 26, 0, 0), 12.34));
        assert!(stop(&mut s, SYM).is_empty());
    }

    #[test]
    fn pre_open_touch_ignored() {
        let lim = 10.10;
        let mut s = UzFeatures::new();
        seed_limit(&mut s, lim);
        on_t(&mut s, &mk_trd(SYM, bj(9, 24, 30, 0), lim));
        assert!(stop(&mut s, SYM).is_empty());
    }

    #[test]
    fn emit_once_even_if_stop_twice() {
        let lim = 10.02;
        let mut s = UzFeatures::new();
        seed_limit(&mut s, lim);
        on_tick(&mut s, mk_bar(SYM, bar_ts(0), 10.0, lim, 9.98, 10.0));
        on_t(&mut s, &mk_trd(SYM, bj(9, 25, 1, 0), lim));
        assert_eq!(stop(&mut s, SYM).len(), 1);
        assert!(stop(&mut s, SYM).is_empty());
    }

    #[test]
    fn cross_day_reset() {
        let lim = 10.10;
        let next = DAY_NS;
        let mut s = UzFeatures::new();
        seed_limit(&mut s, lim);
        for i in 0..4 {
            on_tick(&mut s, mk_bar(SYM, bar_ts(i), 10.00, lim, 9.98, 10.00));
        }
        on_t(&mut s, &mk_trd(SYM, bar_ts(3) + NS_PER_MS, lim));
        assert_eq!(stop(&mut s, SYM).len(), 1);

        let t = mk_tick(SYM, bj(9, 24, 0, 0) + next, 0.0, lim, 0.0, 0.0, 0, 0.0, 0, 0.0);
        on_tick(&mut s, t);
        for i in 0..2 {
            on_tick(&mut s, mk_bar(SYM, bar_ts(i) + next, 10.00, lim, 9.98, 10.00));
        }
        on_t(&mut s, &mk_trd(SYM, bar_ts(1) + next + NS_PER_MS, lim));
        let out = stop(&mut s, SYM);
        assert_eq!(out.len(), 1);
        assert!(close(get(&out[0], "uz_h"), 0.01));
    }

    #[test]
    fn emit_ts_is_right_aligned_t0() {
        let lim = 10.10;
        let mut s = UzFeatures::new();
        seed_limit(&mut s, lim);
        on_t(&mut s, &mk_trd(SYM, bj(9, 40, 1, 500), lim));
        let out = stop(&mut s, SYM);
        assert_eq!(out[0].ts_event, bj(9, 40, 3, 0));
        assert_eq!(out[0].symbol, SYM);
    }

    #[test]
    fn duplicate_timestamp_last_wins() {
        let lim = 10.10;
        let mut s = UzFeatures::new();
        seed_limit(&mut s, lim);
        on_tick(&mut s, mk_bar(SYM, bar_ts(0), 10.00, lim, 9.99, 10.01));
        on_tick(&mut s, mk_bar(SYM, bar_ts(0), 10.00, lim, 9.98, 10.00));
        on_t(&mut s, &mk_trd(SYM, bj(9, 25, 1, 0), lim));
        let out = stop(&mut s, SYM);
        let sd = &out[0];
        assert!(close(get(sd, "uz_h"), 0.01));
        assert!(close(get(sd, "uz_pot_mid"), 1.0));
    }
}