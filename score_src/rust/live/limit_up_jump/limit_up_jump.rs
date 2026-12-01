//! 价格跳跃 `limit_up_jump`（周期快照版）。
//!
//! 统计窗口 [09:20, 15:00]。每天第一笔窗口内 tick 只更新“上一笔”缓存，
//! 不计算跳跃与 EWMA。跳跃先用上一笔 tick 的盘口计算，再更新缓存。
//! 不再有「涨停邻近」触发条件：自 09:20:00 起按墙钟整 10 秒网格（09:20:00 /
//! 09:20:10 / …），上跨网格边界后的第一笔 tick 在 `on_tick` 输出一次当时的累计跳跃与 EWMA；
//! 窗口外的交易日不输出。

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

const NS_PER_SEC: f64 = 1_000_000_000.0;
const NS_PER_SEC_I64: i64 = 1_000_000_000;
const BEIJING_OFFSET_NS: i64 = 8 * 3600 * 1_000_000_000;
const NS_PER_DAY: i64 = 86_400_000_000_000;
/// 09:20:00 北京时间。
const WINDOW_START_NS: i64 = 33_600_000_000_000;
/// 15:00:00 北京时间。
const WINDOW_END_NS: i64 = 54_000_000_000_000;
/// emit 网格起点：09:20:00（北京日内纳秒）。
const EMIT_START_NS: i64 = WINDOW_START_NS;
/// emit 网格周期：10 秒。
const EMIT_PERIOD_NS: i64 = 10 * NS_PER_SEC_I64;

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
    /// 上一次 emit 命中的 10 秒网格编号（自 09:20:00 起）；-1 表示尚未 emit。
    last_grid: i64,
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
            last_grid: -1,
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

    /// 事件时间是否跨越了新的 10 秒网格点；跨越则记录并返回 true。
    ///
    /// 网格自 09:20:00 起按墙钟对齐，跨越边界后的第一笔 tick 负责 emit。
    fn grid_due(&mut self, ts: i64) -> bool {
        let tod = (ts + BEIJING_OFFSET_NS).rem_euclid(NS_PER_DAY);
        if tod < EMIT_START_NS {
            return false;
        }
        let grid = (tod - EMIT_START_NS) / EMIT_PERIOD_NS;
        if grid > self.last_grid {
            self.last_grid = grid;
            true
        } else {
            false
        }
    }

    /// 输出当前累计跳跃与 EWMA 快照；事件时间取本笔 tick。
    fn emit_snapshot(&self, tick: &Tick, ctx: &mut SignalContext) {
        let mut data = SignalData::scalar(SIGNAL_NAME, ctx.symbol, tick.data_time, self.sum_j1);
        for i in 0..EWA1_FIELDS.len() {
            data = data.with_value(EWA1_FIELDS[i], self.ewa1[i]);
        }
        data = data.with_value("huge_jump_sum", self.sum_j2);
        for i in 0..EWA2_FIELDS.len() {
            data = data.with_value(EWA2_FIELDS[i], self.ewa2[i]);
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
        let bj_ns = (tick.data_time + BEIJING_OFFSET_NS).rem_euclid(NS_PER_DAY);
        if bj_ns < WINDOW_START_NS || bj_ns > WINDOW_END_NS {
            return;
        }

        if !self.has_prev {
            // 每天第一笔窗口内 tick 没有上一笔：只写缓存，不更新跳跃与 EWMA。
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

        // 每跨过一个 10 秒网格点输出一次当时快照（无涨停触发条件）。
        if self.grid_due(tick.data_time) {
            self.emit_snapshot(tick, ctx);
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
// ── 单元测试 ─────────────────────────────────────────────────────────────────

#[cfg(test)]
mod tests {
    use super::*;

    fn at(sec_of_day: i64) -> i64 {
        sec_of_day * NS_PER_SEC_I64 - BEIJING_OFFSET_NS
    }

    fn make_tick(ts: i64, price: f64, bid1: f64, ask1: f64) -> Tick {
        let mut bid_price = [0.0_f64; 10];
        let mut ask_price = [0.0_f64; 10];
        bid_price[0] = bid1;
        ask_price[0] = ask1;
        Tick {
            symbol: "SZ000586".to_string(),
            data_time: ts,
            last_price: price,
            pre_close: 10.0,
            open: 10.0,
            high: price,
            low: 10.0,
            high_limit: 11.0,
            low_limit: 9.0,
            bid_price,
            ask_price,
            bid_volume: [100; 10],
            ask_volume: [100; 10],
            volume: 0,
            acc_volume: 0,
            turnover: 0.0,
            acc_turnover: 0.0,
            match_items: 0,
            total_bid_vol: 0,
            total_ask_vol: 0,
        }
    }

    fn feed(sig: &mut LimitUpJumpSignal, buf: &mut Vec<SignalData>, tick: Tick) {
        let mut ctx = SignalContext::new("SZ000586", tick.data_time, buf);
        sig.on_tick(&tick, &mut ctx);
    }

    fn new_sig() -> LimitUpJumpSignal {
        let mut sig = LimitUpJumpSignal::new();
        let mut buf = Vec::new();
        {
            let mut ctx = SignalContext::new("SZ000586", 0, &mut buf);
            sig.on_start(&mut ctx);
        }
        sig
    }

    #[test]
    fn emits_every_10s_from_0920() {
        let mut sig = new_sig();
        let mut buf = Vec::new();

        // 09:19:59 窗口外：不输出
        feed(&mut sig, &mut buf, make_tick(at(9 * 3600 + 19 * 60 + 59), 10.0, 9.99, 10.01));
        assert!(buf.is_empty());

        // 09:20:00 首笔只写缓存，同时命中网格 0 → 输出一次（值全 0）
        feed(&mut sig, &mut buf, make_tick(at(9 * 3600 + 20 * 60), 10.0, 9.99, 10.01));
        assert_eq!(buf.len(), 1);
        assert_eq!(buf[0].value().unwrap(), 0.0);

        // 09:20:05 同一网格内：更新状态但不输出
        feed(&mut sig, &mut buf, make_tick(at(9 * 3600 + 20 * 60 + 5), 10.02, 10.01, 10.03));
        assert_eq!(buf.len(), 1);

        // 09:20:10 跨网格：输出当时的累计跳跃（一档向上跳 1 次）
        feed(&mut sig, &mut buf, make_tick(at(9 * 3600 + 20 * 60 + 10), 10.02, 10.01, 10.03));
        assert_eq!(buf.len(), 2);
        assert!((buf[1].value().unwrap() - 1.0).abs() < 1e-12);

        // 09:20:15 同网格：不再输出
        feed(&mut sig, &mut buf, make_tick(at(9 * 3600 + 20 * 60 + 15), 10.04, 10.03, 10.05));
        assert_eq!(buf.len(), 2);
    }

    #[test]
    fn emit_times_are_grid_driven_not_single_shot() {
        let mut sig = new_sig();
        let mut buf = Vec::new();
        for s in 0..=30 {
            feed(
                &mut sig,
                &mut buf,
                make_tick(at(9 * 3600 + 20 * 60 + s), 10.0, 9.99, 10.01),
            );
        }
        // 09:20:00 / 09:20:10 / 09:20:20 / 09:20:30 → 4 次
        assert_eq!(buf.len(), 4);
    }
}
