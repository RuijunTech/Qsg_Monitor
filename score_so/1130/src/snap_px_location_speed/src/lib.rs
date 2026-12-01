//! §4.7 位置 / 涨速 — 原生 hlib 逐事件流式实现。
//!
//! 每个（交易日, 证券）一个 Signal 实例，按时间顺序消费 3 秒快照（tick）与逐笔成交
//! （transaction）。逐事件推进状态：
//!
//! - 由快照 `high_limit` 记录当日涨停价（平台按昨收×板块涨跌幅派生）；
//! - 首个 `Price == 涨停价` 的成交为触板事件，令 `t0` = 严格大于触板时刻的最小 3 秒整点；
//! - 只保留 `Time <= t0` 的快照价序列 `P`（`Price>0`、`day_ms>=9:25`），跨 `t0` 收敛；
//! - 产出 4 个量：
//!   - `ret_from_min.since_open` = (逐笔成交在 `[t0-3s, t0)` 的最高价 − min(P)) / min(P)；
//!   - `ret_from_min.w1800s` = P[-1] / min(P[-600:]) − 1；
//!   - `ret_from_min.w3600s` = P[-1] / min(P[-1200:]) − 1；
//!   - `run_px_max.ret.w120s` = runmax[-1] / runmax[锚] − 1，锚点按墙钟 `t0−120s`
//!     取最后一个 `day_ms <= t0_ms-120000` 的 bar（runmax 由快照价累计，不用 High）。
//!
//! 输出 4 个字段（事件时钟坐标 `ts_event=t0`，仅触板事件输出、不补零）。
//!
//! 内存约定（有界，不随当日快照数或跨日累计增长）：
//! - 最近 `KEEP_PRICES = 1200` 根快照价环形缓冲（w3600 需要最后 1200 根）；
//! - 最近 120 秒的 `(ts, runmax)` 锚点候选（≤41 项）+ 已滑出的最后一个；
//! - 逐笔成交：`t0` 未定时保留最近 6 秒（涨停价未知时 30 秒），`t0` 定后只留
//!   `[t0-3000ms, t0)`；涨停价未知时按「成交价 → 最早时间」压缩暂存首触候选；
//! - 跨交易日由 `roll_day` 重置全部状态；收敛输出后立即释放缓冲。
//!
//! 计算语义：`order_sensitive=true`（t0 取首个触板成交、锚点按时间位置取）、
//! `stateful_per_event=true`（价格序列、运行极值与锚点候选是后续事件计算的必要输入）、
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

/// 快照价环形缓冲容量：w3600 需要最后 1200 根。
const KEEP_PRICES: usize = 1200;
/// 涨速锚点偏移（墙钟毫秒）。
const ANCHOR_OFFSET_MS: i64 = 120_000;
/// 锚点候选时间跨度。
const ANCHOR_NS: i64 = ANCHOR_OFFSET_MS * NS_PER_MS;
/// 涨停价已知、t0 未定时的成交保留跨度。
const TRD_KEEP_NS: i64 = 6 * NS_PER_SEC;
/// 涨停价未知时的成交保留跨度（覆盖竞价触板到首张快照的延迟）。
const EARLY_TRD_KEEP_NS: i64 = 30 * NS_PER_SEC;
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
struct SnapPxLocationSpeed {
    /// 当前交易日序号（`i64::MIN` 表示尚未初始化）。
    day: i64,
    /// 当日涨停价（分）；0 表示尚未由快照取得。
    limit_fixed: i64,
    /// 涨停价未知时暂存的成交价（分）→ 该价位最早成交时间，用于首触检测。
    early_first: BTreeMap<i64, i64>,
    /// 最近 KEEP_PRICES 根有效快照价。
    ring: VecDeque<f64>,
    /// 当日快照价运行最小（`f64::INFINITY` 表示尚无）。
    min_open: f64,
    /// 当日快照价运行最大（= runmax[-1]；`f64::NEG_INFINITY` 表示尚无）。
    runmax: f64,
    /// 最近 120 秒的 bar 及其累计最大：(ts, runmax)。
    anchor_recent: VecDeque<(i64, f64)>,
    /// 已滑出 120 秒窗口的最后一个 bar 及其累计最大。
    anchor_delayed: Option<(i64, f64)>,
    /// 逐笔成交价缓冲（见模块注释的时间窗约定）。
    trd: VecDeque<(i64, f64)>,
    /// 首触后右对齐 3 秒的决策时点。
    t0_ns: Option<i64>,
    /// 是否已见到 `ts >= t0` 的有效快照。
    saw_snap_ge_t0: bool,
    /// 已产出结果。
    done: bool,
    /// 上次滚动 emit 的 10 秒桶号（`i64::MIN` = 还没 emit 过）。
    last_emit_bk: i64,
}

