//! §4.3 VWAP 族 — 原生 hlib 逐事件流式实现。
//!
//! 每个（交易日, 证券）一个 Signal 实例，按时间顺序消费 3 秒快照（tick）与逐笔成交
//! （transaction）。逐事件推进状态：
//!
//! - 由快照 `high_limit` 记录当日涨停价（平台按昨收×板块涨跌幅派生）；
//! - 逐根累计有效快照（`Price>0`、`day_ms>=9:25`、`ts<=t0`）：运行 VWAP
//!   `rvwap_i = AccTurnover_i / max(AccVolume_i, 1)`，逐 bar 严格比较 `Price_i > rvwap_i`，
//!   记录根数与末根累计额/量；
//! - 维护 `[t0-3000ms, t0)` 内逐笔成交价缓冲，取最大值；
//! - 首个 `Price == 涨停价` 的成交为触板事件，令 `t0` = 严格大于触板时刻的最小 3 秒整点；
//!   随后越过 `t0`（且已见 `ts>=t0` 快照）时收敛。
//!
//! 输出 5 个字段（事件时钟坐标 `ts_event=t0`，仅触板事件输出、不补零）：
//! `snap_vwap_last_at_t0`、`x_px_dev_vwap_at_t0`、`x_px_over_vwap_at_t0`、
//! `snap_px_n_above_run_vwap_count_since_open`、`snap_px_n_above_run_vwap_share_since_open`。
//!
//! 计算语义：`order_sensitive=true`（t0 取首个触板成交、bar 截断到 t0）、
//! `stateful_per_event=true`（运行计数、末根累计额量与 3 秒成交缓冲是后续事件计算的必要输入）、
//! `end_of_day_batchable=false`（按 t0 事件流式收敛）。

use std::collections::VecDeque;
use std::ffi::{c_char, c_void, CStr};

use market_data_types::{price_to_fixed, SignalData, Tick, Transaction};
use signal::{impl_signal_factory, Signal, SignalContext, SignalFactory};

/// 盘中滚动 emit 节拍（10 秒，事件驱动分桶）。
const EMIT_NS: i64 = 10 * NS_PER_SEC;
const NS_PER_MS: i64 = 1_000_000;
const NS_PER_SEC: i64 = 1_000_000_000;
const BAR_NS: i64 = 3 * NS_PER_SEC;
const DAY_NS: i64 = 86_400 * NS_PER_SEC;
const CN_OFFSET_NS: i64 = 8 * 3600 * NS_PER_SEC;
const OPEN_DAY_MS: i64 = 33_900_000; // 09:25:00，剔除盘前测试行情

/// 平台原生快照喂入的 `acc_turnover` 以「万元」计量（规范要求「元」），故
/// `acc_turnover/acc_volume` 比以元计的口径小 1e4 倍。乘 1e4 归一到元。
/// 已用原始快照 Parquet 的 `AccTurnover(元)/AccVolume(股)` 在全部验证事件核对，比值精确=10000。
const ACC_TURNOVER_TO_YUAN: f64 = 10_000.0;

/// 当日毫秒（北京时间），用于时段过滤。
#[inline]
fn day_ms(ts: i64) -> i64 {
    (ts + CN_OFFSET_NS).rem_euclid(DAY_NS) / NS_PER_MS
}

/// 严格大于事件时刻的最小 3 秒整点（右侧对齐）；epoch 起点为 3 秒整点，绝对网格与日内网格一致。
#[inline]
fn right_align_3s(ts: i64) -> i64 {
    (ts / BAR_NS + 1) * BAR_NS
}

