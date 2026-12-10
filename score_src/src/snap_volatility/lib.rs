//! §4.5 波动族 — 原生 hlib 逐事件流式实现。
//!
//! 每个（交易日, 证券）一个 Signal 实例，按时间顺序消费 3 秒快照（tick）与逐笔成交
//! （transaction）。逐事件推进状态：
//!
//! - 由快照 `high_limit` 记录当日涨停价（平台按昨收×板块涨跌幅派生）；
//! - 累计有效快照 (ts, last_price)：`Price>0`、`day_ms>=9:25`、`ts<=t0`，构成序列 `P`；
//! - 累计有效逐笔成交 (ts, price)：剔除深市撤单/`price<=0`/盘前，`[t0-N s, t0)` 时间窗用；
//! - 首个 `Price == 涨停价` 的成交为触板事件，令 `t0` = 严格大于触板时刻的最小 3 秒整点；
//!   随后越过 `t0`（且已见 `ts>=t0` 快照）时收敛。
//!
//! 输出 5 类量、13 个「常用」窗口展开，共 65 个字段（事件时钟坐标 `ts_event=t0`，
//! 仅触板事件输出、不补零）：
//! - `snap_px_range_w{N}s`、`snap_px_drawdown_w{N}s`、`trd_px_range_w{N}s`、
//!   `trd_px_drawdown_w{N}s`、`snap_px_natr_w{B}bars`（B=w+1）
//!
//! 内存约定（有界，不随当日事件数或跨日累计增长）：
//! - 快照只保留最近 `KEEP=1201` 根（最大 w=1200，natr 需 w+1 根），价格以 f32 压缩；
//! - 成交按 1 秒 / 3 秒极值桶压缩：≤300 秒窗口用 1 秒桶（存该秒 max/min），
//!   长窗口用 3 秒桶（存该 3 秒 max/min）；桶边界与 t0（3 秒整点）对齐，
//!   range 仍精确，drawdown 因丢失桶内先后而近似；最坏约 24 KB/实例；
//! - 涨停价未知时额外按「成交价 → 最早时间」压缩记录首触候选（至多 `EARLY_LEVEL_CAP` 个价位），
//!   避免因成交裁剪丢失真实首触；
//! - 跨交易日由 `roll_day` 重置全部状态；收敛输出后立即释放缓冲。
//!
//! 计算语义：`order_sensitive=true`（t0 取首个触板成交、序列截断到 t0）、
//! `stateful_per_event=true`（P/成交序列是后续事件计算的必要输入）、
//! `end_of_day_batchable=false`（按 t0 事件流式收敛）。

use std::collections::{BTreeMap, VecDeque};
use std::ffi::{c_char, c_void, CStr};

use market_data_types::{price_to_fixed, SignalData, Tick, Transaction};
use signal::{impl_signal_factory, Signal, SignalContext, SignalFactory};

const NS_PER_MS: i64 = 1_000_000;
const NS_PER_SEC: i64 = 1_000_000_000;
const BAR_NS: i64 = 3 * NS_PER_SEC;
const DAY_NS: i64 = 86_400 * NS_PER_SEC;
const CN_OFFSET_NS: i64 = 8 * 3600 * NS_PER_SEC;
const OPEN_DAY_MS: i64 = 33_900_000; // 09:25:00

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

/// 快照环形缓冲容量：最大窗口 w=1200，`natr` 需 `w+1=1201` 根。
const KEEP: usize = 1201;

/// 逐笔成交保留时长：最大 trd 时间窗 3600s。
const TRD_KEEP_NS: i64 = 3600 * NS_PER_SEC;
/// ≤300 秒窗口使用的 1 秒极值桶保留跨度。
const FINE_SECS: i64 = 300;

/// 涨停价未知时按价位压缩暂存的首触候选上限（正常盘中极少数百，仅防御异常行情）。
const EARLY_LEVEL_CAP: usize = 4_096;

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

/// 窗口内 range = max/min - 1（min>0）。
fn range_of(w: &[f64]) -> f64 {
    let mut mx = w[0];
    let mut mn = w[0];
    for &v in w {
        if v > mx {
            mx = v;
        }
        if v < mn {
            mn = v;
        }
    }
    if mn > 0.0 {
        mx / mn - 1.0
    } else {
        f64::NAN
    }
}

