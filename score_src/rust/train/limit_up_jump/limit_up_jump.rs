//! 涨停前价格跳跃 `limit_up_jump`.
//!
//! 统计窗口 [09:30, 15:00]。每天第一笔连续竞价 tick 只更新“上一笔”缓存，
//! 不计算跳跃与 EWMA。跳跃先用上一笔 tick 的盘口计算，再更新缓存。
//! 最新价首次进入涨停价 `high_limit` 的 0.5% 容忍带时触发；触发 tick 先计入跳跃再冻结输出。
//! 未触发的交易日不输出。

use std::ffi::CStr;
use std::os::raw::{c_char, c_void};

use market_data_types::Tick;
use signal::{impl_signal_factory, Signal, SignalContext, SignalData, SignalFactory};

const SIGNAL_NAME: &str = "limit_up_jump";

/// EWMA 半衰期（秒），输出顺序与字段名一致。
const HALF_LIVES: [f64; 5] = [10.0, 30.0, 60.0, 300.0, 600.0];
const EWA1_FIELDS: [&str; 5] = [
    "tick_jump_ewa_10s",
    "tick_jump_ewa_30s",
    "tick_jump_ewa_60s",
    "tick_jump_ewa_300s",
    "tick_jump_ewa_600s",
];
const EWA2_FIELDS: [&str; 5] = [
    "huge_jump_ewa_10s",
    "huge_jump_ewa_30s",
    "huge_jump_ewa_60s",
    "huge_jump_ewa_300s",
    "huge_jump_ewa_600s",
];

/// 涨停触发容忍带：`high_limit - price <= high_limit × 0.005`。
const LIMIT_TOLERANCE_RATIO: f64 = 0.005;

const NS_PER_SEC: f64 = 1_000_000_000.0;
const BEIJING_OFFSET_NS: i64 = 8 * 3600 * 1_000_000_000;
const NS_PER_DAY: i64 = 86_400_000_000_000;
/// 09:30:00 北京时间。
const WINDOW_START_NS: i64 = 34_200_000_000_000;
/// 15:00:00 北京时间。
const WINDOW_END_NS: i64 = 54_000_000_000_000;

#[derive(Clone)]
pub struct LimitUpJumpSignal {
    /// 当天是否已写入上一笔 tick 缓存。
    has_prev: bool,
    prev_ask1: f64,
    prev_bid1: f64,
    prev_ask2: f64,
    prev_bid2: f64,
    prev_ts: i64,
    /// 一档跳跃累计和。
    sum_j1: f64,
    /// 二档“大跳跃”累计和。
    sum_j2: f64,
    /// 一档半衰期 EWMA（日初初值 0）。
    ewa1: [f64; 5],
    /// 二档半衰期 EWMA（日初初值 0）。
    ewa2: [f64; 5],
    triggered: bool,
    trigger_ts: i64,
    values: [f64; 12],
}

impl LimitUpJumpSignal {
    pub fn new() -> Self {
        Self {
            has_prev: false,
            prev_ask1: 0.0,
            prev_bid1: 0.0,
            prev_ask2: 0.0,
            prev_bid2: 0.0,
            prev_ts: 0,
            sum_j1: 0.0,
            sum_j2: 0.0,
            ewa1: [0.0; 5],
            ewa2: [0.0; 5],
            triggered: false,
            trigger_ts: 0,
            values: [0.0; 12],
        }
    }

    /// metadata `[signal.impl.params]` 为空，忽略 JSON。
    pub fn from_json(_json: &str) -> Self {
        Self::new()
    }

    fn reset_day(&mut self) {
        let fresh = Self::new();
        *self = fresh;
    }

    fn update_prev(&mut self, tick: &Tick) {
        self.prev_ask1 = tick.ask_price[0];
        self.prev_bid1 = tick.bid_price[0];
        self.prev_ask2 = tick.ask_price[1];
        self.prev_bid2 = tick.bid_price[1];
        self.prev_ts = tick.data_time;
        self.has_prev = true;
    }

    /// 最新价进入涨停价 `high_limit` 的 0.5% 容忍带即触发。
    fn is_trigger(&self, tick: &Tick) -> bool {
        tick.high_limit - tick.last_price <= tick.high_limit * LIMIT_TOLERANCE_RATIO
    }

