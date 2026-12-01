//! §4.4 均线 / 动量 / 加速度（snap）— 原生 hlib 逐事件流式实现。
//!
//! 每个（交易日, 证券）一个 Signal 实例，按时间顺序消费 3 秒快照（tick）与逐笔成交
//! （transaction）。逐事件推进状态：
//!
//! - 由快照 `high_limit` 记录当日涨停价（平台按昨收×板块涨跌幅派生）；
//! - 累计有效快照的成交价 `last_price`（`Price>0`、`day_ms>=9:25`）为价格序列 `P`；
//! - 首个 `Price == 涨停价` 的成交为触板事件，令 `t0` = 严格大于触板时刻的最小 3 秒整点；
//!   随后越过 `t0`（且已见 `ts>=t0` 快照）时收敛。
//!
//! 输出 7 类量、13 个「常用」窗口展开，共 67 个字段（事件时钟坐标 `ts_event=t0`，
//! 仅触板事件输出、不补零）：
//! - `snap_px_dev_ma_rel_w{N}s`、`snap_px_dev_ma_abs_w{N}s`、`snap_px_mean_w{N}s`、
//!   `snap_px_ema_w{N}s`、`snap_px_ret_lag_w{N}s`（对每个 N∈WINDOWS）
//! - `snap_px_mean_since_open`、`snap_px_ema_minus_ma_w300s`
//!
//! 内存约定（有界，不随当日 tick 数或跨日累计增长）：
//! - 价格只保留最近 `KEEP=1201` 个（最大窗口 w=1200 的 `ret_lag` 需 w+1 个）；
//!   窗口均值/滞后收益从此环形缓冲取，全日均值用在线 `sum/count`；
//! - 13 条全历史起种 EMA 用在线状态逐 bar 递推（与逐元素复算同序，结果一致）；
//! - 涨停价未知时暂存的成交按「成交价 → 最早时间」压缩为至多 `EARLY_LEVEL_CAP` 个价位，
//!   取得涨停价后直接取该价位最早成交检测首触；
//! - 跨交易日由 `roll_day` 重置全部状态；收敛输出后立即释放缓冲。
//!
//! 计算语义：`order_sensitive=true`（t0 取首个触板成交、bar 截断到 t0）、
//! `stateful_per_event=true`（价格序列是后续事件计算的必要输入）、
//! `end_of_day_batchable=false`（按 t0 事件流式收敛）。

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
const OPEN_DAY_MS: i64 = 33_900_000; // 09:25:00，剔除盘前测试行情
const W300: usize = 100; // 300s = 100 根 3 秒 bar

/// 规范 §5「常用」全部 13 个窗口：(N 秒, w=N/3 根)。
const WINDOWS: [(i64, usize); 13] = [
    (3, 1),
    (9, 3),
    (15, 5),
    (30, 10),
    (60, 20),
    (90, 30),
    (120, 40),
    (165, 55),
    (300, 100),
    (600, 200),
    (1200, 400),
    (1800, 600),
    (3600, 1200),
];
const NW: usize = 13;
const _: () = assert!(WINDOWS.len() == NW);

/// 价格环形缓冲容量：最大窗口 w=1200，`ret_lag` 需 `w+1=1201` 个价格。
const KEEP: usize = 1201;

/// 涨停价未知时按价位压缩暂存的成交价位数上限（正常盘中极少数百，仅防御异常行情）。
const EARLY_LEVEL_CAP: usize = 65_536;

/// 当日毫秒（北京时间），用于时段过滤。
#[inline]
fn day_ms(ts: i64) -> i64 {
    (ts + CN_OFFSET_NS).rem_euclid(DAY_NS) / NS_PER_MS
}

/// 交易日序号（北京时间自然日），用于跨日重置。
#[inline]
fn day_index(ts: i64) -> i64 {
    (ts + CN_OFFSET_NS).div_euclid(DAY_NS)
}

/// 严格大于事件时刻的最小 3 秒整点（右侧对齐）；epoch 起点为 3 秒整点，绝对网格与日内网格一致。
#[inline]
fn right_align_3s(ts: i64) -> i64 {
    (ts / BAR_NS + 1) * BAR_NS
}