/// 窗口内 drawdown = max_i (1 - w[i]/runmax[i])，runmax 为窗口内累计最大。
fn drawdown_of(w: &[f64]) -> f64 {
    let mut runmax = w[0];
    let mut dd = 0.0;
    for &v in w {
        if v > runmax {
            runmax = v;
        }
        if runmax > 0.0 {
            let d = 1.0 - v / runmax;
            if d > dd {
                dd = d;
            }
        }
    }
    dd
}

/// 有效快照价格，毫秒按北京时间当日计算（i32 足够），价格 f32 压缩。
#[derive(Clone, Copy)]
struct BarPx {
    ms: i32,
    px: f32,
}

/// 成交极值桶：桶起点（epoch 秒）、桶内最高价、最低价。
#[derive(Clone, Copy)]
struct Bucket {
    sec: i64,
    max: f32,
    min: f32,
}

#[derive(Clone)]
struct SnapVolatility {
    /// 当前交易日序号（`i64::MIN` 表示尚未初始化）。
    day: i64,
    /// 当日涨停价（分）；0 表示尚未由快照取得。
    limit_fixed: i64,
    /// 涨停价未知时暂存的成交价（分）→ 该价位最早成交时间，用于首触检测。
    early_first: BTreeMap<i64, i64>,
    /// 最近至多 `KEEP` 个有效快照价格，升序。
    bars: VecDeque<BarPx>,
    /// ≤300 秒窗口使用的 1 秒极值桶。
    fine: VecDeque<Bucket>,
    /// 长窗口使用的 3 秒极值桶（覆盖最近 3600 秒）。
    coarse: VecDeque<Bucket>,
    /// 首触后右对齐 3 秒的决策时点。
    t0_ns: Option<i64>,
    /// 是否已见到 `ts >= t0` 的有效快照。
    saw_snap_ge_t0: bool,
    /// 已产出结果。
    done: bool,
}

impl SnapVolatility {
    fn new() -> Self {
        Self {
            day: i64::MIN,
            limit_fixed: 0,
            early_first: BTreeMap::new(),
            bars: VecDeque::with_capacity(KEEP),
            fine: VecDeque::with_capacity(FINE_SECS as usize + 2),
            coarse: VecDeque::with_capacity(KEEP),
            t0_ns: None,
            saw_snap_ge_t0: false,
            done: false,
        }
    }

    fn from_json(_json: &str) -> Self {
        Self::new()
    }