impl SnapPxLocationSpeed {
    fn new() -> Self {
        Self {
            day: i64::MIN,
            limit_fixed: 0,
            early_first: BTreeMap::new(),
            ring: VecDeque::with_capacity(KEEP_PRICES),
            min_open: f64::INFINITY,
            runmax: f64::NEG_INFINITY,
            anchor_recent: VecDeque::with_capacity(41),
            anchor_delayed: None,
            trd: VecDeque::new(),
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
        self.min_open = f64::INFINITY;
        self.runmax = f64::NEG_INFINITY;
        self.anchor_recent.clear();
        self.anchor_recent.shrink_to_fit();
        self.anchor_delayed = None;
        self.trd.clear();
        self.trd.shrink_to_fit();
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

    /// 确定 t0，并把成交缓冲裁剪到 `[t0-3s, t0)`。
    fn set_t0(&mut self, t0: i64) {
        if self.t0_ns.is_some() {
            return;
        }
        self.t0_ns = Some(t0);
        while let Some(f) = self.trd.front() {
            if f.0 < t0 - BAR_NS {
                self.trd.pop_front();
            } else {
                break;
            }
        }
        while let Some(b) = self.trd.back() {
            if b.0 >= t0 {
                self.trd.pop_back();
            } else {
                break;
            }
        }
    }

    /// 追加一个有效快照价：维护环形缓冲、运行极值、120 秒锚点候选。
    fn push_bar(&mut self, ts: i64, px: f64) {
        if self.ring.len() == KEEP_PRICES {
            self.ring.pop_front();
        }
        self.ring.push_back(px);
        if px < self.min_open {
            self.min_open = px;
        }
        if px > self.runmax {
            self.runmax = px;
        }
        self.anchor_recent.push_back((ts, self.runmax));
        while let Some(f) = self.anchor_recent.front() {
            if f.0 <= ts - ANCHOR_NS {
                self.anchor_delayed = Some(*f);
                self.anchor_recent.pop_front();
            } else {
                break;
            }
        }
    }

    /// 追加一笔有效成交：`t0` 未定按时间窗保留；`t0` 定后只留 `[t0-3s, t0)`。
    fn push_trade(&mut self, ts: i64, px: f64) {
        if let Some(t0) = self.t0_ns {
            if ts >= t0 || ts < t0 - BAR_NS {
                return;
            }
            self.trd.push_back((ts, px));
            return;
        }
        self.trd.push_back((ts, px));
        let keep = if self.limit_fixed == 0 {
            EARLY_TRD_KEEP_NS
        } else {
            TRD_KEEP_NS
        };
        while let Some(f) = self.trd.front() {
            if f.0 < ts - keep {
                self.trd.pop_front();
            } else {
                break;
            }
        }
    }

    /// 计算 4 个字段。
    fn compute_values(&self, t0: i64) -> Vec<(String, f64)> {
        let nan = f64::NAN;
        let have = !self.ring.is_empty();
        let last = self.ring.back().copied().unwrap_or(f64::NAN);

        // since_open：窗口 [t0-3s, t0) 的逐笔成交最高价相对当日最低快照价。
        let mut tmax = f64::NEG_INFINITY;
        for e in self.trd.iter() {
            if e.0 >= t0 - BAR_NS && e.0 < t0 && e.1 > tmax {
                tmax = e.1;
            }
        }
        let since_open = if have && tmax.is_finite() && self.min_open > 0.0 {
            (tmax - self.min_open) / self.min_open
        } else {
            nan
        };

        // 最近 k 根快照价的最小值（不足 k 时取全部可用）。
        let min_last = |k: usize| {
            let mut m = f64::INFINITY;
            for &v in self.ring.iter().rev().take(k) {
                if v < m {
                    m = v;
                }
            }
            m
        };
        let w1800 = if have {
            last / min_last(600) - 1.0
        } else {
            nan
        };
        let w3600 = if have {
            last / min_last(KEEP_PRICES) - 1.0
        } else {
            nan
        };

        // w120s：锚点 = 最后一个 day_ms <= t0_ms-120000 的 bar 的累计最大。
        let cut_ms = day_ms(t0) - ANCHOR_OFFSET_MS;
        let mut anchor: Option<f64> = None;
        for e in self.anchor_recent.iter().rev() {
            if day_ms(e.0) <= cut_ms {
                anchor = Some(e.1);
                break;
            }
        }
        if anchor.is_none() {
            if let Some(d) = self.anchor_delayed {
                if day_ms(d.0) <= cut_ms {
                    anchor = Some(d.1);
                }
            }
        }
        let w120 = match anchor {
            Some(a) if have && a > 0.0 => self.runmax / a - 1.0,
            _ => nan,
        };

        vec![
            ("snap_px_ret_from_min_since_open".to_string(), since_open),
            ("snap_px_ret_from_min_w1800s".to_string(), w1800),
            ("snap_px_ret_from_min_w3600s".to_string(), w3600),
            ("snap_run_px_max_ret_w120s".to_string(), w120),
        ]
    }

    /// 收敛：计算 4 个字段并输出。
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

    fn release_buffers(&mut self) {
        self.ring.clear();
        self.ring.shrink_to_fit();
        self.anchor_recent.clear();
        self.anchor_recent.shrink_to_fit();
        self.anchor_delayed = None;
        self.trd.clear();
        self.trd.shrink_to_fit();
    }
}

impl Signal for SnapPxLocationSpeed {
    fn name(&self) -> &str {
        "snap_px_location_speed"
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
        self.push_bar(tick.data_time, tick.last_price);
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
            // t0 已定：只保留 [t0-3s, t0) 成交；越过 t0 时收敛。
            if t.data_time > t0 {
                if self.saw_snap_ge_t0 {
                    self.finalize(ctx);
                }
                return;
            }
            self.push_trade(t.data_time, t.price);
            return;
        }

        // t0 未定：先缓存成交（t0 定后由 set_t0 裁剪）。
        self.push_trade(t.data_time, t.price);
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

impl_signal_factory!(SnapPxLocationSpeed);

#[unsafe(no_mangle)]
pub extern "C" fn create_signal_factory(p: *const c_char) -> *mut c_void {
    let json = if p.is_null() {
        "{}"
    } else {
        unsafe { CStr::from_ptr(p) }.to_str().unwrap_or("{}")
    };
    Box::into_raw(Box::new(SnapPxLocationSpeed::from_json(json))) as *mut c_void
}

#[unsafe(no_mangle)]
pub extern "C" fn factory_create_signal(f: *mut c_void) -> *mut c_void {
    Box::into_raw(Box::new(unsafe { &*(f as *const SnapPxLocationSpeed) }.create())) as *mut c_void
}

#[unsafe(no_mangle)]
pub extern "C" fn destroy_signal_factory(f: *mut c_void) {
    if !f.is_null() {
        unsafe {
            drop(Box::from_raw(f as *mut SnapPxLocationSpeed));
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

    /// UTC 02:00 = 北京时间 10:00。
    const TS0: i64 = 2 * 3600 * NS_PER_SEC;

    /// 独立参考实现：按附件伪代码逐条计算 4 个字段。
    fn reference_values(bars: &[(i64, f64)], trades: &[(i64, f64)], t0: i64) -> [f64; 4] {
        let p: Vec<f64> = bars.iter().filter(|e| e.0 <= t0).map(|e| e.1).collect();
        let ms: Vec<i64> = bars
            .iter()
            .filter(|e| e.0 <= t0)
            .map(|e| day_ms(e.0))
            .collect();
        let mut runmax: Vec<f64> = Vec::with_capacity(p.len());
        for &x in &p {
            let prev = runmax.last().copied().unwrap_or(f64::NEG_INFINITY);
            runmax.push(if x > prev { x } else { prev });
        }
        let nan = f64::NAN;

        let mut tmax = f64::NEG_INFINITY;
        for &(ts, px) in trades {
            if ts >= t0 - BAR_NS && ts < t0 && px > tmax {
                tmax = px;
            }
        }
        let pmin = p.iter().cloned().fold(f64::INFINITY, f64::min);
        let since = if p.is_empty() || !tmax.is_finite() {
            nan
        } else {
            (tmax - pmin) / pmin
        };

        let last = p.last().copied().unwrap_or(nan);
        let min_last = |k: usize| {
            p[p.len().saturating_sub(k)..]
                .iter()
                .cloned()
                .fold(f64::INFINITY, f64::min)
        };
        let w1800 = if p.is_empty() {
            nan
        } else {
            last / min_last(600) - 1.0
        };
        let w3600 = if p.is_empty() {
            nan
        } else {
            last / min_last(1200) - 1.0
        };

        let cut = day_ms(t0) - ANCHOR_OFFSET_MS;
        let idx = ms.iter().rposition(|&m| m <= cut);
        let w120 = match idx {
            Some(i) if !p.is_empty() => runmax[runmax.len() - 1] / runmax[i] - 1.0,
            _ => nan,
        };
        [since, w1800, w3600, w120]
    }

    fn assert_same(got: &[(String, f64)], want: &[f64; 4], ctx: &str) {
        for (i, w) in want.iter().enumerate() {
            let g = got[i].1;
            match (g.is_nan(), w.is_nan()) {
                (true, true) => {}
                (false, false) => assert!(
                    (g - w).abs() < 1e-12,
                    "field {i} {ctx}: got {g} want {w}"
                ),
                _ => panic!("NaN mismatch field {i} {ctx}: got {g} want {w}"),
            }
        }
    }

    /// 生成不规则快照序列：多数 3 秒间隔，偶发 60~200 秒缺口。
    fn bar_series(count: usize) -> Vec<(i64, f64)> {
        let mut out = Vec::with_capacity(count);
        let mut ts = TS0;
        for i in 0..count {
            let px = 10.0 + (((i * 37) % 53) as f64) * 0.01;
            out.push((ts, px));
            ts += 3 * NS_PER_SEC;
            if i % 97 == 50 {
                ts += 150 * NS_PER_SEC;
            }
        }
        out
    }

    #[test]
    fn matches_reference_for_all_fields() {
        let bars = bar_series(2200);
        let t0 = bars[1500].0;
        // 成交散布在 [t0-10s, t0+5s]，含边界两侧
        let mut trades = Vec::new();
        for k in 0..40i64 {
            let ts = t0 - 10 * NS_PER_SEC + k * 350 * NS_PER_MS;
            let px = 10.2 + (k as f64) * 0.003;
            trades.push((ts, px));
        }
        let mut s = SnapPxLocationSpeed::new();
        s.roll_day(TS0);
        s.limit_fixed = price_to_fixed(11.0);
        for &(ts, px) in &bars {
            if ts <= t0 {
                s.push_bar(ts, px);
            }
        }
        s.set_t0(t0);
        for &(ts, px) in &trades {
            s.push_trade(ts, px);
        }
        let got = s.compute_values(t0);
        let want = reference_values(&bars, &trades, t0);
        assert_eq!(got.len(), 4);
        assert_same(&got, &want, "bar_series");
    }

    #[test]
    fn bar3s_window_is_left_closed_right_open() {
        let t0 = TS0;
        let mut s = SnapPxLocationSpeed::new();
        s.roll_day(TS0);
        s.push_bar(t0 - 3 * NS_PER_SEC, 9.0);
        s.set_t0(t0);
        s.push_trade(t0 - 3 * NS_PER_SEC, 9.5); // 左端含
        s.push_trade(t0 - 1, 9.9); // 窗口内
        s.push_trade(t0, 11.0); // 右开，排除
        s.push_trade(t0 + 1, 11.5); // 排除
        let got = s.compute_values(t0);
        let want = reference_values(
            &[(t0 - 3 * NS_PER_SEC, 9.0)],
            &[
                (t0 - 3 * NS_PER_SEC, 9.5),
                (t0 - 1, 9.9),
                (t0, 11.0),
                (t0 + 1, 11.5),
            ],
            t0,
        );
        assert!((got[0].1 - (9.9 - 9.0) / 9.0).abs() < 1e-12);
        assert_same(&got, &want, "boundary");
    }

    #[test]
    fn anchor_follows_wall_clock_across_gap() {
        // 10:00 起 21 根，随后 30 分钟缺口，再 10 根；t0 在第二段末尾。
        let mut bars = Vec::new();
        for i in 0..21i64 {
            bars.push((TS0 + i * 3 * NS_PER_SEC, 10.0 + (i as f64) * 0.01));
        }
        let second = TS0 + 1800 * NS_PER_SEC;
        for i in 0..10i64 {
            bars.push((second + i * 3 * NS_PER_SEC, 11.0 + (i as f64) * 0.01));
        }
        let t0 = second + 9 * 3 * NS_PER_SEC;
        let mut s = SnapPxLocationSpeed::new();
        s.roll_day(TS0);
        for &(ts, px) in &bars {
            s.push_bar(ts, px);
        }
        s.set_t0(t0);
        let got = s.compute_values(t0);
        let want = reference_values(&bars, &[], t0);
        assert_same(&got, &want, "gap");
        // 锚点应是缺口前最后一段的累计最大（10.20），不是第二段的 11.x
        assert!((got[3].1 - (11.09 / 10.20 - 1.0)).abs() < 1e-12);
    }

    #[test]
    fn anchor_missing_yields_nan() {
        let mut s = SnapPxLocationSpeed::new();
        s.roll_day(TS0);
        s.push_bar(TS0, 10.0);
        s.push_bar(TS0 + 3 * NS_PER_SEC, 10.1);
        let t0 = TS0 + 60 * NS_PER_SEC; // cut 早于首根 bar
        s.set_t0(t0);
        let got = s.compute_values(t0);
        assert!(got[3].1.is_nan());
    }

    #[test]
    fn windows_use_available_bars_and_1200_cap() {
        let bars = bar_series(1500);
        let t0 = bars.last().unwrap().0;
        let mut s = SnapPxLocationSpeed::new();
        s.roll_day(TS0);
        for &(ts, px) in &bars {
            s.push_bar(ts, px);
        }
        assert_eq!(s.ring.len(), KEEP_PRICES);
        s.set_t0(t0);
        let got = s.compute_values(t0);
        let want = reference_values(&bars, &[], t0);
        assert_same(&got, &want, "cap");
    }

    #[test]
    fn since_open_uses_whole_day_min() {
        // 当日低点在早盘（9.0），窗口内最低为 10.0
        let mut s = SnapPxLocationSpeed::new();
        s.roll_day(TS0);
        s.push_bar(TS0, 9.0);
        for i in 1..700i64 {
            s.push_bar(TS0 + i * 3 * NS_PER_SEC, 10.0);
        }
        let t0 = TS0 + 700 * 3 * NS_PER_SEC;
        s.set_t0(t0);
        s.push_trade(t0 - NS_PER_SEC, 10.5);
        let got = s.compute_values(t0);
        assert!((got[0].1 - (10.5 - 9.0) / 9.0).abs() < 1e-12);
        assert!((got[1].1 - (10.0 / 10.0 - 1.0)).abs() < 1e-12);
    }

    #[test]
    fn no_trades_in_window_yields_nan_since_open() {
        let mut s = SnapPxLocationSpeed::new();
        s.roll_day(TS0);
        s.push_bar(TS0 - 3 * NS_PER_SEC, 10.0);
        s.push_bar(TS0, 10.1);
        s.set_t0(TS0);
        s.push_trade(TS0, 10.5); // 右开，排除 → 窗口内无成交
        let got = s.compute_values(TS0);
        assert!(got[0].1.is_nan());
        assert!(!got[1].1.is_nan());
    }

    #[test]
    fn t0_set_trims_buffered_trades_to_window() {
        let t0 = TS0;
        let mut s = SnapPxLocationSpeed::new();
        s.roll_day(TS0);
        s.limit_fixed = price_to_fixed(11.0);
        s.push_bar(t0 - 3 * NS_PER_SEC, 10.0);
        s.push_trade(t0 - 5 * NS_PER_SEC, 10.2); // 窗口外，应被裁掉
        s.push_trade(t0 - 2 * NS_PER_SEC, 10.4);
        s.set_t0(t0);
        s.push_trade(t0 - NS_PER_SEC, 10.6);
        let got = s.compute_values(t0);
        assert!((got[0].1 - (10.6 - 10.0) / 10.0).abs() < 1e-12);
        assert_eq!(s.trd.len(), 2);
    }

    #[test]
    fn buffers_are_bounded_and_reset_across_days() {
        let mut s = SnapPxLocationSpeed::new();
        for i in 0..3000i64 {
            let ts = TS0 + i * 3 * NS_PER_SEC;
            s.roll_day(ts);
            s.push_bar(ts, 10.0 + (i % 7) as f64 * 0.01);
            s.push_trade(ts, 10.0);
        }
        assert!(s.ring.len() <= KEEP_PRICES);
        assert!(s.anchor_recent.len() <= 41);
        // 涨停价未知 → 30 秒保留；每 3 秒一笔 → ≤11 笔
        assert!(s.trd.len() <= 11);
        s.roll_day(TS0 + 2 * DAY_NS);
        assert!(s.ring.is_empty());
        assert!(s.anchor_recent.is_empty());
        assert!(s.anchor_delayed.is_none());
        assert!(s.trd.is_empty());
        assert!(s.early_first.is_empty());
        assert_eq!(s.limit_fixed, 0);
        assert_eq!(s.t0_ns, None);
        assert!(s.min_open.is_infinite() && s.min_open > 0.0);
        assert!(s.runmax.is_infinite() && s.runmax < 0.0);
    }

    #[test]
    fn values_are_non_negative_on_rising_path() {
        let bars = bar_series(800);
        let t0 = bars[700].0;
        let mut s = SnapPxLocationSpeed::new();
        s.roll_day(TS0);
        for &(ts, px) in &bars {
            if ts <= t0 {
                s.push_bar(ts, px);
            }
        }
        s.set_t0(t0);
        s.push_trade(t0 - NS_PER_SEC, 10.5);
        let got = s.compute_values(t0);
        for (name, v) in &got {
            if !v.is_nan() {
                assert!(*v >= 0.0, "{name} = {v}");
            }
        }
    }

    #[test]
    fn runmax_is_running_max_not_last_price() {
        let mut s = SnapPxLocationSpeed::new();
        s.roll_day(TS0);
        s.push_bar(TS0, 10.0);
        s.push_bar(TS0 + 3 * NS_PER_SEC, 10.5);
        s.push_bar(TS0 + 6 * NS_PER_SEC, 10.2);
        assert!((s.runmax - 10.5).abs() < 1e-12);
        let t0 = TS0 + 6 * NS_PER_SEC;
        let got = s.compute_values(t0);
        assert!((got[2].1 - (10.2 / 10.0 - 1.0)).abs() < 1e-12);
    }
}