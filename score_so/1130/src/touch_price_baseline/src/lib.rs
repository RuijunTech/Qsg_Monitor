//! §4.1 时点与价格基准（触板前）— 原生 hlib 逐事件流式实现。
//!
//! 每个（交易日, 证券）一个 Signal 实例，按时间顺序消费 3 秒快照（tick）与逐笔成交
//! （transaction）。按用户更正的口径实现：**不构造“下一个”3 秒整点区间，也不缓存区间内全部
//! 成交**；把一对相邻的真实快照视为一个区间，逐笔增量维护区间内成交价的最大/最小值。
//!
//! 计算流程：
//! - 快照涨停判定用算法 `(last_price - high_limit).abs() < 1e-6`（快照级判定）；
//! - 每来一张非触板快照：上一区间到此闭合，重置区间极值，并以本快照作为下一区间的左端；
//! - 每来一笔成交：若当前已有区间左端，则更新区间内成交价的 running max/min（不保存成交明细）；
//! - 当某张快照判定为触板时：本次决策时点 `t0` 即该快照时刻，区间为
//!   `[上一张快照时刻, t0)`，用已累计的 running max/min 输出；
//! - `limit_px_recorded` 取区间最大值（不反算），`t0_at_t0` 输出 `t0` 的当日毫秒。
//!
//! 输出为事件时钟坐标（`ts_event = t0`），仅触板事件输出、不补零；每个事件输出 4 个字段：
//! `trd_px_max_bar3s`、`trd_px_min_bar3s`、`limit_px_recorded`（= 区间最大值，不反算）、
//! `t0_at_t0`（当日毫秒）。
//!
//! 边界：一字板/开盘即涨停在首个快照之前没有“上一张快照”，无法形成两快照区间，不输出；
//! 触板快照所在区间内若没有任何逐笔成交，则极值未定义，不输出。
//!
//! 计算语义：`order_sensitive=true`（依赖逐笔成交与快照的先后顺序增量维护区间极值）、
//! `stateful_per_event=true`（区间左端与 running max/min 是后续事件正确计算的必要状态）、
//! `end_of_day_batchable=false`（在触板快照处流式收敛，而非日末整批）。

use std::ffi::{c_char, c_void, CStr};

use market_data_types::{SignalData, Tick, Transaction};
use signal::{impl_signal_factory, Signal, SignalContext, SignalFactory};

/// 盘中滚动 emit 节拍（10 秒，事件驱动分桶）。
const EMIT_NS: i64 = 10 * NS_PER_SEC;
const NS_PER_MS: i64 = 1_000_000;
const NS_PER_SEC: i64 = 1_000_000_000;
const DAY_NS: i64 = 86_400 * NS_PER_SEC;
const CN_OFFSET_NS: i64 = 8 * 3600 * NS_PER_SEC;
const OPEN_DAY_MS: i64 = 33_900_000; // 09:25:00，剔除盘前测试行情

/// 当日毫秒（北京时间），用于时段过滤与 `t0_at_t0` 输出。
#[inline]
fn day_ms(ts: i64) -> i64 {
    (ts + CN_OFFSET_NS).rem_euclid(DAY_NS) / NS_PER_MS
}

#[derive(Clone)]
struct TouchPriceBaseline {
    /// 上一张有效快照时刻（当前区间左端）；None 表示尚未进入任何两快照区间。
    last_snap_ns: Option<i64>,
    /// 当前区间内逐笔成交价的 running 最大值。
    cur_max: f64,
    /// 当前区间内逐笔成交价的 running 最小值。
    cur_min: f64,
    /// 已产出结果或已结束，不再处理后续事件（仅首次触板）。
    done: bool,
    /// 上次滚动 emit 的 10 秒桶号（`i64::MIN` = 还没 emit 过）。
    last_emit_bk: i64,
}

impl TouchPriceBaseline {
    fn new() -> Self {
        Self {
            last_snap_ns: None,
            cur_max: f64::NEG_INFINITY,
            cur_min: f64::INFINITY,
            done: false,
            last_emit_bk: i64::MIN,
        }
    }

