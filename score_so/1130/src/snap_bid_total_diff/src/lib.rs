//! §4.10 有效买量变化（snap）— 原生 hlib 逐事件流式实现。
//!
//! 每个（交易日, 证券）一个 Signal 实例，按时间顺序消费 3 秒快照与逐笔成交：
//!
//! - 由快照 `high_limit` 记录当日涨停价（平台按昨收×板块涨跌幅派生）；
//! - 首个 `Price == 涨停价` 的成交为触板事件，令 `t0` = 严格大于触板时刻的最小 3 秒整点；
//! - 有效快照（bar）：`Price > 0`、`Time_ms >= 09:25:00`、`Time_ms <= t0`；
//! - 序列 `S = TotalBidVolume`（全部买量，含十档外）按时间升序，窗口按 bar 根数：
//!   `w{N}s = 最后 N/3 根 bar`，右端为 `t0`；
//! - 输出 `diff.w{N}s = S[-1] − S[-1−w]`，要求 `n > w`（即 `n >= w+1`），
//!   否则 `NaN`；允许负值，不裁剪；共 4 个字段（N = 9/15/30/60，w = 3/5/10/20）。
//!
//! 输出（事件时钟坐标 `ts_event=t0`，仅触板事件输出、不补零）。
//!
//! 内存约定（有界）：仅保留最近 21 根有效 bar（最大窗口 20 根 + 当前根）；
//! 涨停价未知时按价位压缩暂存首触候选；输出后释放缓冲；跨日自动重置。
//!
//! 计算语义：`order_sensitive=true`（t0 取首个触板成交）、
//! `stateful_per_event=true`（最近 21 根有效 3 秒快照是后续事件的必要输入）、
//! `end_of_day_batchable=false`（输出绑定首个触板时点并在事件流中 emit，未触板不输出）。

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

/// `(窗口秒数, bar 数)`；`w = N/3`。
const WINDOWS: [(i64, usize); 4] = [(9, 3), (15, 5), (30, 10), (60, 20)];
/// 保留最近 21 根有效 3 秒 bar（最大窗口 20 根 + 当前根）。
const KEEP_BARS: usize = 21;
/// 涨停价未知时按价位压缩暂存的首触候选上限（仅防御异常行情）。
const EARLY_LEVEL_CAP: usize = 65_536;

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

#[derive(Clone)]
struct SnapBidTotalDiff {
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
    /// 最近 `KEEP_BARS` 根有效 bar 的全部买量（含十档外）。
    ring: VecDeque<f64>,
}