#[derive(Clone)]
struct VwapFamily {
    /// 当日涨停价（分）；0 表示尚未由快照取得。
    limit_fixed: i64,
    /// 涨停价未知时暂存的逐笔成交，待快照到达后按序回放。
    early: VecDeque<(i64, f64)>,
    /// 用于 `bar3s` 成交价最大的滚动缓冲（时间升序）；按事件时钟裁剪。
    buf: VecDeque<(i64, f64)>,
    /// 首触后右对齐 3 秒的决策时点。
    t0_ns: Option<i64>,
    /// 当日累计有效 bar 根数（`len(P)`）。
    snap_len: i64,
    /// 当日严格高于自身运行 VWAP 的 bar 根数。
    n_above: i64,
    /// 最后一根有效 bar 的累计成交额。
    last_acc_turn: f64,
    /// 最后一根有效 bar 的累计成交量。
    last_acc_vol: i64,
    /// 是否已累计过至少一根有效 bar。
    have_last_bar: bool,
    /// 是否已见到 `ts >= t0` 的有效快照（保证 t0 时刻 bar 已纳入再收敛）。
    saw_snap_ge_t0: bool,
    /// 已产出结果，不再处理后续事件（仅首次触板）。
    done: bool,
    /// 上次滚动 emit 的 10 秒桶号。
    last_emit_bk: i64,
}

impl VwapFamily {
    fn new() -> Self {
        Self {
            limit_fixed: 0,
            early: VecDeque::new(),
            buf: VecDeque::new(),
            t0_ns: None,
            snap_len: 0,
            n_above: 0,
            last_acc_turn: 0.0,
            last_acc_vol: 0,
            have_last_bar: false,
            saw_snap_ge_t0: false,
            done: false,
            last_emit_bk: i64::MIN,
        }
    }

    fn from_json(_json: &str) -> Self {
        Self::new()
    }

    /// 累计一根有效快照：更新根数、高于运行 VWAP 计数与末根累计额/量。
    fn accumulate_bar(&mut self, tick: &Tick) {
        self.snap_len += 1;
        let denom = if tick.acc_volume > 0 { tick.acc_volume as f64 } else { 1.0 };
        let rvwap = tick.acc_turnover * ACC_TURNOVER_TO_YUAN / denom; // AccTurnover(元)/max(AccVolume,1)
        if tick.last_price > rvwap {
            self.n_above += 1;
        }
        self.last_acc_turn = tick.acc_turnover;
        self.last_acc_vol = tick.acc_volume;
        self.have_last_bar = true;
    }

    /// 接收一笔成交：判定是否越过 t0、检测首触、入缓冲并按事件时钟裁剪。
    fn process_trade(&mut self, ts: i64, px: f64, ctx: &mut SignalContext) {
        if self.done {
            return;
        }
        if let Some(t0) = self.t0_ns {
            if ts >= t0 {
                // bar3s 右端开：t0 及之后成交不入窗；越过 t0 且已见 t0 快照则收敛。
                if ts > t0 && self.saw_snap_ge_t0 {
                    self.finalize(ctx);
                }
                return;
            }
        }

        self.buf.push_back((ts, px));

        // 裁剪早于 (当前-3s) 的成交：收敛前 当前<=t0，窗口左端 t0-3s >= 当前-3s，保留即超集。
        let cutoff = ts - BAR_NS;
        while let Some(&(fts, _)) = self.buf.front() {
            if fts < cutoff {
                self.buf.pop_front();
            } else {
                break;
            }
        }

        if self.t0_ns.is_none() && self.limit_fixed != 0 && price_to_fixed(px) == self.limit_fixed {
            self.t0_ns = Some(right_align_3s(ts));
        }
    }

    /// 以 `right` 为窗口右端算 5 个字段并 emit（触板 = t0；滚动 = 现在）。
    fn emit_at(&self, ctx: &mut SignalContext, t0: i64) {

        // vwap = AccTurnover[-1] / max(AccVolume[-1], 1)；无有效 bar 记 NaN。
        let vwap = if self.have_last_bar {
            let denom = if self.last_acc_vol > 0 { self.last_acc_vol as f64 } else { 1.0 };
            self.last_acc_turn * ACC_TURNOVER_TO_YUAN / denom
        } else {
            f64::NAN
        };

        // bar3s 成交价最大值：[t0-3000ms, t0)。
        let w0 = t0 - BAR_NS;
        let mut px_max = f64::NEG_INFINITY;
        let mut any = false;
        for &(ts, px) in self.buf.iter() {
            if ts >= w0 && ts < t0 {
                any = true;
                if px > px_max {
                    px_max = px;
                }
            }
        }

        // px_dev = pxmax - vwap；px_over = pxmax / vwap - 1（vwap<=0 或缺失时 NaN）。
        let px_dev = if any && vwap.is_finite() {
            px_max - vwap
        } else {
            f64::NAN
        };
        let px_over = if any && vwap.is_finite() && vwap > 0.0 {
            px_max / vwap - 1.0
        } else {
            f64::NAN
        };

        let share = if self.snap_len > 0 {
            self.n_above as f64 / self.snap_len as f64
        } else {
            f64::NAN
        };

        let mut sd = SignalData::scalar(self.name(), ctx.symbol, t0, vwap);
        sd.values.clear();
        sd.values.push(("snap_vwap_last_at_t0".to_string(), vwap));
        sd.values.push(("x_px_dev_vwap_at_t0".to_string(), px_dev));
        sd.values.push(("x_px_over_vwap_at_t0".to_string(), px_over));
        sd.values.push(("snap_px_n_above_run_vwap_count_since_open".to_string(), self.n_above as f64));
        sd.values.push(("snap_px_n_above_run_vwap_share_since_open".to_string(), share));
        ctx.emit(sd);
    }

