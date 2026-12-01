//! §4.6 上涨占比 — 原生 hlib 逐事件流式实现。
//!
//! 每个（交易日, 证券）一个 Signal 实例，按时间顺序消费 3 秒快照（tick）与逐笔成交
//! （transaction）。逐事件推进状态：
//!
//! - 由快照 `high_limit` 记录当日涨停价（平台按昨收×板块涨跌幅派生）；
//! - 首个 `Price == 涨停价` 的成交为触板事件，令 `t0` = 严格大于触板时刻的最小 3 秒整点；
//!   随后越过 `t0`（且已见 `ts>=t0` 快照）时收敛；
//! - 对 `bar ∈ {3,15,30,60}` 秒，按北京时间当日毫秒分桶 `b = ms // (bar*1000)`，
//!   取**每桶第一条**有效快照价（`Price>0`、`day_ms>=9:25`、`ts<=t0`）；
//! - `up_share` = 最近 `k` 个相邻可用桶首价严格上涨的对数 / `k`，`k = min(N, 可用对数)`；
//!   `N ∈ {10,30,70}`。
//!
//! 输出 12 个字段（4 桶宽 × 3 桶数；事件时钟坐标 `ts_event=t0`，仅触板事件输出、不补零）。
//!
//! 内存约定（有界，不随当日快照数或跨日累计增长）：
//! - 每个桶宽只保留最近 `KEEP_BUCKETS = N_max+1 = 71` 个桶首价（更早的桶不可能进入任一 N）；
//! - 涨停价未知时按「成交价 → 最早时间」压缩暂存首触候选（至多 `EARLY_LEVEL_CAP` 个价位）；
//! - 跨交易日由 `roll_day` 重置全部状态；收敛输出后立即释放缓冲。
//!
//! 计算语义：`order_sensitive=true`（t0 取首个触板成交、桶值取桶内首条快照）、
//! `stateful_per_event=true`（桶首价序列是后续事件计算的必要输入）、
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

/// 桶宽（秒），顺序与 `rings` 对齐。
const BAR_SIZES: [i64; 4] = [3, 15, 30, 60];
/// 桶数参数 N。
const NS: [usize; 3] = [10, 30, 70];
/// 每个桶宽保留的桶数上限：`N_max + 1`（N_max=70，需 70 个相邻对数）。
const KEEP_BUCKETS: usize = 71;
/// 涨停价未知时按价位压缩暂存的首触候选上限（正常盘中极少数百，仅防御异常行情）。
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

/// up_share：`vals` 为升序桶首价；取最近 `k=min(N, len-1)` 个相邻严格上涨对数 / k。
/// `len<2` → NaN。
fn up_share_from(vals: &[f64], n: usize) -> f64 {
    let m = vals.len();
    if m < 2 {
        return f64::NAN;
    }
    let k = n.min(m - 1);
    if k == 0 {
        return f64::NAN;
    }
    let mut up = 0usize;
    for i in (m - k)..m {
        if vals[i] > vals[i - 1] {
            up += 1;
        }
    }
    (up as f64) / (k as f64)
}

#[derive(Clone)]
struct SnapPxUpShare {
    /// 当前交易日序号（`i64::MIN` 表示尚未初始化）。
    day: i64,
    /// 当日涨停价（分）；0 表示尚未由快照取得。
    limit_fixed: i64,
    /// 涨停价未知时暂存的成交价（分）→ 该价位最早成交时间，用于首触检测。
    early_first: BTreeMap<i64, i64>,
    /// 每个桶宽的桶首价环形缓冲：(桶索引, 桶内首条快照时间, 桶首价)，升序，≤ KEEP_BUCKETS。
    rings: [VecDeque<(i64, i64, f64)>; 4],
    /// 首触后右对齐 3 秒的决策时点。
    t0_ns: Option<i64>,
    /// 是否已见到 `ts >= t0` 的有效快照。
    saw_snap_ge_t0: bool,
    /// 已产出结果。
    done: bool,
    /// 上次滚动 emit 的 10 秒桶号（`i64::MIN` = 还没 emit 过）。
    last_emit_bk: i64,
}

