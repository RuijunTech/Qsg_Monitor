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
//! - 快照只保留最近 `KEEP=1201` 根（最大 w=1200，natr 需 w+1 根）；
//! - **逐笔成交按 3 秒桶聚合**（`NB=1200` 个桶 = 3600s，环形滑动、惰性清零）：
//!   每个桶只存 `hi/lo` 与「新高台阶」（`(新高, 该新高之后的最低价)`，容量 2 条），
//!   `trd_px_range` 由 `hi/lo` 精确得出，`trd_px_drawdown` 由台阶复活精确得出；
//!   不再逐笔驻留 —— 原实现在最长 3600s 窗口内保留全部逐笔（活跃票每票几 MB，
//!   全市场收盘 ~3.5 GB）；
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

/// 盘中滚动 emit 节拍（10 秒，事件驱动分桶：跨桶后的第一个事件触发）。
const EMIT_NS: i64 = 10 * NS_PER_SEC;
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

/// 逐笔成交的桶宽：与 `t0` 右对齐粒度一致（3 秒），也与全部 13 个窗口天然对齐
/// （N ∈ {3,9,…,3600} 均为 3 的倍数，所以 `[t0-N, t0)` 恰覆盖 `N/3` 个整桶）。
const BUCKET_NS: i64 = BAR_NS;
/// 环内桶数：最大时间窗 3600s / 3s。
const NB: usize = 1200;
/// 桶内「新高台阶」容量。真实行情一个 3 秒桶里刷新新高 0~1 次，2 条足够；
/// 溢出时丢最旧台阶（近似），属极端情况。
const LADDER_CAP: usize = 2;

#[inline]
fn bucket_of(ts: i64) -> i64 {
    ts.div_euclid(BUCKET_NS)
}

/// 一个 3 秒桶的成交聚合。
///
/// - `hi`/`lo`：桶内最高/最低价（分）→ `trd_px_range` **精确**；
/// - `ladder`：桶内按时间顺序的「新高台阶」`(新高, 该新高之后的最低价)`。
///   回撤极值一定落在「某个新高之后的低点」上，而台阶把桶内序列压成
///   “新高-随后低点”的列表，因此跨桶回放即可 **精确** 算出 `trd_px_drawdown`；
/// - `n_ladder == 0` 即空桶（不另存 present 标志）。
#[derive(Clone, Copy, Default)]
struct TBucket {
    n_ladder: u8,
    hi: f32,
    lo: f32,
    ladder: [(f32, f32); LADDER_CAP],
}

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

#[derive(Clone)]
struct SnapVolatility {
    /// 当前交易日序号（`i64::MIN` 表示尚未初始化）。
    day: i64,
    /// 当日涨停价（分）；0 表示尚未由快照取得。
    limit_fixed: i64,
    /// 涨停价未知时暂存的成交价（分）→ 该价位最早成交时间，用于首触检测。
    early_first: BTreeMap<i64, i64>,
    /// 最近至多 `KEEP` 个有效快照 (ts, last_price)，升序。
    bars: VecDeque<(i64, f64)>,
    /// 逐笔成交的 3 秒桶环（`stamps[idx] == bk` 才算有效）。
    buckets: [TBucket; NB],
    stamps: [u32; NB],
    /// 已见过的最大桶号（`i64::MIN` = 尚未初始化）。
    base_bk: i64,
    /// 首触后右对齐 3 秒的决策时点。
    t0_ns: Option<i64>,
    /// 是否已见到 `ts >= t0` 的有效快照。
    saw_snap_ge_t0: bool,
    /// 已产出终值（首次触板那次 emit 之后冻结，不再 emit 也不再维护状态）。
    done: bool,
    /// 上次滚动 emit 的 10 秒桶号（`i64::MIN` = 还没 emit 过）。
    last_emit_bk: i64,
}