    /// 触板：emit 终值并冻结（此后不再 emit、不再维护状态）。
    fn finalize(&mut self, ctx: &mut SignalContext) {
        let Some(t0) = self.t0_ns.take() else {
            return;
        };
        self.done = true;
        self.emit_at(ctx, t0);
        self.buf.clear();
        self.buf.shrink_to_fit();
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
}

impl Signal for VwapFamily {
    fn name(&self) -> &str {
        "vwap_family"
    }

    fn on_tick(&mut self, tick: &Tick, ctx: &mut SignalContext) {
        if self.done {
            return;
        }

        // 记录涨停价并回放暂存成交（首个有效 high_limit）。
        if self.limit_fixed == 0 && tick.high_limit > 0.0 {
            let lim = price_to_fixed(tick.high_limit);
            if lim != 0 {
                self.limit_fixed = lim;
                let early = std::mem::take(&mut self.early);
                for (ts, px) in early {
                    self.process_trade(ts, px, ctx);
                }
            }
        }

        // 快照有效性：Price>0 且不早于 09:25。
        if tick.last_price <= 0.0 || day_ms(tick.data_time) < OPEN_DAY_MS {
            return;
        }

        if let Some(t0) = self.t0_ns {
            if tick.data_time > t0 {
                // t0 之后的 bar 不参与；此时已到齐所有 <=t0 的 bar，收敛输出。
                self.saw_snap_ge_t0 = true;
                self.finalize(ctx);
                return;
            }
            if tick.data_time >= t0 {
                self.saw_snap_ge_t0 = true; // 恰在 t0 的 bar：纳入末根并标记
            }
        }
        // t0 未知时，快照必早于未来 t0，直接累计。
        self.accumulate_bar(tick);
        self.maybe_emit_rolling(ctx, tick.data_time);
    }

    fn on_transaction(&mut self, t: &Transaction, ctx: &mut SignalContext) {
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
            self.early.push_back((t.data_time, t.price));
            return;
        }
        self.process_trade(t.data_time, t.price, ctx);
    }

    fn on_stop(&mut self, ctx: &mut SignalContext) {
        // 仅对已首触但尚未收敛者兜底；无首触不做任何输出（未触板当日不 emit）。
        if !self.done && self.t0_ns.is_some() {
            self.finalize(ctx);
        }
    }
}

impl_signal_factory!(VwapFamily);

#[unsafe(no_mangle)]
pub extern "C" fn create_signal_factory(p: *const c_char) -> *mut c_void {
    let json = if p.is_null() {
        "{}"
    } else {
        unsafe { CStr::from_ptr(p) }.to_str().unwrap_or("{}")
    };
    Box::into_raw(Box::new(VwapFamily::from_json(json))) as *mut c_void
}

#[unsafe(no_mangle)]
pub extern "C" fn factory_create_signal(f: *mut c_void) -> *mut c_void {
    Box::into_raw(Box::new(unsafe { &*(f as *const VwapFamily) }.create())) as *mut c_void
}

#[unsafe(no_mangle)]
pub extern "C" fn destroy_signal_factory(f: *mut c_void) {
    if !f.is_null() {
        unsafe {
            drop(Box::from_raw(f as *mut VwapFamily));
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