#[derive(Clone)]
struct SnapMaMomentum {
    /// 当前交易日序号（`i64::MIN` 表示尚未初始化）。
    day: i64,
    /// 当日涨停价（分）；0 表示尚未由快照取得。
    limit_fixed: i64,
    /// 涨停价未知时暂存的成交：成交价（分）→ 该价位最早成交时间。有界（按价位压缩）。
    early_first: BTreeMap<i64, i64>,
    /// 最近至多 `KEEP` 个有效快照成交价（升序，队尾为最新）。
    ring: VecDeque<f64>,
    /// 当日已累计的有效快照数（含已滚出环形缓冲者）。
    count: usize,
    /// 当日有效快照价累计和（在线求全日均值）。
    sum: f64,
    /// 13 条全历史起种 EMA 的在线状态（索引与 `WINDOWS` 对齐）。
    ema: [f64; NW],
    /// EMA 是否已用当日首价起种。
    ema_init: bool,
    /// 首触后右对齐 3 秒的决策时点。
    t0_ns: Option<i64>,
    /// 是否已见到 `ts >= t0` 的有效快照（保证 t0 时刻 bar 已纳入再收敛）。
    saw_snap_ge_t0: bool,
    /// 已产出结果，不再处理后续事件（仅首次触板）。
    done: bool,
    /// 上次滚动 emit 的 10 秒桶号（`i64::MIN` = 还没 emit 过）。
    last_emit_bk: i64,
}

impl SnapMaMomentum {
    fn new() -> Self {
        Self {
            day: i64::MIN,
            limit_fixed: 0,
            early_first: BTreeMap::new(),
            ring: VecDeque::with_capacity(KEEP),
            count: 0,
            sum: 0.0,
            ema: [0.0; NW],
            ema_init: false,
            t0_ns: None,
            saw_snap_ge_t0: false,
            done: false,
            last_emit_bk: i64::MIN,
        }
    }

    fn from_json(_json: &str) -> Self {
        Self::new()
    }

    /// 跨交易日重置全部当日状态，释放价格缓冲（实例若被复用也不会跨日累计）。
    fn reset_day(&mut self) {
        self.limit_fixed = 0;
        self.early_first.clear();
        self.ring.clear();
        self.ring.shrink_to_fit();
        self.count = 0;
        self.sum = 0.0;
        self.ema = [0.0; NW];
        self.ema_init = false;
        self.t0_ns = None;
        self.saw_snap_ge_t0 = false;
        self.done = false;
    }

    /// 若事件属于新交易日则先重置状态。
    fn roll_day(&mut self, ts: i64) {
        let d = day_index(ts);
        if d != self.day {
            self.reset_day();
            self.day = d;
        }
    }

    /// 追加一个有效快照价：滚动环形缓冲、在线累计和、递推 13 条 EMA。
    fn push_price(&mut self, px: f64) {
        if !self.ema_init {
            for e in self.ema.iter_mut() {
                *e = px;
            }
            self.ema_init = true;
        } else {
            for (k, &(_, w)) in WINDOWS.iter().enumerate() {
                let a = 2.0 / (w as f64 + 1.0);
                self.ema[k] = a * px + (1.0 - a) * self.ema[k];
            }
        }
        self.count += 1;
        self.sum += px;
        if self.ring.len() == KEEP {
            self.ring.pop_front();
        }
        self.ring.push_back(px);
    }

    /// 涨停价未知时记录成交价位的最早时间（按价位压缩，避免缓存整日逐笔）。
    fn note_early(&mut self, ts: i64, px: f64) {
        let f = price_to_fixed(px);
        if f == 0 || self.early_first.contains_key(&f) {
            return;
        }
        if self.early_first.len() < EARLY_LEVEL_CAP {
            self.early_first.insert(f, ts);
        }
    }

    /// 接收一笔成交：检测首触，并在越过 t0 且 t0 快照已到时收敛。
    fn process_trade(&mut self, ts: i64, px: f64, ctx: &mut SignalContext) {
        if self.done {
            return;
        }
        if let Some(t0) = self.t0_ns {
            // t0 已定：成交不改变价格序列 P（P 只来自快照），仅在越过 t0 时收敛。
            if ts > t0 && self.saw_snap_ge_t0 {
                self.finalize(ctx);
            }
            return;
        }
        // t0 未定：首个触及涨停价的成交确定 t0。
        if self.limit_fixed != 0 && price_to_fixed(px) == self.limit_fixed {
            self.t0_ns = Some(right_align_3s(ts));
        }
    }