impl SnapPxUpShare {
    fn new() -> Self {
        Self {
            day: i64::MIN,
            limit_fixed: 0,
            early_first: BTreeMap::new(),
            rings: std::array::from_fn(|_| VecDeque::with_capacity(KEEP_BUCKETS)),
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
        for r in self.rings.iter_mut() {
            r.clear();
            r.shrink_to_fit();
        }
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

    /// 追加一个有效快照：对每个桶宽，仅当进入新桶时记录该桶第一条快照价。
    fn push_snapshot(&mut self, ts: i64, px: f64) {
        let ms = day_ms(ts);
        for (bi, &bar) in BAR_SIZES.iter().enumerate() {
            let idx = ms / (bar * 1000);
            let is_new = match self.rings[bi].back() {
                Some(e) => e.0 != idx,
                None => true,
            };
            if is_new {
                if self.rings[bi].len() == KEEP_BUCKETS {
                    self.rings[bi].pop_front();
                }
                self.rings[bi].push_back((idx, ts, px));
            }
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

    /// 由桶首价缓冲计算 12 个字段（按 `first_ts <= t0` 过滤）。
    fn compute_values(&self, t0: i64) -> Vec<(String, f64)> {
        let mut out = Vec::with_capacity(BAR_SIZES.len() * NS.len());
        for (bi, &bar) in BAR_SIZES.iter().enumerate() {
            let vals: Vec<f64> = self.rings[bi]
                .iter()
                .filter(|e| e.1 <= t0)
                .map(|e| e.2)
                .collect();
            for &n in NS.iter() {
                out.push((
                    format!("snap_px_up_share_{}s_{}bars", bar, n),
                    up_share_from(&vals, n),
                ));
            }
        }
        out
    }

    /// 收敛：计算 12 个字段并输出。
    /// 以 `right` 为窗口右端算一遍并 emit（触板 = t0；滚动 = 现在）。
    fn emit_at(&mut self, ctx: &mut SignalContext, t0: i64) {
        self.early_first.clear();

        let mut sd = SignalData::scalar(self.name(), ctx.symbol, t0, 0.0);
        sd.values.clear();
        for (name, v) in self.compute_values(t0) {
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

    /// 输出后释放缓冲，避免实例长期驻留占内存。
    fn release_buffers(&mut self) {
        for r in self.rings.iter_mut() {
            r.clear();
            r.shrink_to_fit();
        }
    }
}

impl Signal for SnapPxUpShare {
    fn name(&self) -> &str {
        "snap_px_up_share"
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
                // t0 之后的 bar 不参与；<=t0 的 bar 已到齐，收敛。
                self.saw_snap_ge_t0 = true;
                self.finalize(ctx);
                return;
            }
            if tick.data_time >= t0 {
                self.saw_snap_ge_t0 = true;
            }
        }
        self.push_snapshot(tick.data_time, tick.last_price);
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
            // t0 已定：成交不改变桶首价，仅在越过 t0 时收敛。
            if t.data_time > t0 && self.saw_snap_ge_t0 {
                self.finalize(ctx);
            }
            return;
        }

        // t0 未定：涨停价未知时记首触候选；已知且本笔触板则定 t0。
        if self.limit_fixed == 0 {
            self.note_early(t.data_time, t.price);
            return;
        }
        if price_to_fixed(t.price) == self.limit_fixed {
            self.t0_ns = Some(right_align_3s(t.data_time));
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

impl_signal_factory!(SnapPxUpShare);

#[unsafe(no_mangle)]
pub extern "C" fn create_signal_factory(p: *const c_char) -> *mut c_void {
    let json = if p.is_null() {
        "{}"
    } else {
        unsafe { CStr::from_ptr(p) }.to_str().unwrap_or("{}")
    };
    Box::into_raw(Box::new(SnapPxUpShare::from_json(json))) as *mut c_void
}

#[unsafe(no_mangle)]
pub extern "C" fn factory_create_signal(f: *mut c_void) -> *mut c_void {
    Box::into_raw(Box::new(unsafe { &*(f as *const SnapPxUpShare) }.create())) as *mut c_void
}

#[unsafe(no_mangle)]
pub extern "C" fn destroy_signal_factory(f: *mut c_void) {
    if !f.is_null() {
        unsafe {
            drop(Box::from_raw(f as *mut SnapPxUpShare));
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

    /// UTC 02:00 = 北京时间 10:00；每 3 秒一个快照。
    const TS0: i64 = 2 * 3600 * NS_PER_SEC;

    /// 独立参考实现：按附件伪代码逐条提取桶首价并计算 up_share。
    fn reference_up_share(snaps: &[(i64, f64)], bar_ms: i64, n: usize) -> f64 {
        let mut px: Vec<f64> = Vec::new();
        let mut last_b: Option<i64> = None;
        for &(ts, p) in snaps {
            let b = day_ms(ts) / bar_ms;
            if last_b != Some(b) {
                px.push(p);
                last_b = Some(b);
            }
        }
        if px.len() < 2 {
            return f64::NAN;
        }
        let k = n.min(px.len() - 1);
        let mut c = 0usize;
        for i in (px.len() - k)..px.len() {
            if px[i] > px[i - 1] {
                c += 1;
            }
        }
        c as f64 / k as f64
    }

    fn snapshot_series(count: usize, step_s: i64) -> Vec<(i64, f64)> {
        (0..count)
            .map(|i| {
                let ts = TS0 + i as i64 * step_s * NS_PER_SEC;
                // 形成有涨有跌、含相等值的序列
                let px = 10.0 + (((i * 7) % 11) as f64) * 0.01;
                (ts, px)
            })
            .collect()
    }

    #[test]
    fn matches_reference_implementation_for_all_combinations() {
        for step_s in [1i64, 2, 5, 17, 61] {
            let snaps = snapshot_series(900, step_s);
            for (bi, &bar) in BAR_SIZES.iter().enumerate() {
                let mut s = SnapPxUpShare::new();
                s.roll_day(TS0);
                for &(ts, px) in &snaps {
                    s.push_snapshot(ts, px);
                }
                let t0 = snaps.last().unwrap().0;
                let vals = s.compute_values(t0);
                for (ni, &n) in NS.iter().enumerate() {
                    let got = vals[bi * NS.len() + ni].1;
                    let want = reference_up_share(&snaps, bar * 1000, n);
                    match (got.is_nan(), want.is_nan()) {
                        (true, true) => {}
                        (false, false) => assert_eq!(got, want, "bar={bar} n={n} step={step_s}"),
                        _ => panic!("NaN mismatch bar={bar} n={n} step={step_s}"),
                    }
                }
            }
        }
    }

    #[test]
    fn bucket_value_is_first_snapshot_in_bucket() {
        let mut s = SnapPxUpShare::new();
        s.roll_day(TS0);
        // 3 秒桶 [TS0, TS0+3s) 内三张快照，桶值取第一张 10.00
        s.push_snapshot(TS0, 10.00);
        s.push_snapshot(TS0 + NS_PER_SEC, 10.05);
        s.push_snapshot(TS0 + 2 * NS_PER_SEC, 10.09);
        // 下一桶取值 10.05
        s.push_snapshot(TS0 + 3 * NS_PER_SEC, 10.05);
        s.push_snapshot(TS0 + 4 * NS_PER_SEC, 10.11);
        let r = &s.rings[0];
        assert_eq!(r.len(), 2);
        assert_eq!(r[0].2, 10.00);
        assert_eq!(r[1].2, 10.05);
        // 只有 1 个相邻对且上涨 → k=1，up_share=1
        assert_eq!(up_share_from(&[r[0].2, r[1].2], 10), 1.0);
    }

    #[test]
    fn strict_greater_than_excludes_equal() {
        assert_eq!(up_share_from(&[10.0, 10.0], 10), 0.0);
        assert_eq!(up_share_from(&[10.0, 10.0, 10.0], 10), 0.0);
        assert_eq!(up_share_from(&[10.0, 10.01, 10.00], 10), 1.0 / 2.0);
    }

    #[test]
    fn denominator_is_min_of_n_and_available_pairs() {
        // 3 个桶 → 2 个相邻对；N=10 → k=2
        assert_eq!(up_share_from(&[10.0, 10.1, 10.2], 10), 1.0);
        assert_eq!(up_share_from(&[10.0, 10.1, 10.0], 10), 0.5);
        // 单桶 → NaN
        assert!(up_share_from(&[10.0], 10).is_nan());
        assert!(up_share_from(&[], 10).is_nan());
    }

    #[test]
    fn rings_are_bounded_and_reset_across_days() {
        let mut s = SnapPxUpShare::new();
        // 每个桶宽连续 2000 个桶
        for i in 0..2000i64 {
            let ts = TS0 + i * 60 * NS_PER_SEC; // 60s 步长 → 每桶宽都进新桶
            s.roll_day(ts);
            s.push_snapshot(ts, 10.0 + (i % 5) as f64 * 0.01);
        }
        for r in s.rings.iter() {
            assert!(r.len() <= KEEP_BUCKETS);
            assert_eq!(r.len(), KEEP_BUCKETS);
        }
        s.roll_day(TS0 + 2 * DAY_NS);
        for r in s.rings.iter() {
            assert!(r.is_empty());
        }
        assert!(s.early_first.is_empty());
        assert_eq!(s.limit_fixed, 0);
        assert_eq!(s.t0_ns, None);
    }

    #[test]
    fn finalize_filters_buckets_after_t0() {
        let mut s = SnapPxUpShare::new();
        s.roll_day(TS0);
        // 3 秒桶：TS0（10.00）、TS0+3s（10.10）、TS0+6s（10.20）
        s.push_snapshot(TS0, 10.00);
        s.push_snapshot(TS0 + 3 * NS_PER_SEC, 10.10);
        s.push_snapshot(TS0 + 6 * NS_PER_SEC, 10.20);
        // t0 = TS0+3s：只保留前两个桶 → 1 个上涨对，k=1
        let vals = s.compute_values(TS0 + 3 * NS_PER_SEC);
        assert_eq!(vals[0].1, 1.0);
        // t0 更早：只剩一个桶 → NaN
        let vals = s.compute_values(TS0);
        assert!(vals[0].1.is_nan());
    }

    #[test]
    fn early_touch_candidates_keep_earliest() {
        let mut s = SnapPxUpShare::new();
        s.note_early(1_000, 11.00);
        s.note_early(2_000, 11.00);
        s.note_early(1_500, 10.99);
        assert_eq!(s.early_first[&price_to_fixed(11.00)], 1_000);
        assert_eq!(s.early_first.len(), 2);
    }

    #[test]
    fn values_are_on_m_over_k_grid() {
        let snaps = snapshot_series(700, 3);
        let mut s = SnapPxUpShare::new();
        s.roll_day(TS0);
        for &(ts, px) in &snaps {
            s.push_snapshot(ts, px);
        }
        let vals = s.compute_values(snaps.last().unwrap().0);
        assert_eq!(vals.len(), 12);
        for (_, v) in vals {
            if v.is_nan() {
                continue;
            }
            assert!((0.0..=1.0).contains(&v), "value {v} out of [0,1]");
            // m/k 且 k<=70：存在 d<=70 使 v*d 为整数
            let mut ok = false;
            for d in 1..=70usize {
                let x = v * d as f64;
                if (x - x.round()).abs() < 1e-9 {
                    ok = true;
                    break;
                }
            }
            assert!(ok, "value {v} not on m/k grid");
        }
    }
}