    /// 跨交易日重置全部当日状态，释放缓冲（实例被复用时也不会跨日累计）。
    fn reset_day(&mut self) {
        self.limit_fixed = 0;
        self.early_first.clear();
        self.bars.clear();
        self.bars.shrink_to_fit();
        self.fine.clear();
        self.fine.shrink_to_fit();
        self.coarse.clear();
        self.coarse.shrink_to_fit();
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

    /// 追加一个有效快照；仅保留最近 `KEEP` 根。
    fn push_bar(&mut self, ts: i64, px: f64) {
        if self.bars.len() == KEEP {
            self.bars.pop_front();
        }
        self.bars.push_back(BarPx {
            ms: day_ms(ts) as i32,
            px: px as f32,
        });
    }

    /// 追加一笔有效成交：更新 1 秒与 3 秒极值桶，并裁剪出保留跨度的旧桶。
    fn push_trade(&mut self, ts: i64, px: f64) {
        let p = px as f32;
        let s1 = ts.div_euclid(NS_PER_SEC);
        match self.fine.back_mut() {
            Some(b) if b.sec == s1 => {
                if p > b.max {
                    b.max = p;
                }
                if p < b.min {
                    b.min = p;
                }
            }
            _ => self.fine.push_back(Bucket { sec: s1, max: p, min: p }),
        }
        while let Some(b) = self.fine.front() {
            if b.sec < s1 - FINE_SECS {
                self.fine.pop_front();
            } else {
                break;
            }
        }

        let s3 = ts.div_euclid(BAR_NS) * 3;
        match self.coarse.back_mut() {
            Some(b) if b.sec == s3 => {
                if p > b.max {
                    b.max = p;
                }
                if p < b.min {
                    b.min = p;
                }
            }
            _ => self.coarse.push_back(Bucket { sec: s3, max: p, min: p }),
        }
        let floor = (ts - TRD_KEEP_NS).div_euclid(BAR_NS) * 3;
        while let Some(b) = self.coarse.front() {
            if b.sec < floor {
                self.coarse.pop_front();
            } else {
                break;
            }
        }
    }

    /// 成交时间窗 `[t0-N 秒, t0)` 的 range 与桶级近似 drawdown。
    fn trd_stats(&self, t0: i64, nsec: i64) -> (f64, f64) {
        let lo = (t0 - nsec * NS_PER_SEC).div_euclid(NS_PER_SEC);
        let hi = t0.div_euclid(NS_PER_SEC);
        let it: Box<dyn Iterator<Item = &Bucket>> = if nsec <= FINE_SECS {
            Box::new(self.fine.iter())
        } else {
            Box::new(self.coarse.iter())
        };
        let mut any = false;
        let mut tmx = f64::NEG_INFINITY;
        let mut tmn = f64::INFINITY;
        let mut runmax = f64::NEG_INFINITY;
        let mut dd = 0.0;
        for b in it {
            if b.sec >= lo && b.sec < hi {
                any = true;
                let bmax = b.max as f64;
                let bmin = b.min as f64;
                if bmax > tmx {
                    tmx = bmax;
                }
                if bmin < tmn {
                    tmn = bmin;
                }
                if bmax > runmax {
                    runmax = bmax;
                }
                if runmax > 0.0 {
                    let d = 1.0 - bmin / runmax;
                    if d > dd {
                        dd = d;
                    }
                }
            }
        }
        if !any {
            return (f64::NAN, f64::NAN);
        }
        let range = if tmn > 0.0 { tmx / tmn - 1.0 } else { f64::NAN };
        (range, dd)
    }

    /// 涨停价未知时记录成交价位的最早时间（按价位压缩，且不受成交裁剪影响）。
    fn note_early(&mut self, ts: i64, px: f64) {
        let f = price_to_fixed(px);
        if f == 0 || self.early_first.contains_key(&f) {
            return;
        }
        if self.early_first.len() < EARLY_LEVEL_CAP {
            self.early_first.insert(f, ts);
        }
    }

    /// 收敛：以 `<=t0` 的快照价序列与成交序列计算 65 个字段并输出。
    fn finalize(&mut self, ctx: &mut SignalContext) {
        let Some(t0) = self.t0_ns.take() else {
            return;
        };
        self.done = true;
        self.early_first.clear();

        // P = 时间 <= t0 的快照价（升序）；t0 为当日毫秒整点。
        let t0ms = day_ms(t0) as i32;
        let p: Vec<f64> = self
            .bars
            .iter()
            .filter(|x| x.ms <= t0ms)
            .map(|x| x.px as f64)
            .collect();
        let n = p.len();

        let mut sd = SignalData::scalar(self.name(), ctx.symbol, t0, 0.0);
        sd.values.clear();

        for &(nsec, w) in WINDOWS.iter() {
            // snap range / drawdown：末 w 根 bar。
            let (snap_range, snap_dd) = if n >= w {
                let win = &p[n - w..];
                (range_of(win), drawdown_of(win))
            } else {
                (f64::NAN, f64::NAN)
            };

            // trd range / drawdown：时间窗 [t0 - N 秒, t0) 内成交极值桶。
            let (trd_range, trd_dd) = self.trd_stats(t0, nsec);

            // natr：取 B=w+1 个价格（w 个差分）。
            let b = w + 1;
            let natr = if n >= b && p[n - 1] > 0.0 {
                let win = &p[n - b..];
                let mut s = 0.0;
                for k in 1..win.len() {
                    s += (win[k] - win[k - 1]).abs();
                }
                s / ((b - 1) as f64) / p[n - 1]
            } else {
                f64::NAN
            };

            sd.values.push((format!("snap_px_range_w{}s", nsec), snap_range));
            sd.values.push((format!("snap_px_drawdown_w{}s", nsec), snap_dd));
            sd.values.push((format!("trd_px_range_w{}s", nsec), trd_range));
            sd.values.push((format!("trd_px_drawdown_w{}s", nsec), trd_dd));
            sd.values.push((format!("snap_px_natr_w{}bars", b), natr));
        }

        ctx.emit(sd);

        // 输出后立即释放缓冲，避免实例长期驻留占内存。
        self.bars.clear();
        self.bars.shrink_to_fit();
        self.fine.clear();
        self.fine.shrink_to_fit();
        self.coarse.clear();
        self.coarse.shrink_to_fit();
    }
}

impl Signal for SnapVolatility {
    fn name(&self) -> &str {
        "snap_volatility"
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
                // t0 之后的已缓存快照不进入 P。
                if let Some(t0) = self.t0_ns {
                    let t0ms = day_ms(t0) as i32;
                    while let Some(b) = self.bars.back() {
                        if b.ms > t0ms {
                            self.bars.pop_back();
                        } else {
                            break;
                        }
                    }
                }
            }
        }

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
            if t.data_time > t0 {
                // t0 及之后的成交不入序列；越过且已见 t0 快照则收敛。
                if self.saw_snap_ge_t0 {
                    self.finalize(ctx);
                }
                return;
            }
            self.push_trade(t.data_time, t.price);
            return;
        }

        // t0 未定：先存成交，若涨停价已知且本笔触板则定 t0。
        if self.limit_fixed == 0 {
            self.note_early(t.data_time, t.price);
        }
        self.push_trade(t.data_time, t.price);
        if self.limit_fixed != 0 && price_to_fixed(t.price) == self.limit_fixed {
            self.t0_ns = Some(right_align_3s(t.data_time));
        }
    }

    fn on_stop(&mut self, ctx: &mut SignalContext) {
        // 仅对已首触但尚未收敛者兜底；无首触不输出（未触板当日不 emit）。
        if !self.done && self.t0_ns.is_some() {
            self.finalize(ctx);
        }
    }
}

