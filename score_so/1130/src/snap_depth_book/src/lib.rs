//! §4.8 订单簿 / 十档 — 原生 hlib 逐事件流式实现。
//!
//! 每个（交易日, 证券）一个 Signal 实例，按时间顺序消费 3 秒快照（tick）与逐笔成交
//! （transaction）。逐事件推进状态：
//!
//! - 由快照 `high_limit` 记录当日涨停价（平台按昨收×板块涨跌幅派生）；
//! - 首个 `Price == 涨停价` 的成交为触板事件，令 `t0` = 严格大于触板时刻的最小 3 秒整点；
//! - 只用 `Time <= t0` 的有效快照（`Price>0`、`day_ms>=9:25`），跨 `t0` 收敛；
//! - 产出 43 个量（窗口沿用常用 13 个 N，`w=N/3`）：
//!   - `depth_bid.last.at_t0.l1` = BidVolume10_0[-1]；
//!   - `depth_bid_ask.imb.mean.w{N}s` = 窗口内 mean((Σbid10−Σask10)/max(Σbid10+Σask10,1e-9))；
//!   - `depth_bid_total.ratio.w{N}s.clip1` = min(1, TotalBid[-1]/TotalBid[-1−w])；
//!   - `depth_net_total.abs_ratio.w{N}s.clip1` = min(1, abs(Δnet[-1]/Δnet[-1−w]))；
//!   - `bid1_px.ret.w15s/w60s/w180s` = BidPrice10_0[-1]/[-6|−21|−61] − 1。
//!
//! 输出 43 个字段（事件时钟坐标 `ts_event=t0`，仅触板事件输出、不补零）。
//!
//! 内存约定（有界，不随当日快照数或跨日累计增长）：
//! - 最近 `KEEP_BARS = 1201` 根聚合快照环形缓冲 `(imb, TotalBid, Δnet, BidPrice10_0)`
//!   （w3600 的锚点 `[-1−1200]` 需要 1201 根），约 38 KB/实例；
//! - 最后一根 bar 的 `BidVolume10_0`；涨停价未知时按「成交价 → 最早时间」压缩暂存首触候选；
//! - 跨交易日由 `roll_day` 重置全部状态；收敛输出后立即释放缓冲。
//!
//! 计算语义：`order_sensitive=true`（t0 取首个触板成交）、
//! `stateful_per_event=true`（聚合快照序列是后续事件计算的必要输入）、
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
const OPEN_DAY_MS: i64 = 33_900_000; // 09:25:00

/// 聚合快照环形缓冲容量：w3600 需要最后 1201 根（锚点 `[-1−1200]`）。
const KEEP_BARS: usize = 1201;
/// 涨停价未知时按价位压缩暂存的首触候选上限（仅防御异常行情）。
const EARLY_LEVEL_CAP: usize = 65_536;
/// `imb` 分母下限。
const IMB_DEN_MIN: f64 = 1e-9;