    /// 收敛：以价格序列 `P` 计算 67 个字段并输出。
    /// 以 `right` 为窗口右端算一遍并 emit（触板 = t0；滚动 = 现在）。
    fn emit_at(&mut self, ctx: &mut SignalContext, t0: i64) {
        self.early_first.clear();

        let n = self.count;
        let last = if n > 0 {
            *self.ring.back().unwrap()
        } else {
            f64::NAN
        };
        // 最近至多 KEEP 个价格；窗口 w<=1200，slice 足够覆盖 mean/ret_lag。
        let ring: Vec<f64> = self.ring.iter().copied().collect();
        let rn = ring.len();

        let mut sd = SignalData::scalar(self.name(), ctx.symbol, t0, 0.0);
        sd.values.clear();

        let mut ema300 = f64::NAN;
        let mut mean300 = f64::NAN;

        for (k, &(nsec, w)) in WINDOWS.iter().enumerate() {
            // mean(P[-w:])：不足 w 根记 NaN。
            let mean_w = if n >= w {
                let s: f64 = ring[rn - w..].iter().sum();
                s / (w as f64)
            } else {
                f64::NAN
            };
            // dev_ma_rel = P[-1]/mean - 1（mean>0，价格均>0）。
            let dev_rel = if n >= w && mean_w > 0.0 {
                last / mean_w - 1.0
            } else {
                f64::NAN
            };
            // dev_ma_abs = P[-1] - mean。
            let dev_abs = if n >= w { last - mean_w } else { f64::NAN };
            // ema_w = EMA(P, α=2/(w+1))，全历史起种；在线状态与逐元素复算同序。
            let ema_w = if self.ema_init { self.ema[k] } else { f64::NAN };
            // ret_lag = P[-1]/P[-1-w] - 1，需 len>w。
            let ret_lag = if n > w {
                last / ring[rn - 1 - w] - 1.0
            } else {
                f64::NAN
            };

            if nsec == 300 {
                ema300 = ema_w;
                mean300 = mean_w;
            }

            sd.values.push((format!("snap_px_dev_ma_rel_w{}s", nsec), dev_rel));
            sd.values.push((format!("snap_px_dev_ma_abs_w{}s", nsec), dev_abs));
            sd.values.push((format!("snap_px_mean_w{}s", nsec), mean_w));
            sd.values.push((format!("snap_px_ema_w{}s", nsec), ema_w));
            sd.values.push((format!("snap_px_ret_lag_w{}s", nsec), ret_lag));
        }

        // mean.since_open = mean(P)（在线累计，与逐元素求和同序）。
        let mean_all = if n >= 1 {
            self.sum / (n as f64)
        } else {
            f64::NAN
        };
        sd.values.push(("snap_px_mean_since_open".to_string(), mean_all));

        // ema_minus_ma.w300s = ema_w300 - mean_w300（需 100 根 mean）。
        let ema_minus_ma = if n >= W300 && ema300.is_finite() && mean300.is_finite() {
            ema300 - mean300
        } else {
            f64::NAN
        };
        sd.values.push((
            "snap_px_ema_minus_ma_w300s".to_string(),
            ema_minus_ma,
        ));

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

    /// 输出后立即释放缓冲，避免实例长期驻留占内存。
    fn release_buffers(&mut self) {
        // 输出后立即释放价格缓冲，避免实例长期驻留占内存。
        self.ring.clear();
        self.ring.shrink_to_fit();
        self.sum = 0.0;
    }
}

impl Signal for SnapMaMomentum {
    fn name(&self) -> &str {
        "snap_ma_momentum"
    }

    fn on_tick(&mut self, tick: &Tick, ctx: &mut SignalContext) {
        self.roll_day(tick.data_time);
        if self.done {
            return;
        }

        // 记录涨停价并由暂存成交（按成交价最早时间）检测首触。
        if self.limit_fixed == 0 && tick.high_limit > 0.0 {
            let lim = price_to_fixed(tick.high_limit);
            if lim != 0 {
                self.limit_fixed = lim;
                if let Some(&ts) = self.early_first.get(&lim) {
                    self.t0_ns = Some(right_align_3s(ts));
                }
                self.early_first.clear();
            }
        }

        // 快照有效性：Price>0 且不早于 09:25。
        if tick.last_price <= 0.0 || day_ms(tick.data_time) < OPEN_DAY_MS {
            return;
        }

        if let Some(t0) = self.t0_ns {
            if tick.data_time > t0 {
                // t0 之后的 bar 不参与；此时 <=t0 的 bar 已到齐，收敛输出。
                self.saw_snap_ge_t0 = true;
                self.finalize(ctx);
                return;
            }
            if tick.data_time >= t0 {
                self.saw_snap_ge_t0 = true; // 恰在 t0 的 bar：纳入 P 并标记
            }
        }
        // t0 未知时，快照必早于未来 t0，直接累计。
        self.push_price(tick.last_price);
        self.maybe_emit_rolling(ctx, tick.data_time);
    }

    fn on_transaction(&mut self, t: &Transaction, ctx: &mut SignalContext) {
        self.roll_day(t.data_time);
        if self.done {
            return;
        }
        if t.is_szse_cancel() || t.price <= 0.0 {
            return;
        }
        if day_ms(t.data_time) < OPEN_DAY_MS {
            return;
        }
        if self.limit_fixed == 0 {
            self.note_early(t.data_time, t.price);
            self.maybe_emit_rolling(ctx, t.data_time);
            return;
        }
        self.process_trade(t.data_time, t.price, ctx);
        self.maybe_emit_rolling(ctx, t.data_time);
    }