    fn freeze(&mut self, tick: &Tick) {
        self.values = [
            self.sum_j1,
            self.ewa1[0],
            self.ewa1[1],
            self.ewa1[2],
            self.ewa1[3],
            self.ewa1[4],
            self.sum_j2,
            self.ewa2[0],
            self.ewa2[1],
            self.ewa2[2],
            self.ewa2[3],
            self.ewa2[4],
        ];
        self.trigger_ts = tick.data_time;
        self.triggered = true;
    }

    /// 触发 tick 冻结后立即输出；值在触发刻已定型，后续 tick 不再改写。
    fn emit_triggered(&self, ctx: &mut SignalContext) {
        let mut data =
            SignalData::scalar(SIGNAL_NAME, ctx.symbol, self.trigger_ts, self.values[0]);
        for i in 0..EWA1_FIELDS.len() {
            data = data.with_value(EWA1_FIELDS[i], self.values[1 + i]);
        }
        data = data.with_value("huge_jump_sum", self.values[6]);
        for i in 0..EWA2_FIELDS.len() {
            data = data.with_value(EWA2_FIELDS[i], self.values[7 + i]);
        }
        ctx.emit(data);
    }
}

impl Signal for LimitUpJumpSignal {
    fn name(&self) -> &str {
        SIGNAL_NAME
    }

    fn on_start(&mut self, _ctx: &mut SignalContext) {
        self.reset_day();
    }

    fn on_tick(&mut self, tick: &Tick, ctx: &mut SignalContext) {
        if self.triggered {
            return;
        }

        let bj_ns = (tick.data_time + BEIJING_OFFSET_NS).rem_euclid(NS_PER_DAY);
        if bj_ns < WINDOW_START_NS || bj_ns > WINDOW_END_NS {
            return;
        }

        if !self.has_prev {
            // 每天第一笔连续竞价 tick 没有上一笔：只写缓存，不更新跳跃与 EWMA。
            self.update_prev(tick);
        } else {
            let price = tick.last_price;
            let j1 = if price > self.prev_ask1 {
                1.0
            } else if price < self.prev_bid1 {
                -1.0
            } else {
                0.0
            };
            let j2 = if price > self.prev_ask2 {
                1.0
            } else if price < self.prev_bid2 {
                -1.0
            } else {
                0.0
            };

            let dt_sec = ((tick.data_time - self.prev_ts).max(0) as f64) / NS_PER_SEC;

            self.sum_j1 += j1;
            self.sum_j2 += j2;
            for i in 0..HALF_LIVES.len() {
                let w = 0.5_f64.powf(dt_sec / HALF_LIVES[i]);
                self.ewa1[i] = w * self.ewa1[i] + (1.0 - w) * j1;
                self.ewa2[i] = w * self.ewa2[i] + (1.0 - w) * j2;
            }

            self.update_prev(tick);
        }

        // 触发 tick 先计入跳跃，再冻结，并在本次 on_tick 内立即输出。
        if self.is_trigger(tick) {
            self.freeze(tick);
            self.emit_triggered(ctx);
        }
    }
}

impl_signal_factory!(LimitUpJumpSignal);

#[unsafe(no_mangle)]
pub extern "C" fn create_signal_factory(p: *const c_char) -> *mut c_void {
    let json = if p.is_null() {
        "{}"
    } else {
        unsafe { CStr::from_ptr(p) }.to_str().unwrap_or("{}")
    };
    Box::into_raw(Box::new(LimitUpJumpSignal::from_json(json))) as *mut c_void
}

#[unsafe(no_mangle)]
pub extern "C" fn factory_create_signal(f: *mut c_void) -> *mut c_void {
    Box::into_raw(Box::new(unsafe { &*(f as *const LimitUpJumpSignal) }.create())) as *mut c_void
}

#[unsafe(no_mangle)]
pub extern "C" fn destroy_signal_factory(f: *mut c_void) {
    if !f.is_null() {
        unsafe { drop(Box::from_raw(f as *mut LimitUpJumpSignal)); }
    }
}

#[unsafe(no_mangle)]
pub extern "C" fn destroy_signal(s: *mut c_void) {
    if !s.is_null() {
        unsafe { drop(Box::from_raw(s as *mut Box<dyn Signal>)); }
    }
}