/// 窗口类 `w{N}s` 的常用 13 个 N 与对应根数 `w=N/3`。
const WINDOWS_S: [(i64, usize); 13] = [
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

/// `bid1_px.ret` 固定 15/60/180 秒窗口与对应根数。
const BID1_RET_S: [(i64, usize); 3] = [(15, 5), (60, 20), (180, 60)];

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

/// 每根有效 3 秒 bar 预计算的四个聚合量。
#[derive(Clone, Copy)]
struct BarAgg {
    /// (Σbid10 − Σask10) / max(Σbid10 + Σask10, 1e-9)
    imb: f64,
    /// TotalBidVolume
    tot_bid: f64,
    /// TotalBidVolume − TotalAskVolume
    dnet: f64,
    /// BidPrice10_0（买一价）
    bid1: f64,
}

/// `min(1, num/den)`；分母为 0 时按 numpy 除法语义：`0/0` → NaN，`x/0` → 1。
#[inline]
fn clip_ratio(num: f64, den: f64) -> f64 {
    if den == 0.0 {
        return if num == 0.0 { f64::NAN } else { 1.0 };
    }
    (num / den).min(1.0)
}

/// `min(1, abs(num/den))`；先取绝对值。分母为 0 时：`0/0` → NaN，`x/0` → 1。
#[inline]
fn clip_abs_ratio(num: f64, den: f64) -> f64 {
    if den == 0.0 {
        return if num == 0.0 { f64::NAN } else { 1.0 };
    }
    (num / den).abs().min(1.0)
}

#[derive(Clone)]
struct SnapDepthBook {
    /// 当前交易日序号（`i64::MIN` 表示尚未初始化）。
    day: i64,
    /// 当日涨停价（分）；0 表示尚未由快照取得。
    limit_fixed: i64,
    /// 涨停价未知时暂存的成交价（分）→ 该价位最早成交时间，用于首触检测。
    early_first: BTreeMap<i64, i64>,
    /// 最近 KEEP_BARS 根聚合快照。
    ring: VecDeque<BarAgg>,
    /// 最后一根 bar 的 BidVolume10_0（买一挂量）。
    last_bid_vol1: f64,
    /// 首触后右对齐 3 秒的决策时点。
    t0_ns: Option<i64>,
    /// 是否已见到 `ts >= t0` 的有效快照。
    saw_snap_ge_t0: bool,
    /// 已产出结果。
    done: bool,
    /// 上次滚动 emit 的 10 秒桶号（`i64::MIN` = 还没 emit 过）。
    last_emit_bk: i64,
}

impl SnapDepthBook {
    fn new() -> Self {
        Self {
            day: i64::MIN,
            limit_fixed: 0,
            early_first: BTreeMap::new(),
            ring: VecDeque::with_capacity(KEEP_BARS),
            last_bid_vol1: f64::NAN,
            t0_ns: None,
            saw_snap_ge_t0: false,
            done: false,
            last_emit_bk: i64::MIN,
        }
    }

    fn from_json(_json: &str) -> Self {
        Self::new()
    }

    /// 跨交易日重置全部当日状态，释放缓冲。
    fn reset_day(&mut self) {
        self.limit_fixed = 0;
        self.early_first.clear();
        self.ring.clear();
        self.ring.shrink_to_fit();
        self.last_bid_vol1 = f64::NAN;
        self.t0_ns = None;
        self.saw_snap_ge_t0 = false;
        self.done = false;
    }

    fn roll_day(&mut self, ts: i64) {
        let d = day_index(ts);
        if d != self.day {
            self.reset_day();
            self.day = d;
        }
    }

    /// 涨停价未知时记录成交价位的最早时间（按价位压缩）。
    fn note_early(&mut self, ts: i64, px: f64) {
        let f = price_to_fixed(px);
        if f == 0 || self.early_first.contains_key(&f) {
            return;
        }
        if self.early_first.len() < EARLY_LEVEL_CAP {
            self.early_first.insert(f, ts);
        }
    }

    fn set_t0(&mut self, t0: i64) {
        if self.t0_ns.is_none() {
            self.t0_ns = Some(t0);
        }
    }

    /// 用原始聚合量追加一根 bar（单元测试与 `push_bar` 共用）。
    fn push_bar_raw(
        &mut self,
        sb: f64,
        sa: f64,
        tot_bid: f64,
        tot_ask: f64,
        bid1: f64,
        bidvol1: f64,
    ) {
        let den = (sb + sa).max(IMB_DEN_MIN);
        if self.ring.len() == KEEP_BARS {
            self.ring.pop_front();
        }
        self.ring.push_back(BarAgg {
            imb: (sb - sa) / den,
            tot_bid,
            dnet: tot_bid - tot_ask,
            bid1,
        });
        self.last_bid_vol1 = bidvol1;
    }

    /// 由快照计算并追加一根聚合 bar。
    fn push_bar(&mut self, tick: &Tick) {
        let sb: f64 = tick.bid_volume.iter().map(|&v| v as f64).sum();
        let sa: f64 = tick.ask_volume.iter().map(|&v| v as f64).sum();
        self.push_bar_raw(
            sb,
            sa,
            tick.total_bid_vol as f64,
            tick.total_ask_vol as f64,
            tick.bid_price[0],
            tick.bid_volume[0] as f64,
        );
    }

    /// 计算 43 个字段（顺序与输出清单一致）。
    fn compute_values(&self) -> Vec<(String, f64)> {
        let nan = f64::NAN;
        let n = self.ring.len();
        let mut out = Vec::with_capacity(43);

        // 买一挂量：最后一根 bar 的 BidVolume10_0。
        out.push((
            "snap_depth_bid_last_at_t0_l1".to_string(),
            if n == 0 { nan } else { self.last_bid_vol1 },
        ));

        for &(ws, w) in WINDOWS_S.iter() {
            // 十档买卖失衡：窗口内均值（不足 w 时按可用 bar）。
            let mean = if n == 0 {
                nan
            } else {
                let m = w.min(n);
                let mut s = 0.0;
                for e in self.ring.iter().rev().take(m) {
                    s += e.imb;
                }
                s / m as f64
            };
            out.push((
                format!("snap_depth_bid_ask_imb_mean_w{}s", ws),
                mean,
            ));

            // 总买量比值：要求 n > w，clip1。
            let ratio = if n > w {
                clip_ratio(self.ring[n - 1].tot_bid, self.ring[n - 1 - w].tot_bid)
            } else {
                nan
            };
            out.push((
                format!("snap_depth_bid_total_ratio_w{}s_clip1", ws),
                ratio,
            ));

            // 净买卖总量绝对比值：要求 n > w，先取绝对值再 clip1。
            let abs_ratio = if n > w {
                clip_abs_ratio(self.ring[n - 1].dnet, self.ring[n - 1 - w].dnet)
            } else {
                nan
            };
            out.push((
                format!("snap_depth_net_total_abs_ratio_w{}s_clip1", ws),
                abs_ratio,
            ));
        }

        // 买一价涨速：固定 15/60/180 秒。
        for &(ws, w) in BID1_RET_S.iter() {
            let v = if n > w {
                let cur = self.ring[n - 1].bid1;
                let anchor = self.ring[n - 1 - w].bid1;
                if anchor > 0.0 {
                    cur / anchor - 1.0
                } else {
                    nan
                }
            } else {
                nan
            };
            out.push((format!("snap_bid1_px_ret_w{}s", ws), v));
        }

        debug_assert_eq!(out.len(), 43);
        out
    }

    /// 收敛：计算 43 个字段并输出。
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
        self.last_bid_vol1 = f64::NAN;
    }
}