impl SnapVolatility {
    fn new() -> Self {
        Self {
            day: i64::MIN,
            limit_fixed: 0,
            early_first: BTreeMap::new(),
            bars: VecDeque::with_capacity(KEEP),
            buckets: [TBucket::default(); NB],
            stamps: [u32::MAX; NB],
            base_bk: i64::MIN,
            t0_ns: None,
            saw_snap_ge_t0: false,
            done: false,
            last_emit_bk: i64::MIN,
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
        self.clear_trades();
        self.t0_ns = None;
        self.saw_snap_ge_t0 = false;
        self.done = false;
    }

    /// 清空成交桶环。
    fn clear_trades(&mut self) {
        self.buckets = [TBucket::default(); NB];
        self.stamps = [u32::MAX; NB];
        self.base_bk = i64::MIN;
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
        self.bars.push_back((ts, px));
    }

    /// 把一笔有效成交并入它所属的 3 秒桶（`ts` 用桶号戳惰性重置）。
    ///
    /// 只保留“桶内最高/最低价”与“新高台阶”：
    /// - 记录新高时开一个新台阶 `(fx, fx)`，之后低于该台阶价则更新其 `min_after`；
    /// - 台阶溢出时丢最旧的（保留最近 `LADDER_CAP` 个新高）。
    fn add_trade(&mut self, ts: i64, px: f64) {
        // 用 `f32` 存价：行情本身是 f32，这里与原文的 f64 参与计算的数值完全一致
        // （不做「分」取整，range/drawdown 才能与旧实现逐位相同）。
        let fx = px as f32;
        if !(fx > 0.0) || !fx.is_finite() {
            return;
        }
        let bk = bucket_of(ts);
        if self.base_bk != i64::MIN && bk < self.base_bk - (NB as i64 - 1) {
            return; // 已滑出 3600s 视野
        }
        if self.base_bk == i64::MIN || bk > self.base_bk {
            self.base_bk = bk;
        }
        let idx = bk.rem_euclid(NB as i64) as usize;
        let stamp = bk as u32;
        if self.stamps[idx] != stamp {
            self.stamps[idx] = stamp;
            self.buckets[idx] = TBucket::default();
        }
        let b = &mut self.buckets[idx];
        if b.n_ladder == 0 {
            b.n_ladder = 1;
            b.hi = fx;
            b.lo = fx;
            b.ladder[0] = (fx, fx);
            return;
        }
        if fx > b.hi {
            b.hi = fx;
        }
        if fx < b.lo {
            b.lo = fx;
        }
        let n = (b.n_ladder as usize).min(LADDER_CAP);
        let (last_h, last_m) = b.ladder[n - 1];
        if fx > last_h {
            if n < LADDER_CAP {
                b.ladder[n] = (fx, fx);
                b.n_ladder = (n + 1) as u8;
            } else {
                // 溢出：丢最旧台阶，保留最近的两个新高
                let mut k = 0;
                while k + 1 < LADDER_CAP {
                    b.ladder[k] = b.ladder[k + 1];
                    k += 1;
                }
                b.ladder[LADDER_CAP - 1] = (fx, fx);
            }
        } else if fx < last_m {
            b.ladder[n - 1].1 = fx;
        }
    }

    /// 窗口 `[t0-N s, t0)` 内的 `(range, drawdown)`；无成交 → `(NaN, NaN)`。
    ///
    /// 前提：`t0` 使用 3 秒整点（本文件所有 `t0` 来源都经 `right_align_3s`），
    /// 因此窗口两端恰好落在桶边界上，整桶扫描即精确覆盖。
    ///
    /// 回撤的精确性：真实极值 = 「某个运行最高之后的最低成交价」。
    /// 桶内「新高台阶」给出 `(h_j, 该高点之后桶内最低)`，再叠加**后续桶的最低**
    /// （一次反向扫描得到后缀最小），就能覆盖「高点在本桶、低点在后续桶」的情形。
    fn window_trd(&self, t0: i64, nsec: i64) -> (f64, f64) {
        let hi_bk = bucket_of(t0) - 1; // 右开：不含 t0 所在桶
        let lo_bk = bucket_of(t0 - nsec * NS_PER_SEC);
        let span = (hi_bk - lo_bk + 1) as usize;
        debug_assert!(span <= NB);

        // 后缀最小：suffix[k] = 第 k..span-1 个桶里的最低价（跳过空桶）
        let mut suffix = [f64::INFINITY; NB];
        let mut mn_suffix = f64::INFINITY;
        let mut k = span;
        while k > 0 {
            k -= 1;
            let bk = lo_bk + k as i64;
            let idx = bk.rem_euclid(NB as i64) as usize;
            if self.stamps[idx] == bk as u32 {
                let b = &self.buckets[idx];
                if b.n_ladder > 0 && (b.lo as f64) < mn_suffix {
                    mn_suffix = b.lo as f64;
                }
            }
            suffix[k] = mn_suffix;
        }

        let mut any = false;
        let mut mx = f64::NEG_INFINITY;
        let mut mn = f64::INFINITY;
        let mut runmax = f64::NEG_INFINITY;
        let mut dd = 0.0f64;
        for k in 0..span {
            let bk = lo_bk + k as i64;
            let idx = bk.rem_euclid(NB as i64) as usize;
            if self.stamps[idx] != bk as u32 {
                continue;
            }
            let b = &self.buckets[idx];
            if b.n_ladder == 0 {
                continue;
            }
            any = true;
            let h_all = b.hi as f64;
            let l_all = b.lo as f64;
            if h_all > mx {
                mx = h_all;
            }
            if l_all < mn {
                mn = l_all;
            }
            // 本桶之后的低点（后续桶最低；没有则为 +inf）
            let after = suffix.get(k + 1).copied().unwrap_or(f64::INFINITY);
            let n = (b.n_ladder as usize).min(LADDER_CAP);
            for &(h, m) in b.ladder.iter().take(n) {
                let hf = h as f64;
                let mut low_after_h = m as f64;
                if after < low_after_h {
                    low_after_h = after;
                }
                let denom = if runmax > hf { runmax } else { hf };
                if denom > 0.0 {
                    let d = 1.0 - low_after_h / denom;
                    if d > dd {
                        dd = d;
                    }
                }
                if hf > runmax {
                    runmax = hf;
                }
            }
            if h_all > runmax {
                runmax = h_all;
            }
        }

        (
            if any && mn > 0.0 { mx / mn - 1.0 } else { f64::NAN },
            if any { dd } else { f64::NAN },
        )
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

    /// 以 `right` 为窗口右端算出 65 个字段并 emit（触板时 `right = t0`；滚动时 `right = now`）。
    fn emit_at(&mut self, ctx: &mut SignalContext, t0: i64) {

        // P = 时间 <= t0 的快照价（升序）。
        let p: Vec<f64> = self
            .bars
            .iter()
            .filter(|x| x.0 <= t0)
            .map(|x| x.1)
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

            // trd range / drawdown：时间窗 [t0 - N 秒, t0) 的成交聚合（3 秒桶）。
            let (trd_range, trd_dd) = self.window_trd(t0, nsec);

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
    }

    /// 触板：emit 终值并冻结（此后不再 emit、不再维护状态）。
    fn finalize(&mut self, ctx: &mut SignalContext) {
        let Some(t0) = self.t0_ns.take() else {
            return;
        };
        self.done = true;
        self.early_first.clear();
        self.emit_at(ctx, t0);
        // 输出后立即释放缓冲。
        self.bars.clear();
        self.bars.shrink_to_fit();
        self.clear_trades();
    }

    /// 盘中滚动 emit：每个 10 秒桶最多一次（触板后 `done` 不再 emit）。
    fn maybe_emit_rolling(&mut self, ctx: &mut SignalContext, ts: i64) {
        if self.done {
            return;
        }
        let bk = ts.div_euclid(EMIT_NS);
        if self.last_emit_bk == bk {
            return;
        }
        self.last_emit_bk = bk;
        self.emit_at(ctx, ts);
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
                    while let Some(&(bts, _)) = self.bars.back() {
                        if bts > t0 {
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
            if t.data_time > t0 {
                // t0 及之后的成交不入序列；越过且已见 t0 快照则收敛。
                if self.saw_snap_ge_t0 {
                    self.finalize(ctx);
                }
                return;
            }
            self.add_trade(t.data_time, t.price);
            self.maybe_emit_rolling(ctx, t.data_time);
            return;
        }

        // t0 未定：先存成交，若涨停价已知且本笔触板则定 t0。
        if self.limit_fixed == 0 {
            self.note_early(t.data_time, t.price);
        }
        self.add_trade(t.data_time, t.price);
        if self.limit_fixed != 0 && price_to_fixed(t.price) == self.limit_fixed {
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
        assert!(s.buckets.iter().all(|b| b.n_ladder == 0));
        assert!(s.early_first.is_empty());
        assert_eq!(s.limit_fixed, 0);
        assert_eq!(s.t0_ns, None);
    }

    /// 暴力法：区间/回撤（回撤按原始逐笔顺序，窗口内 runmax）。
    fn brute_stats(all: &[(i64, f64)], lo: i64, t0: i64) -> (f64, f64, f64) {
        let mut mx = f64::NEG_INFINITY;
        let mut mn = f64::INFINITY;
        let mut runmax = f64::NEG_INFINITY;
        let mut dd = 0.0f64;
        let mut any = false;
        for &(ts, px) in all {
            if ts >= lo && ts < t0 {
                any = true;
                mx = mx.max(px);
                mn = mn.min(px);
                runmax = runmax.max(px);
                if runmax > 0.0 {
                    dd = dd.max(1.0 - px / runmax);
                }
            }
        }
        if !any {
            (f64::NAN, f64::NAN, f64::NAN)
        } else {
            (mx / mn - 1.0, dd, f64::NAN)
        }
    }

    #[test]
    fn trade_window_is_pruned_to_last_hour() {
        let mut s = SnapVolatility::new();
        // 两小时、每 5 秒一笔；3600s 之前的桶已滑出，不再影响结果。
        let step = 5 * NS_PER_SEC;
        let mut all = Vec::new();
        let mut last = TS0;
        for i in 0..1440i64 {
            last = TS0 + i * step;
            let px = 10.0 + (i % 13) as f64 * 0.01;
            s.add_trade(last, px);
            all.push((last, px));
        }
        let t0 = last + NS_PER_SEC;
        let lo = t0 - 3600 * NS_PER_SEC;
        let (want_range, want_dd, _) = brute_stats(&all, lo, t0);
        let (got_range, got_dd) = s.window_trd(t0, 3600);
        assert!(
            (got_range - want_range).abs() <= 1e-5 * want_range.abs().max(1e-9),
            "range {got_range} vs {want_range}"
        );
        assert!(
            (got_dd - want_dd).abs() <= 1e-5 * want_dd.abs().max(1e-9),
            "dd {got_dd} vs {want_dd}"
        );
        // 环内桶数不超过 NB（有界）。
        assert!(s.buckets.iter().filter(|b| b.n_ladder > 0).count() <= NB);
    }

    #[test]
    fn bucket_stats_match_brute_force_for_all_windows() {
        // 不规则逐笔（含同价连续、阶跃回落），13 个窗口逐一对暴力法验证。
        let mut all: Vec<(i64, f64)> = Vec::new();
        let mut ts = TS0;
        for i in 0..4000i64 {
            // 3~9 秒不均匀间隔，价位在同一档反复成交（考验相邻同价）
            ts += (3 + (i % 7)) * NS_PER_SEC / 2;
            let px = 10.0 + (((i * 31) % 23) as f64) * 0.01;
            all.push((ts, px));
            // 同价重复
            all.push((ts + 200 * NS_PER_MS, px));
        }
        let mut s = SnapVolatility::new();
        for &(t, px) in &all {
            s.add_trade(t, px);
        }
        // 契约：`t0` 恒为 3 秒整点（`right_align_3s`），窗口两端才与桶边界对齐。
        let t0 = right_align_3s(all.last().unwrap().0);
        for &(nsec, _) in WINDOWS.iter() {
            let lo = t0 - nsec * NS_PER_SEC;
            let (want_range, want_dd, _) = brute_stats(&all, lo, t0);
            let (got_range, got_dd) = s.window_trd(t0, nsec);
            if want_range.is_nan() {
                assert!(got_range.is_nan(), "N={nsec}");
                continue;
            }
            assert!(
                (got_range - want_range).abs() <= 1e-5 * want_range.abs().max(1e-9),
                "N={nsec} range {got_range} vs {want_range}"
            );
            assert!(
                (got_dd - want_dd).abs() <= 1e-5 * want_dd.abs().max(1e-9),
                "N={nsec} dd {got_dd} vs {want_dd}"
            );
        }
    }

    #[test]
    fn bucket_drawdown_exact_within_one_bucket() {
        // 单个 3 秒桶内“中间高点后回落、再创新高”的序列：台阶必须保留两段回撤。
        let mut s = SnapVolatility::new();
        let b0 = TS0;
        for (off_ms, px) in [(0, 10.0), (100, 12.0), (200, 11.0), (300, 9.0), (400, 13.0), (500, 10.5)] {
            s.add_trade(b0 + off_ms * NS_PER_MS, px);
        }
        let t0 = b0 + BAR_NS; // 桶右开：窗口含整个桶
        let all: Vec<(i64, f64)> = vec![
            (b0, 10.0), (b0 + 100 * NS_PER_MS, 12.0), (b0 + 200 * NS_PER_MS, 11.0),
            (b0 + 300 * NS_PER_MS, 9.0), (b0 + 400 * NS_PER_MS, 13.0),
            (b0 + 500 * NS_PER_MS, 10.5),
        ];
        let (want_range, want_dd, _) = brute_stats(&all, t0 - 3 * NS_PER_SEC, t0);
        let (got_range, got_dd) = s.window_trd(t0, 3);
        assert!((got_range - want_range).abs() <= 1e-5 * want_range.abs().max(1e-9));
        assert!(
            (got_dd - want_dd).abs() <= 1e-5 * want_dd.abs().max(1e-9),
            "dd {got_dd} vs {want_dd}"
        );
    }

    #[test]
    fn early_touch_candidates_survive_trade_pruning() {
        let mut s = SnapVolatility::new();
        // 涨停价 11.00 的首触发生在很早的时刻，其后成交持续两小时。
        s.note_early(TS0, 11.00);
        s.note_early(TS0 + 1, 11.00); // 同价位更晚，不覆盖
        s.note_early(TS0 + 2, 10.99);
        for i in 0..2000i64 {
            s.add_trade(TS0 + i * 5 * NS_PER_SEC, 10.0);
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
        let ring: Vec<f64> = s.bars.iter().map(|x| x.1).collect();
        assert_eq!(ring.len(), KEEP);
        for &(_, w) in WINDOWS.iter() {
            assert_eq!(range_of(&ring[ring.len() - w..]), range_of(&full[n - w..]));
            assert_eq!(drawdown_of(&ring[ring.len() - w..]), drawdown_of(&full[n - w..]));
            let b = w + 1;
            assert_eq!(&ring[ring.len() - b..], &full[n - b..]);
        }
    }
}