    /// 用给定区间极值 emit 一次（`right` = 触板 t0 或滚动此刻）。
    fn emit_snapshot(&self, ctx: &mut SignalContext, right: i64, px_max: f64, px_min: f64) {
        let t0_ms = day_ms(right) as f64;
        let mut sd = SignalData::scalar(self.name(), ctx.symbol, right, px_max);
        sd.values.clear();
        sd.values.push(("trd_px_max_bar3s".to_string(), px_max));
        sd.values.push(("trd_px_min_bar3s".to_string(), px_min));
        sd.values.push(("limit_px_recorded".to_string(), px_max));
        sd.values.push(("t0_at_t0".to_string(), t0_ms));
        ctx.emit(sd);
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
        let (px_max, px_min) = (self.cur_max, self.cur_min);
        self.emit_snapshot(ctx, ts, px_max, px_min);
    }

    fn from_json(_json: &str) -> Self {
        Self::new()
    }
}

impl Signal for TouchPriceBaseline {
    fn name(&self) -> &str {
        "touch_price_baseline"
    }

    fn on_tick(&mut self, tick: &Tick, ctx: &mut SignalContext) {
        if self.done {
            return;
        }
        if !tick.is_valid() {
            return;
        }
        if day_ms(tick.data_time) < OPEN_DAY_MS {
            return;
        }

        let cur = tick.data_time;
        // 涨停判定：快照级算法 (last_price - high_limit).abs() < 1e-6
        let is_limit = tick.high_limit > 0.0 && (tick.last_price - tick.high_limit).abs() < 1e-6;

        if is_limit {
            // 触板快照：t0 = 本快照时刻，区间 [上一张快照, t0) 的成交价极值已随逐笔增量累计。
            if self.last_snap_ns.is_some() && self.cur_max.is_finite() && self.cur_min.is_finite() {
                self.emit_snapshot(ctx, cur, self.cur_max, self.cur_min);
            }
            self.done = true;
            return;
        }

        // 未触板：本快照闭合上一区间 → 先按 10 秒节拍滚动 emit（右端=现在，`*_at_t0` 用现在），
        // 再把本快照作为下一区间左端并重置极值。
        if self.last_snap_ns.is_some() && self.cur_max.is_finite() && self.cur_min.is_finite() {
            self.maybe_emit_rolling(ctx, cur);
        }
        self.last_snap_ns = Some(cur);
        self.cur_max = f64::NEG_INFINITY;
        self.cur_min = f64::INFINITY;
    }

    fn on_transaction(&mut self, t: &Transaction, _ctx: &mut SignalContext) {
        if self.done {
            return;
        }
        if t.is_szse_cancel() || t.price <= 0.0 {
            return;
        }
        if day_ms(t.data_time) < OPEN_DAY_MS {
            return;
        }
        // 尚无区间左端（首张快照之前）不累计。
        if self.last_snap_ns.is_none() {
            return;
        }
        if t.price > self.cur_max {
            self.cur_max = t.price;
        }
        if t.price < self.cur_min {
            self.cur_min = t.price;
        }
    }

    fn on_stop(&mut self, _ctx: &mut SignalContext) {
        // 两快照区间以触板快照为右端；日末未出现触板快照则不输出。
    }
}

impl_signal_factory!(TouchPriceBaseline);

#[unsafe(no_mangle)]
pub extern "C" fn create_signal_factory(p: *const c_char) -> *mut c_void {
    let json = if p.is_null() {
        "{}"
    } else {
        unsafe { CStr::from_ptr(p) }.to_str().unwrap_or("{}")
    };
    Box::into_raw(Box::new(TouchPriceBaseline::from_json(json))) as *mut c_void
}

#[unsafe(no_mangle)]
pub extern "C" fn factory_create_signal(f: *mut c_void) -> *mut c_void {
    Box::into_raw(Box::new(unsafe { &*(f as *const TouchPriceBaseline) }.create())) as *mut c_void
}

#[unsafe(no_mangle)]
pub extern "C" fn destroy_signal_factory(f: *mut c_void) {
    if !f.is_null() {
        unsafe { drop(Box::from_raw(f as *mut TouchPriceBaseline)); }
    }
}

#[unsafe(no_mangle)]
pub extern "C" fn destroy_signal(s: *mut c_void) {
    if !s.is_null() {
        unsafe { drop(Box::from_raw(s as *mut Box<dyn Signal>)); }
    }
}