impl Signal for SnapDepthBook {
    fn name(&self) -> &str {
        "snap_depth_book"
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
                    self.set_t0(right_align_3s(ts));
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
                // t0 之后的 bar 不参与；<=t0 的 bar 已到齐，收敛。
                self.saw_snap_ge_t0 = true;
                self.finalize(ctx);
                return;
            }
            if tick.data_time >= t0 {
                self.saw_snap_ge_t0 = true;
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
        if t.is_szse_cancel() || t.price <= 0.0 {
            return;
        }
        if day_ms(t.data_time) < OPEN_DAY_MS {
            return;
        }

        if let Some(t0) = self.t0_ns {
            // t0 已定：成交不再进入计算；越过 t0 时收敛（等待 t0 快照先到齐）。
            if t.data_time > t0 && self.saw_snap_ge_t0 {
                self.finalize(ctx);
            }
            return;
        }

        if self.limit_fixed == 0 {
            self.note_early(t.data_time, t.price);
            return;
        }
        if price_to_fixed(t.price) == self.limit_fixed {
            self.set_t0(right_align_3s(t.data_time));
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

impl_signal_factory!(SnapDepthBook);

#[unsafe(no_mangle)]
pub extern "C" fn create_signal_factory(p: *const c_char) -> *mut c_void {
    let json = if p.is_null() {
        "{}"
    } else {
        unsafe { CStr::from_ptr(p) }.to_str().unwrap_or("{}")
    };
    Box::into_raw(Box::new(SnapDepthBook::from_json(json))) as *mut c_void
}

#[unsafe(no_mangle)]
pub extern "C" fn factory_create_signal(f: *mut c_void) -> *mut c_void {
    Box::into_raw(Box::new(unsafe { &*(f as *const SnapDepthBook) }.create())) as *mut c_void
}

#[unsafe(no_mangle)]
pub extern "C" fn destroy_signal_factory(f: *mut c_void) {
    if !f.is_null() {
        unsafe {
            drop(Box::from_raw(f as *mut SnapDepthBook));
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

    #[derive(Clone, Copy)]
    struct RawBar {
        sb: f64,
        sa: f64,
        tb: f64,
        ta: f64,
        b1: f64,
        bv1: f64,
    }

    /// 独立参考实现：按附件公式逐条计算 43 个字段（含逐窗退化规则）。
    fn reference_values(bars: &[RawBar]) -> Vec<(String, f64)> {
        let n = bars.len();
        let nan = f64::NAN;
        let mut out = Vec::with_capacity(43);

        out.push((
            "snap_depth_bid_last_at_t0_l1".to_string(),
            if n == 0 { nan } else { bars[n - 1].bv1 },
        ));
        for &(ws, w) in WINDOWS_S.iter() {
            let mean = if n == 0 {
                nan
            } else {
                let m = w.min(n);
                let mut s = 0.0;
                for b in &bars[n - m..] {
                    let den = (b.sb + b.sa).max(IMB_DEN_MIN);
                    s += (b.sb - b.sa) / den;
                }
                s / m as f64
            };
            out.push((format!("snap_depth_bid_ask_imb_mean_w{}s", ws), mean));

            let ratio = if n > w {
                let cur = bars[n - 1].tb;
                let ago = bars[n - 1 - w].tb;
                if ago == 0.0 {
                    if cur == 0.0 { nan } else { 1.0 }
                } else {
                    (cur / ago).min(1.0)
                }
            } else {
                nan
            };
            out.push((
                format!("snap_depth_bid_total_ratio_w{}s_clip1", ws),
                ratio,
            ));

            let abs_ratio = if n > w {
                let cur = bars[n - 1].tb - bars[n - 1].ta;
                let ago = bars[n - 1 - w].tb - bars[n - 1 - w].ta;
                if ago == 0.0 {
                    if cur == 0.0 { nan } else { 1.0 }
                } else {
                    (cur / ago).abs().min(1.0)
                }
            } else {
                nan
            };
            out.push((
                format!("snap_depth_net_total_abs_ratio_w{}s_clip1", ws),
                abs_ratio,
            ));
        }
        for &(ws, w) in BID1_RET_S.iter() {
            let v = if n > w && bars[n - 1 - w].b1 > 0.0 {
                bars[n - 1].b1 / bars[n - 1 - w].b1 - 1.0
            } else {
                nan
            };
            out.push((format!("snap_bid1_px_ret_w{}s", ws), v));
        }
        out
    }

    /// 确定性构造带零分母/零买一价的聚合序列。
    fn raw_series(count: usize) -> Vec<RawBar> {
        let mut v = Vec::with_capacity(count);
        for i in 0..count {
            let sb = if i % 37 == 0 {
                0.0
            } else {
                100.0 + ((i * 37) % 500) as f64
            };
            let sa = if i % 53 == 0 {
                0.0
            } else {
                80.0 + ((i * 23) % 400) as f64
            };
            let tb = ((i * 71) % 2000) as f64;
            let ta = ((i * 29) % 1500) as f64;
            let b1 = if i % 61 == 0 {
                0.0
            } else {
                9.9 + ((i * 13) % 30) as f64 * 0.01
            };
            let bv1 = (i % 1000) as f64;
            v.push(RawBar {
                sb,
                sa,
                tb,
                ta,
                b1,
                bv1,
            });
        }
        v
    }

    fn feed(bars: &[RawBar]) -> SnapDepthBook {
        let mut s = SnapDepthBook::new();
        s.roll_day(TS0);
        for b in bars {
            s.push_bar_raw(b.sb, b.sa, b.tb, b.ta, b.b1, b.bv1);
        }
        s
    }

    fn assert_same(got: &[(String, f64)], want: &[(String, f64)], ctx: &str) {
        assert_eq!(got.len(), want.len(), "{ctx}: field count");
        assert_eq!(got.len(), 43, "{ctx}: 43 fields");
        for ((gn, g), (wn, w)) in got.iter().zip(want.iter()) {
            assert_eq!(gn, wn, "{ctx}: field name");
            match (g.is_nan(), w.is_nan()) {
                (true, true) => {}
                (false, false) => assert!(
                    (g - w).abs() < 1e-12,
                    "{ctx}: {gn} got {g} want {w}"
                ),
                _ => panic!("{ctx}: NaN mismatch {gn}: got {g} want {w}"),
            }
        }
    }

    /// UTC 02:00 = 北京时间 10:00。
    const TS0: i64 = 2 * 3600 * NS_PER_SEC;

    #[test]
    fn matches_reference_for_all_fields() {
        let bars = raw_series(1401);
        let s = feed(&bars);
        assert_same(&s.compute_values(), &reference_values(&bars), "full");
    }

    #[test]
    fn ring_cap_keeps_1201_bars() {
        let bars = raw_series(2000);
        let s = feed(&bars);
        assert_eq!(s.ring.len(), KEEP_BARS);
        // 大窗口仍与「最后 1201 根」参考一致
        assert_same(
            &s.compute_values(),
            &reference_values(&bars[bars.len() - KEEP_BARS..]),
            "cap",
        );
    }

    #[test]
    fn imb_is_window_mean_not_instant() {
        // 最后 1 根 imb=1，其余 0：w3s 均值=1，w30s（10 根）均值=0.1。
        let mut bars = Vec::new();
        for _ in 0..9 {
            bars.push(RawBar { sb: 100.0, sa: 100.0, tb: 1.0, ta: 1.0, b1: 10.0, bv1: 1.0 });
        }
        bars.push(RawBar { sb: 200.0, sa: 0.0, tb: 1.0, ta: 1.0, b1: 10.0, bv1: 1.0 });
        let s = feed(&bars);
        let got = s.compute_values();
        // 窗口字段布局：[0]=买一挂量，此后每窗 (imb, ratio, abs_ratio)
        assert!((got[1].1 - 1.0).abs() < 1e-12, "w3s {}", got[1].1);
        assert!((got[10].1 - 0.1).abs() < 1e-12, "w30s {}", got[10].1);
        // 不是 t0 瞬时值
        assert!(got[10].1 < 0.5);
    }

    #[test]
    fn ratio_clips_and_uses_anchor() {
        let mut bars = Vec::new();
        bars.push(RawBar { sb: 100.0, sa: 100.0, tb: 100.0, ta: 100.0, b1: 10.0, bv1: 1.0 });
        bars.push(RawBar { sb: 100.0, sa: 100.0, tb: 150.0, ta: 100.0, b1: 10.0, bv1: 1.0 });
        let s = feed(&bars);
        let got = s.compute_values();
        // w3s（w=1）：ratio = 150/100=1.5 → clip 1
        assert!((got[2].1 - 1.0).abs() < 1e-12, "ratio {}", got[2].1);
        // abs_ratio = 50/0? dnet_ago=0, dnet_now=50 → 1
        assert!((got[3].1 - 1.0).abs() < 1e-12, "abs {}", got[3].1);

        // 总买量 +5% 被截断到 1；净总量 1000→950 → 0.95 不截断
        let mut bars2 = Vec::new();
        bars2.push(RawBar { sb: 100.0, sa: 100.0, tb: 1000.0, ta: 0.0, b1: 10.0, bv1: 1.0 });
        bars2.push(RawBar { sb: 100.0, sa: 100.0, tb: 1050.0, ta: 100.0, b1: 10.0, bv1: 1.0 });
        let s2 = feed(&bars2);
        let got2 = s2.compute_values();
        assert!((got2[2].1 - 1.0).abs() < 1e-12); // 1050/1000 截断
        assert!((got2[3].1 - 0.95).abs() < 1e-12, "abs small {}", got2[3].1);
    }

    #[test]
    fn abs_ratio_takes_absolute_value() {
        // dnet 由 -100 变为 -50：abs(-50/-100)=0.5（不取绝对值会是负数）
        let mut bars = Vec::new();
        bars.push(RawBar { sb: 100.0, sa: 100.0, tb: 1000.0, ta: 1100.0, b1: 10.0, bv1: 1.0 });
        bars.push(RawBar { sb: 100.0, sa: 100.0, tb: 1000.0, ta: 1050.0, b1: 10.0, bv1: 1.0 });
        let s = feed(&bars);
        let got = s.compute_values();
        assert!((got[3].1 - 0.5).abs() < 1e-12, "abs_ratio {}", got[3].1);
        assert!(got[3].1 >= 0.0);
    }

    #[test]
    fn zero_denominator_semantics() {
        // 总买量：锚点 0、现值 300 → 1；两者都 0 → NaN
        let mut a = Vec::new();
        a.push(RawBar { sb: 1.0, sa: 1.0, tb: 0.0, ta: 0.0, b1: 10.0, bv1: 1.0 });
        a.push(RawBar { sb: 1.0, sa: 1.0, tb: 300.0, ta: 0.0, b1: 10.0, bv1: 1.0 });
        let got = feed(&a).compute_values();
        assert!((got[2].1 - 1.0).abs() < 1e-12);
        // dnet：锚点 0、现值 300 → 1
        assert!((got[3].1 - 1.0).abs() < 1e-12);

        let mut b = Vec::new();
        b.push(RawBar { sb: 1.0, sa: 1.0, tb: 0.0, ta: 0.0, b1: 10.0, bv1: 1.0 });
        b.push(RawBar { sb: 1.0, sa: 1.0, tb: 0.0, ta: 0.0, b1: 10.0, bv1: 1.0 });
        let got = feed(&b).compute_values();
        assert!(got[2].1.is_nan(), "0/0 ratio");
        assert!(got[3].1.is_nan(), "0/0 abs_ratio");
    }

    #[test]
    fn bid1_ret_edge_cases() {
        // 分母为 0 → NaN；窗口不足 → NaN
        let mut bars = Vec::new();
        bars.push(RawBar { sb: 1.0, sa: 1.0, tb: 1.0, ta: 1.0, b1: 0.0, bv1: 1.0 });
        bars.push(RawBar { sb: 1.0, sa: 1.0, tb: 1.0, ta: 1.0, b1: 10.0, bv1: 1.0 });
        let got = feed(&bars).compute_values();
        let idx15 = 1 + 13 * 3;
        assert!(got[idx15].1.is_nan(), "bid1 denom 0");
        assert!(got[idx15 + 1].1.is_nan(), "w60s insufficient");
        assert!(got[idx15 + 2].1.is_nan(), "w180s insufficient");

        // 正常值：w15s 需要 6 根；用 10 根，[-6] 为第 5 根
        let mut bars2: Vec<RawBar> = (0..10)
            .map(|i| RawBar { sb: 1.0, sa: 1.0, tb: 1.0, ta: 1.0, b1: 10.0 + i as f64 * 0.1, bv1: 1.0 })
            .collect();
        bars2[4].b1 = 10.0;
        bars2[9].b1 = 11.0;
        let got2 = feed(&bars2).compute_values();
        assert!((got2[idx15].1 - 0.1).abs() < 1e-12, "w15s {}", got2[idx15].1);
    }

    #[test]
    fn windows_require_more_than_w_bars() {
        // n = w 时比值类必须 NaN；imb 用可用 bar。
        let bars: Vec<RawBar> = (0..10)
            .map(|_| RawBar { sb: 3.0, sa: 1.0, tb: 100.0, ta: 100.0, b1: 10.0, bv1: 1.0 })
            .collect();
        let got = feed(&bars).compute_values();
        // w30s 的 w=10，n=10 → ratio/abs_ratio NaN
        let base = 1 + 3 * 3; // 第 4 个窗口（N=30）的 imb 下标
        assert!((got[base].1 - 0.5).abs() < 1e-12);
        assert!(got[base + 1].1.is_nan(), "n==w ratio");
        assert!(got[base + 2].1.is_nan(), "n==w abs_ratio");
        // 更小窗口 w9s（w=3）n>w → 有值
        assert!(!got[4 + 1].1.is_nan(), "w9s ratio");
    }

    #[test]
    fn imb_uses_available_bars_when_short() {
        let bars = vec![
            RawBar { sb: 3.0, sa: 1.0, tb: 1.0, ta: 1.0, b1: 10.0, bv1: 1.0 },
            RawBar { sb: 1.0, sa: 3.0, tb: 1.0, ta: 1.0, b1: 10.0, bv1: 1.0 },
        ];
        let got = feed(&bars).compute_values();
        // w3s（w=1）只取最后一根 = -0.5
        assert!((got[1].1 + 0.5).abs() < 1e-12, "w3s {}", got[1].1);
        // w3600s（w=1200）按可用两根均值 = 0
        assert!(got[1 + 12 * 3].1.abs() < 1e-12);
    }

    #[test]
    fn depth_bid_last_is_last_bar_value() {
        let mut bars = Vec::new();
        for (i, bv) in [5.0, 7.0, 9.0].iter().enumerate() {
            bars.push(RawBar {
                sb: 1.0,
                sa: 1.0,
                tb: 1.0 + i as f64,
                ta: 1.0,
                b1: 10.0,
                bv1: *bv,
            });
        }
        let got = feed(&bars).compute_values();
        assert!((got[0].1 - 9.0).abs() < 1e-12, "last bid vol {}", got[0].1);
        // 多日累计 3000 根后仍取最后一根
        let bars2: Vec<RawBar> = (0..3000)
            .map(|i| RawBar { sb: 1.0, sa: 1.0, tb: 1.0, ta: 1.0, b1: 10.0, bv1: (i % 77) as f64 })
            .collect();
        let got2 = feed(&bars2).compute_values();
        assert!((got2[0].1 - 73.0).abs() < 1e-12, "last bid vol {}", got2[0].1);
    }

    #[test]
    fn value_ranges_are_respected() {
        let bars = raw_series(800);
        let got = feed(&bars).compute_values();
        for (name, v) in got.iter() {
            if v.is_nan() {
                continue;
            }
            assert!(v.is_finite(), "{name} = {v}");
            if name.contains("imb_mean") {
                assert!(*v >= -1.0 && *v <= 1.0, "{name} = {v}");
            } else if name.contains("clip1") {
                assert!(*v >= 0.0 && *v <= 1.0, "{name} = {v}");
            } else if name.as_str() == "snap_depth_bid_last_at_t0_l1" {
                assert!(*v >= 0.0, "{name} = {v}");
            }
        }
    }

    #[test]
    fn buffers_are_bounded_and_reset_across_days() {
        let mut s = SnapDepthBook::new();
        for i in 0..3000i64 {
            let ts = TS0 + i * 3 * NS_PER_SEC;
            s.roll_day(ts);
            s.push_bar_raw(1.0, 2.0, 3.0, 4.0, 10.0, 5.0);
            if i % 100 == 0 {
                s.note_early(ts, 11.0);
            }
        }
        assert!(s.ring.len() <= KEEP_BARS);
        assert!(s.ring.len() == KEEP_BARS);
        s.roll_day(TS0 + 2 * DAY_NS);
        assert!(s.ring.is_empty());
        assert!(s.early_first.is_empty());
        assert_eq!(s.limit_fixed, 0);
        assert_eq!(s.t0_ns, None);
        assert!(s.last_bid_vol1.is_nan());
    }

    #[test]
    fn compute_values_names_are_unique_and_complete() {
        let got = feed(&raw_series(10)).compute_values();
        let mut names: Vec<&str> = got.iter().map(|e| e.0.as_str()).collect();
        names.sort_unstable();
        names.dedup();
        assert_eq!(names.len(), 43);
        assert!(names.contains(&"snap_bid1_px_ret_w180s"));
        assert!(names.contains(&"snap_depth_net_total_abs_ratio_w3600s_clip1"));
    }
}