impl SnapBidTotalDiff {
    fn new() -> Self {
        Self {
            day: i64::MIN,
            limit_fixed: 0,
            early_first: BTreeMap::new(),
            t0_ns: None,
            done: false,
            last_emit_bk: i64::MIN,
            ring: VecDeque::with_capacity(KEEP_BARS),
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
        self.ring.clear();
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

    /// 追加一根有效 bar；超过上限时淘汰最旧一根。
    fn push_bar(&mut self, total_bid: f64) {
        if self.ring.len() == KEEP_BARS {
            self.ring.pop_front();
        }
        self.ring.push_back(total_bid);
    }

    /// 计算 4 个字段（顺序与输出清单一致）。
    fn compute_values(&self) -> Vec<(String, f64)> {
        let n = self.ring.len();
        let mut out = Vec::with_capacity(WINDOWS.len());
        for &(ws, w) in WINDOWS.iter() {
            let v = if n > w {
                self.ring[n - 1] - self.ring[n - 1 - w]
            } else {
                f64::NAN
            };
            out.push((format!("snap_depth_bid_total_diff_w{}s", ws), v));
        }
        debug_assert_eq!(out.len(), 4);
        out
    }

    /// 收敛：计算 4 个字段并输出一次；无首触不输出。
    /// 以 `right` 为窗口右端算一遍并 emit（触板 = t0；滚动 = 现在）。
    fn emit_at(&mut self, ctx: &mut SignalContext, t0: i64) {
        self.early_first.clear();

        let mut sd = SignalData::scalar(self.name(), ctx.symbol, t0, 0.0);
        sd.values.clear();
        for (name, v) in self.compute_values() {
            sd.values.push((name, v));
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
        self.ring.clear();
        self.ring.shrink_to_fit();
    }
}impl Signal for SnapBidTotalDiff {
    fn name(&self) -> &str {
        "snap_bid_total_diff"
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
        self.push_bar(tick.total_bid_vol as f64);
        self.maybe_emit_rolling(ctx, tick.data_time);
    }

    fn on_transaction(&mut self, t: &Transaction, ctx: &mut SignalContext) {
        self.roll_day(t.data_time);
        if self.done || self.t0_ns.is_some() {
            return;
        }
        if t.price <= 0.0 || day_ms(t.data_time) < OPEN_DAY_MS {
            return;
        }
        if self.limit_fixed == 0 {
            self.note_early(t.data_time, price_to_fixed(t.price));
            return;
        }
        if price_to_fixed(t.price) == self.limit_fixed {
            self.set_t0(t.data_time);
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

impl_signal_factory!(SnapBidTotalDiff);

#[unsafe(no_mangle)]
pub extern "C" fn create_signal_factory(p: *const c_char) -> *mut c_void {
    let json = if p.is_null() {
        "{}"
    } else {
        unsafe { CStr::from_ptr(p) }.to_str().unwrap_or("{}")
    };
    Box::into_raw(Box::new(SnapBidTotalDiff::from_json(json))) as *mut c_void
}

#[unsafe(no_mangle)]
pub extern "C" fn factory_create_signal(f: *mut c_void) -> *mut c_void {
    Box::into_raw(Box::new(unsafe { &*(f as *const SnapBidTotalDiff) }.create())) as *mut c_void
}

#[unsafe(no_mangle)]
pub extern "C" fn destroy_signal_factory(f: *mut c_void) {
    if !f.is_null() {
        unsafe {
            drop(Box::from_raw(f as *mut SnapBidTotalDiff));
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
    use market_data_types::{BsFlag, TradeKind};

    const SYM: &str = "000001.sz";
    const LIM: f64 = 10.0;

    /// 北京时间 → 事件纳秒时间戳。
    fn bj(h: i64, m: i64, s: i64, ms: i64) -> i64 {
        (h * 3_600_000 + m * 60_000 + s * 1_000 + ms) * NS_PER_MS - CN_OFFSET_NS
    }

    fn mk_tick(sym: &str, ts: i64, px: f64, lim: f64, tot_bid: i64) -> Tick {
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
            bid_price: [0.0; 10],
            ask_price: [0.0; 10],
            bid_volume: [0; 10],
            ask_volume: [0; 10],
            volume: 0,
            acc_volume: 0,
            turnover: 0.0,
            acc_turnover: 0.0,
            match_items: 0,
            total_bid_vol: tot_bid,
            total_ask_vol: 0,
        }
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

    fn on_tick(s: &mut SnapBidTotalDiff, tick: Tick) {
        let mut buf = Vec::new();
        let mut ctx = SignalContext::new(&tick.symbol, tick.data_time, &mut buf);
        s.on_tick(&tick, &mut ctx);
    }

    fn on_t(s: &mut SnapBidTotalDiff, t: &Transaction) {
        let mut buf = Vec::new();
        let mut ctx = SignalContext::new(&t.symbol, t.data_time, &mut buf);
        s.on_transaction(t, &mut ctx);
    }

    fn stop(s: &mut SnapBidTotalDiff, sym: &str) -> Vec<SignalData> {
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

    fn day0_bar_ts(i: usize) -> i64 {
        bj(9, 25, 0, 0) + (i as i64) * BAR_NS
    }

    /// 09:24 快照给涨停价（Price=0 不成 bar），依次喂入 n 根有效 bar（3 秒间隔，
    /// 值 1000+10i），随后在最后一根之内触发首触。
    fn setup_with_bars(n: usize) -> (SnapBidTotalDiff, i64) {
        let mut s = SnapBidTotalDiff::new();
        on_tick(&mut s, mk_tick(SYM, bj(9, 24, 0, 0), 0.0, LIM, 0));
        for i in 0..n {
            let v = 1000 + 10 * i as i64;
            on_tick(&mut s, mk_tick(SYM, day0_bar_ts(i), LIM, LIM, v));
        }
        let last = if n == 0 { bj(9, 25, 0, 0) } else { day0_bar_ts(n - 1) };
        let touch = last + NS_PER_MS;
        on_t(&mut s, &mk_trd(SYM, touch, LIM));
        (s, right_align_3s(touch))
    }

    #[test]
    fn field_names_and_order() {
        let (mut s, _) = setup_with_bars(21);
        let out = stop(&mut s, SYM);
        assert_eq!(out.len(), 1);
        let names: Vec<&str> = out[0].values.iter().map(|(n, _)| n.as_str()).collect();
        assert_eq!(
            names,
            vec![
                "snap_depth_bid_total_diff_w9s",
                "snap_depth_bid_total_diff_w15s",
                "snap_depth_bid_total_diff_w30s",
                "snap_depth_bid_total_diff_w60s",
            ]
        );
    }fn close(a: f64, b: f64) -> bool {
        (a - b).abs() < 1e-9
    }

    #[test]
    fn windows_map_to_bar_counts() {
        let (mut s, _) = setup_with_bars(21);
        let out = stop(&mut s, SYM);
        assert!(close(get(&out[0], "snap_depth_bid_total_diff_w9s"), 30.0));
        assert!(close(get(&out[0], "snap_depth_bid_total_diff_w15s"), 50.0));
        assert!(close(get(&out[0], "snap_depth_bid_total_diff_w30s"), 100.0));
        assert!(close(get(&out[0], "snap_depth_bid_total_diff_w60s"), 200.0));
    }

    #[test]
    fn n_must_exceed_w() {
        let (mut s3, _) = setup_with_bars(3);
        let o3 = stop(&mut s3, SYM);
        for f in [
            "snap_depth_bid_total_diff_w9s",
            "snap_depth_bid_total_diff_w15s",
            "snap_depth_bid_total_diff_w30s",
            "snap_depth_bid_total_diff_w60s",
        ] {
            assert!(get(&o3[0], f).is_nan(), "{f} should be NaN at n=3");
        }

        let (mut s4, _) = setup_with_bars(4);
        let o4 = stop(&mut s4, SYM);
        assert!(close(get(&o4[0], "snap_depth_bid_total_diff_w9s"), 30.0));
        assert!(get(&o4[0], "snap_depth_bid_total_diff_w15s").is_nan());

        let (mut s6, _) = setup_with_bars(6);
        let o6 = stop(&mut s6, SYM);
        assert!(close(get(&o6[0], "snap_depth_bid_total_diff_w9s"), 30.0));
        assert!(close(get(&o6[0], "snap_depth_bid_total_diff_w15s"), 50.0));
        assert!(get(&o6[0], "snap_depth_bid_total_diff_w30s").is_nan());

        let (mut s11, _) = setup_with_bars(11);
        let o11 = stop(&mut s11, SYM);
        assert!(close(get(&o11[0], "snap_depth_bid_total_diff_w30s"), 100.0));
        assert!(get(&o11[0], "snap_depth_bid_total_diff_w60s").is_nan());
    }

    #[test]
    fn twenty_one_bars_needed_for_w60s() {
        let (mut s20, _) = setup_with_bars(20);
        let o20 = stop(&mut s20, SYM);
        assert!(get(&o20[0], "snap_depth_bid_total_diff_w60s").is_nan());

        let (mut s21, _) = setup_with_bars(21);
        let o21 = stop(&mut s21, SYM);
        assert!(close(get(&o21[0], "snap_depth_bid_total_diff_w60s"), 200.0));
    }

    #[test]
    fn price_zero_bar_excluded() {
        let mut s = SnapBidTotalDiff::new();
        on_tick(&mut s, mk_tick(SYM, bj(9, 24, 0, 0), 0.0, LIM, 0));
        for i in 0..4 {
            on_tick(&mut s, mk_tick(SYM, day0_bar_ts(i), LIM, LIM, 10 * (i as i64 + 1)));
        }
        // 盘中 Price==0 的快照不进入序列。
        on_tick(&mut s, mk_tick(SYM, day0_bar_ts(2), 0.0, LIM, 5_000_000));
        let touch = day0_bar_ts(3) + NS_PER_MS;
        on_t(&mut s, &mk_trd(SYM, touch, LIM));
        let out = stop(&mut s, SYM);
        assert!(close(get(&out[0], "snap_depth_bid_total_diff_w9s"), 30.0));
    }

    #[test]
    fn pre_open_bar_excluded() {
        let mut s = SnapBidTotalDiff::new();
        on_tick(&mut s, mk_tick(SYM, bj(9, 24, 0, 0), 0.0, LIM, 0));
        on_tick(&mut s, mk_tick(SYM, bj(9, 24, 57, 0), 9.9, LIM, 7_777_777));
        for i in 0..4 {
            on_tick(&mut s, mk_tick(SYM, day0_bar_ts(i), LIM, LIM, 10 * (i as i64 + 1)));
        }
        let touch = day0_bar_ts(3) + NS_PER_MS;
        on_t(&mut s, &mk_trd(SYM, touch, LIM));
        let out = stop(&mut s, SYM);
        assert!(close(get(&out[0], "snap_depth_bid_total_diff_w9s"), 30.0));
    }

    #[test]
    fn bar_at_t0_included() {
        let (mut s, t0) = setup_with_bars(6);
        on_tick(&mut s, mk_tick(SYM, t0, LIM, LIM, 5_000));
        let out = stop(&mut s, SYM);
        // n=7：最后 5000，3 根前 1030 → 3970；5 根前 1010 → 3990。
        assert!(close(get(&out[0], "snap_depth_bid_total_diff_w9s"), 3970.0));
        assert!(close(get(&out[0], "snap_depth_bid_total_diff_w15s"), 3990.0));
    }

    #[test]
    fn bars_after_t0_excluded() {
        let (mut s, t0) = setup_with_bars(21);
        let before = s.compute_values();
        on_tick(&mut s, mk_tick(SYM, t0 + BAR_NS, LIM, LIM, 9_999_999));
        let after = s.compute_values();
        for ((name, a), (_, b)) in before.iter().zip(after.iter()) {
            assert!((a - b).abs() < 1e-9, "{name}");
        }
        assert_eq!(s.ring.len(), KEEP_BARS);
        let out = stop(&mut s, SYM);
        assert!(close(get(&out[0], "snap_depth_bid_total_diff_w60s"), 200.0));
    }

    #[test]
    fn negative_diff_kept() {
        let mut s = SnapBidTotalDiff::new();
        on_tick(&mut s, mk_tick(SYM, bj(9, 24, 0, 0), 0.0, LIM, 0));
        for i in 0..6 {
            on_tick(&mut s, mk_tick(SYM, day0_bar_ts(i), LIM, LIM, 1000 - 10 * i as i64));
        }
        let touch = day0_bar_ts(5) + NS_PER_MS;
        on_t(&mut s, &mk_trd(SYM, touch, LIM));
        let out = stop(&mut s, SYM);
        assert!(close(get(&out[0], "snap_depth_bid_total_diff_w9s"), -30.0));
        assert!(close(get(&out[0], "snap_depth_bid_total_diff_w15s"), -50.0));
    }

    #[test]
    fn ring_kept_at_21_bars() {
        let (mut s, _) = setup_with_bars(100);
        assert_eq!(s.ring.len(), KEEP_BARS);
        let out = stop(&mut s, SYM);
        assert!(close(get(&out[0], "snap_depth_bid_total_diff_w9s"), 30.0));
        assert!(close(get(&out[0], "snap_depth_bid_total_diff_w15s"), 50.0));
        assert!(close(get(&out[0], "snap_depth_bid_total_diff_w30s"), 100.0));
        assert!(close(get(&out[0], "snap_depth_bid_total_diff_w60s"), 200.0));
    }#[test]
    fn no_touch_no_emit() {
        let mut s = SnapBidTotalDiff::new();
        on_tick(&mut s, mk_tick(SYM, bj(9, 24, 0, 0), 0.0, LIM, 0));
        for i in 0..6 {
            on_tick(&mut s, mk_tick(SYM, day0_bar_ts(i), LIM, LIM, 1000 + 10 * i as i64));
        }
        assert!(stop(&mut s, SYM).is_empty());
    }

    #[test]
    fn limit_unknown_no_emit() {
        let mut s = SnapBidTotalDiff::new();
        for i in 0..6 {
            on_tick(&mut s, mk_tick(SYM, day0_bar_ts(i), LIM, 0.0, 1000 + 10 * i as i64));
        }
        on_t(&mut s, &mk_trd(SYM, bj(9, 26, 0, 0), 12.34));
        assert!(stop(&mut s, SYM).is_empty());
    }

    #[test]
    fn pre_open_touch_ignored() {
        let mut s = SnapBidTotalDiff::new();
        on_tick(&mut s, mk_tick(SYM, bj(9, 24, 0, 0), 0.0, LIM, 0));
        // 09:25 之前的涨停价成交不算触板。
        on_t(&mut s, &mk_trd(SYM, bj(9, 24, 30, 0), LIM));
        assert!(stop(&mut s, SYM).is_empty());
    }

    #[test]
    fn emit_ts_is_right_aligned_t0() {
        let mut s = SnapBidTotalDiff::new();
        on_tick(&mut s, mk_tick(SYM, bj(9, 24, 0, 0), 0.0, LIM, 0));
        // 09:40:01.500 首触 → t0=09:40:03.000
        on_t(&mut s, &mk_trd(SYM, bj(9, 40, 1, 500), LIM));
        let out = stop(&mut s, SYM);
        assert_eq!(out[0].ts_event, bj(9, 40, 3, 0));
        assert_eq!(out[0].symbol, SYM);
    }

    #[test]
    fn emit_once_even_if_stop_twice() {
        let (mut s, _) = setup_with_bars(4);
        assert_eq!(stop(&mut s, SYM).len(), 1);
        assert!(stop(&mut s, SYM).is_empty());
    }

    #[test]
    fn cross_day_reset() {
        let mut s = SnapBidTotalDiff::new();
        on_tick(&mut s, mk_tick(SYM, bj(9, 24, 0, 0), 0.0, LIM, 0));
        for i in 0..6 {
            on_tick(&mut s, mk_tick(SYM, day0_bar_ts(i), LIM, LIM, 1000 + 10 * i as i64));
        }
        on_t(&mut s, &mk_trd(SYM, day0_bar_ts(5) + NS_PER_MS, LIM));
        assert_eq!(stop(&mut s, SYM).len(), 1);

        // 次日：缓冲与状态全部重置，只统计新交易日 4 根 bar。
        let next = DAY_NS;
        on_tick(&mut s, mk_tick(SYM, bj(9, 24, 0, 0) + next, 0.0, LIM, 0));
        for i in 0..4 {
            on_tick(
                &mut s,
                mk_tick(SYM, day0_bar_ts(i) + next, LIM, LIM, 100 * (i as i64 + 1)),
            );
        }
        on_t(&mut s, &mk_trd(SYM, day0_bar_ts(3) + next + NS_PER_MS, LIM));
        let out = stop(&mut s, SYM);
        assert_eq!(out.len(), 1);
        assert!(close(get(&out[0], "snap_depth_bid_total_diff_w9s"), 300.0));
        assert!(get(&out[0], "snap_depth_bid_total_diff_w15s").is_nan());
    }

    #[test]
    fn total_bid_volume_field_used() {
        let mut s = SnapBidTotalDiff::new();
        on_tick(&mut s, mk_tick(SYM, bj(9, 24, 0, 0), 0.0, LIM, 0));
        for i in 0..4 {
            let mut t = mk_tick(SYM, day0_bar_ts(i), LIM, LIM, 1000 + 10 * i as i64);
            // 十档买量与十档内买一挂量不应影响本因子。
            t.bid_volume[0] = 7_777_777;
            t.bid_volume[1] = 6_666_666;
            on_tick(&mut s, t);
        }
        on_t(&mut s, &mk_trd(SYM, day0_bar_ts(3) + NS_PER_MS, LIM));
        let out = stop(&mut s, SYM);
        assert!(close(get(&out[0], "snap_depth_bid_total_diff_w9s"), 30.0));
    }

    #[test]
    fn window_is_bar_count_not_time() {
        // 3 秒快照有缺口时，窗口按有效 bar 根数（不是按时间回看）。
        let ts = [bj(9, 25, 0, 0), bj(9, 25, 21, 0), bj(9, 25, 42, 0), bj(9, 26, 3, 0)];
        let mut s = SnapBidTotalDiff::new();
        on_tick(&mut s, mk_tick(SYM, bj(9, 24, 0, 0), 0.0, LIM, 0));
        for (i, &t) in ts.iter().enumerate() {
            on_tick(&mut s, mk_tick(SYM, t, LIM, LIM, 10 * (i as i64 + 1)));
        }
        on_t(&mut s, &mk_trd(SYM, ts[3] + NS_PER_MS, LIM));
        let out = stop(&mut s, SYM);
        assert!(close(get(&out[0], "snap_depth_bid_total_diff_w9s"), 30.0));
    }
}