impl_signal_factory!(SnapVolatility);

#[unsafe(no_mangle)]
pub extern "C" fn create_signal_factory(p: *const c_char) -> *mut c_void {
    let json = if p.is_null() {
        "{}"
    } else {
        unsafe { CStr::from_ptr(p) }.to_str().unwrap_or("{}")
    };
    Box::into_raw(Box::new(SnapVolatility::from_json(json))) as *mut c_void
}

#[unsafe(no_mangle)]
pub extern "C" fn factory_create_signal(f: *mut c_void) -> *mut c_void {
    Box::into_raw(Box::new(unsafe { &*(f as *const SnapVolatility) }.create())) as *mut c_void
}

#[unsafe(no_mangle)]
pub extern "C" fn destroy_signal_factory(f: *mut c_void) {
    if !f.is_null() {
        unsafe {
            drop(Box::from_raw(f as *mut SnapVolatility));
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

    fn win_stats<'a>(it: impl Iterator<Item = &'a (i64, f64)>, lo: i64, t0: i64) -> (f64, f64) {
        let mut mx = f64::NEG_INFINITY;
        let mut mn = f64::INFINITY;
        for &(ts, px) in it {
            if ts >= lo && ts < t0 {
                mx = mx.max(px);
                mn = mn.min(px);
            }
        }
        (mx, mn)
    }

    #[test]
    fn bar_memory_is_bounded_and_resets_across_days() {
        let mut s = SnapVolatility::new();
        for i in 0..5000i64 {
            s.roll_day(TS0 + i * BAR_NS);
            s.push_bar(TS0 + i * BAR_NS, 10.0 + (i % 97) as f64 * 0.001);
        }
        assert!(s.bars.len() <= KEEP);
        assert_eq!(s.bars.len(), KEEP);

        s.roll_day(TS0 + DAY_NS);
        assert!(s.bars.is_empty());
        assert!(s.fine.is_empty());
        assert!(s.coarse.is_empty());
        assert!(s.early_first.is_empty());
        assert_eq!(s.limit_fixed, 0);
        assert_eq!(s.t0_ns, None);
    }

    #[test]
    fn trade_window_is_pruned_to_last_hour() {
        let mut s = SnapVolatility::new();
        // 两小时、每 5 秒一笔。
        let step = 5 * NS_PER_SEC;
        let mut last = TS0;
        for i in 0..1440i64 {
            last = TS0 + i * step;
            s.push_trade(last, 10.0 + (i % 13) as f64 * 0.01);
        }
        // 1 秒桶只保留最近 300 秒；3 秒桶覆盖最近 3600 秒。
        assert!(s.fine.front().unwrap().sec >= last.div_euclid(NS_PER_SEC) - FINE_SECS - 1);
        assert!(s.coarse.front().unwrap().sec >= (last - TRD_KEEP_NS).div_euclid(BAR_NS) * 3 - 3);
        assert!(s.fine.len() <= FINE_SECS as usize + 2);
        assert!(s.coarse.len() <= 1201);
    }

    #[test]
    fn buckets_preserve_window_range() {
        // 构造 2 小时成交（每 7 秒一笔），验证桶级 range 与逐笔全量一致。
        let mut all: Vec<(i64, f64)> = Vec::new();
        let step = 7 * NS_PER_SEC;
        for i in 0..1100i64 {
            all.push((TS0 + i * step, 10.0 + ((i * 31) % 23) as f64 * 0.01));
        }
        let t0 = all.last().unwrap().0 + NS_PER_SEC;
        let lo = t0 - 3600 * NS_PER_SEC;

        let mut s = SnapVolatility::new();
        for &(ts, px) in &all {
            s.push_trade(ts, px);
        }
        let (amx, amn) = win_stats(all.iter(), lo, t0);
        let (range, _) = s.trd_stats(t0, 3600);
        let want = amx / amn - 1.0;
        assert!((range - want).abs() < 1e-6, "range {range} want {want}");
    }

    #[test]
    fn early_touch_candidates_survive_trade_pruning() {
        let mut s = SnapVolatility::new();
        // 涨停价 11.00 的首触发生在很早的时刻，其后成交持续两小时。
        s.note_early(TS0, 11.00);
        s.note_early(TS0 + 1, 11.00); // 同价位更晚，不覆盖
        s.note_early(TS0 + 2, 10.99);
        for i in 0..2000i64 {
            s.push_trade(TS0 + i * 5 * NS_PER_SEC, 10.0);
        }
        assert_eq!(s.early_first[&price_to_fixed(11.00)], TS0);
        assert_eq!(s.early_first.len(), 2);
        // 裁剪不影响首触候选：仍能由 11.00 得到 t0。
        let t0 = right_align_3s(s.early_first[&price_to_fixed(11.00)]);
        assert_eq!(t0 % BAR_NS, 0);
        assert!(t0 > TS0);
    }

    #[test]
    fn bars_ring_tail_matches_full_series_for_windows() {
        let n = 5000usize;
        let full: Vec<f64> = (0..n).map(|i| 10.0 + ((i * 17) % 101) as f64 * 0.001).collect();
        let mut s = SnapVolatility::new();
        for (i, &px) in full.iter().enumerate() {
            s.push_bar(TS0 + i as i64 * BAR_NS, px);
        }
        let ring: Vec<f64> = s.bars.iter().map(|x| x.px as f64).collect();
        assert_eq!(ring.len(), KEEP);
        for &(_, w) in WINDOWS.iter() {
            let (gr, wr) = (range_of(&ring[ring.len() - w..]), range_of(&full[n - w..]));
            assert!((gr - wr).abs() < 1e-5, "range w={w}: {gr} vs {wr}");
            let (gd, wd) = (drawdown_of(&ring[ring.len() - w..]), drawdown_of(&full[n - w..]));
            assert!((gd - wd).abs() < 1e-5, "drawdown w={w}: {gd} vs {wd}");
            let b = w + 1;
            for (g, x) in ring[ring.len() - b..].iter().zip(full[n - b..].iter()) {
                assert!((g - x).abs() < 1e-5, "px {g} vs {x}");
            }
        }
    }
}