    fn on_stop(&mut self, ctx: &mut SignalContext) {
        // 仅对已首触但尚未收敛者兜底；无首触不做任何输出（未触板当日不 emit）。
        if !self.done && self.t0_ns.is_some() {
            self.finalize(ctx);
        }
    }
}

impl_signal_factory!(SnapMaMomentum);

#[unsafe(no_mangle)]
pub extern "C" fn create_signal_factory(p: *const c_char) -> *mut c_void {
    let json = if p.is_null() {
        "{}"
    } else {
        unsafe { CStr::from_ptr(p) }.to_str().unwrap_or("{}")
    };
    Box::into_raw(Box::new(SnapMaMomentum::from_json(json))) as *mut c_void
}

#[unsafe(no_mangle)]
pub extern "C" fn factory_create_signal(f: *mut c_void) -> *mut c_void {
    Box::into_raw(Box::new(unsafe { &*(f as *const SnapMaMomentum) }.create())) as *mut c_void
}

#[unsafe(no_mangle)]
pub extern "C" fn destroy_signal_factory(f: *mut c_void) {
    if !f.is_null() {
        unsafe {
            drop(Box::from_raw(f as *mut SnapMaMomentum));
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
}

#[cfg(test)]
mod tests {
    use super::*;

    /// UTC 02:00 = 北京时间 10:00（连续竞价内），便于跨日测试。
    const TS0: i64 = 2 * 3600 * NS_PER_SEC;

    #[test]
    fn price_memory_is_bounded_and_resets_across_days() {
        let mut s = SnapMaMomentum::new();
        let ts0 = TS0;
        for i in 0..5000 {
            s.roll_day(ts0 + i as i64 * BAR_NS);
            s.push_price(10.0 + (i % 97) as f64 * 0.001);
        }
        assert!(s.ring.len() <= KEEP, "ring must stay bounded");
        assert_eq!(s.count, 5000);
        assert!(s.ema_init);

        // 次日首个事件：全部当日状态重置，价格缓冲释放。
        s.roll_day(ts0 + DAY_NS);
        assert_eq!(s.count, 0);
        assert_eq!(s.sum, 0.0);
        assert!(s.ring.is_empty());
        assert_eq!(s.limit_fixed, 0);
        assert!(!s.ema_init);
        assert!(s.early_first.is_empty());
    }

    #[test]
    fn online_ema_and_mean_equal_full_recompute() {
        let seq: Vec<f64> = (0..3000)
            .map(|i| 10.0 + ((i * 37 % 101) as f64) * 0.01)
            .collect();
        let mut s = SnapMaMomentum::new();
        for &p in &seq {
            s.push_price(p);
        }
        let n = seq.len();
        for (k, &(_, w)) in WINDOWS.iter().enumerate() {
            let alpha = 2.0 / (w as f64 + 1.0);
            let mut want = seq[0];
            for &v in &seq[1..] {
                want = alpha * v + (1.0 - alpha) * want;
            }
            assert!((s.ema[k] - want).abs() <= 1e-9 * want.abs().max(1.0));
            let want_mean: f64 = seq[n - w..].iter().sum::<f64>() / (w as f64);
            let ring: Vec<f64> = s.ring.iter().copied().collect();
            let got_mean: f64 = ring[ring.len() - w..].iter().sum::<f64>() / (w as f64);
            assert!((got_mean - want_mean).abs() <= 1e-12 * want_mean.abs().max(1.0));
        }
        let want_all: f64 = seq.iter().sum::<f64>() / (n as f64);
        assert!((s.sum / (n as f64) - want_all).abs() <= 1e-12 * want_all.abs().max(1.0));
    }

    #[test]
    fn early_buffer_keeps_earliest_touch_per_price_level() {
        let mut s = SnapMaMomentum::new();
        s.note_early(1_000, 10.00);
        s.note_early(2_000, 10.00);
        s.note_early(1_500, 9.99);
        assert_eq!(s.early_first.len(), 2);
        assert_eq!(s.early_first[&price_to_fixed(10.00)], 1_000);
        assert_eq!(s.early_first[&price_to_fixed(9.99)], 1_500);
    }

    #[test]
    fn ret_lag_uses_ring_tail_after_eviction() {
        let mut s = SnapMaMomentum::new();
        let n = 3000usize;
        for i in 0..n {
            s.push_price(10.0 + i as f64 * 0.0001);
        }
        let ring: Vec<f64> = s.ring.iter().copied().collect();
        assert_eq!(ring.len(), KEEP);
        let last = *ring.last().unwrap();
        for &(_, w) in WINDOWS.iter() {
            let got = last / ring[ring.len() - 1 - w] - 1.0;
            let want = (10.0 + (n - 1) as f64 * 0.0001) / (10.0 + (n - 1 - w) as f64 * 0.0001) - 1.0;
            assert!((got - want).abs() <= 1e-15 * want.abs().max(1.0));
        }
    }
}