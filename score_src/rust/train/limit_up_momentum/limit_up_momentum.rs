//! `limit_up_momentum` —— 最新 tick 价格首次逼近涨停价时的多窗口动量信号。
//!
//! 规则来源：用户给出的第 6 节因子定义，以及后续两处修订。
//! - 触发：`high_limit - last_price <= high_limit * 0.005` 当日第一次成立时发送一次；
//! - 窗口：以触发 tick 时间 T 为右边界，按墙钟时间回看 [09:30, 15:00]；
//! - 涨幅：`(price(T) - price(T-N秒)) / price(T-N秒)`；
//! - 成交额占比：`sum(tick.turnover in (T-N秒, T]) / tick.acc_turnover`。
//!
//! 口径说明：
//! - 按用户描述中的“当前实现”，成交额占比分子使用 tick 自带的 `turnover`，
//!   不使用 `volume * price` 现场重算，避免与 `acc_turnover` 的口径/单位不一致；
//! - T-N 秒没有恰好落在 tick 上时，取不晚于该墙钟时点的最后一条 tick 价格（边界时点计入）；
//!   午休没有 tick，因此自然跳过，不另做时段平移；
//! - 涨停发生在开盘 N 秒内、T-N 早于当天首笔 tick 时，没有更早参考价，
//!   退化为“当天最早可得价”（从首笔 tick 起算），窗口内成交额仍按 `(T-N, T]` 统计。

use std::collections::VecDeque;
use std::ffi::{CStr, c_void};
use std::os::raw::c_char;

use market_data_types::{SignalData, Tick};
use signal::{Signal, SignalContext, SignalFactory, impl_signal_factory};

const NS_PER_SEC: i64 = 1_000_000_000;
const NS_PER_DAY: i64 = 86_400 * NS_PER_SEC;
const BEIJING_OFFSET_NS: i64 = 8 * 3600 * NS_PER_SEC;
const SESSION_OPEN_NS: i64 = (9 * 3600 + 30 * 60) as i64 * NS_PER_SEC;
const SESSION_CLOSE_NS: i64 = 15 * 3600 * NS_PER_SEC;
/// 触发条件：`high_limit - last_price <= high_limit * LIMIT_PROXIMITY_RATIO`。
const LIMIT_PROXIMITY_RATIO: f64 = 0.005;
const EPS: f64 = 1e-9;

#[derive(Clone, Debug)]
struct TickPoint {
    ts: i64,
    price: f64,
    turnover: f64,
}

/// 每个 symbol 一个实例；状态只保留当日触发前的 tick 窗口。
#[derive(Clone, Debug)]
pub struct LimitUpMomentumSignal {
    ticks: VecDeque<TickPoint>,
    triggered: bool,
    day_key: Option<i64>,
}

impl Default for LimitUpMomentumSignal {
    fn default() -> Self {
        Self::new()
    }
}

impl LimitUpMomentumSignal {
    pub fn new() -> Self {
        Self {
            ticks: VecDeque::new(),
            triggered: false,
            day_key: None,
        }
    }

    fn from_json(_json: &str) -> Self {
        // 当前定义没有可调参数；窗口和涨停邻近比例固定在源码中。
        Self::new()
    }

    fn reset_for_day(&mut self, day_key: i64) {
        self.ticks.clear();
        self.triggered = false;
        self.day_key = Some(day_key);
    }

    fn beijing_tod(data_time: i64) -> i64 {
        (data_time + BEIJING_OFFSET_NS).rem_euclid(NS_PER_DAY)
    }

    fn beijing_day(data_time: i64) -> i64 {
        (data_time + BEIJING_OFFSET_NS).div_euclid(NS_PER_DAY)
    }

    /// 返回不晚于 cutoff 的最后一条 tick 价格（边界时点计入）。
    ///
    /// cutoff 早于当天首笔 tick 时没有更早参考价，退化为“当天最早可得价”，
    /// 即当天首笔 tick 的价格，从首笔起算。
    fn price_at_or_before(&self, cutoff: i64) -> Option<f64> {
        let idx = self
            .ticks
            .partition_point(|point| point.ts <= cutoff);
        if idx == 0 {
            self.ticks.front().map(|point| point.price)
        } else {
            self.ticks.get(idx - 1).map(|point| point.price)
        }
    }

    /// 返回 (cutoff, T] 内的 tick turnover 之和。
    fn turnover_after(&self, cutoff: i64) -> f64 {
        self.ticks
            .iter()
            .filter(|point| point.ts > cutoff)
            .map(|point| point.turnover)
            .sum()
    }

    fn price_return(&self, current_price: f64, window_sec: i64, trigger_ts: i64) -> f64 {
        let cutoff = trigger_ts - window_sec * NS_PER_SEC;
        match self.price_at_or_before(cutoff) {
            Some(base_price) if base_price > 0.0 && base_price.is_finite() => {
                (current_price - base_price) / base_price
            }
            _ => f64::NAN,
        }
    }

    fn turnover_share(
        &self,
        window_sec: i64,
        trigger_ts: i64,
        acc_turnover: f64,
    ) -> f64 {
        if !acc_turnover.is_finite() || acc_turnover <= 0.0 {
            return f64::NAN;
        }
        let cutoff = trigger_ts - window_sec * NS_PER_SEC;
        self.turnover_after(cutoff) / acc_turnover
    }

    fn emit_once(&self, tick: &Tick, ctx: &mut SignalContext) {
        let ret_3s = self.price_return(tick.last_price, 3, tick.data_time);
        let ret_10s = self.price_return(tick.last_price, 10, tick.data_time);
        let ret_30s = self.price_return(tick.last_price, 30, tick.data_time);
        let ret_600s = self.price_return(tick.last_price, 600, tick.data_time);

        let share_3s = self.turnover_share(3, tick.data_time, tick.acc_turnover);
        let share_10s = self.turnover_share(10, tick.data_time, tick.acc_turnover);
        let share_30s = self.turnover_share(30, tick.data_time, tick.acc_turnover);
        let share_600s = self.turnover_share(600, tick.data_time, tick.acc_turnover);

        // 用户定义中 ret_600s 对应主值 `value = ret_600s`，其余为具名分量。
        let mut signal = SignalData::scalar(
            self.name(),
            ctx.symbol,
            tick.data_time,
            ret_600s,
        );
        signal.values.push(("ret_3s".to_string(), ret_3s));
        signal.values.push(("ret_10s".to_string(), ret_10s));
        signal.values.push(("ret_30s".to_string(), ret_30s));
        signal
            .values
            .push(("turnover_share_3s".to_string(), share_3s));
        signal
            .values
            .push(("turnover_share_10s".to_string(), share_10s));
        signal
            .values
            .push(("turnover_share_30s".to_string(), share_30s));
        signal
            .values
            .push(("turnover_share_600s".to_string(), share_600s));
        ctx.emit(signal);
    }
}

impl Signal for LimitUpMomentumSignal {
    fn name(&self) -> &str {
        "limit_up_momentum"
    }

    fn on_start(&mut self, _ctx: &mut SignalContext) {
        self.ticks.clear();
        self.triggered = false;
        self.day_key = None;
    }

    fn on_tick(&mut self, tick: &Tick, ctx: &mut SignalContext) {
        let day_key = Self::beijing_day(tick.data_time);
        if self.day_key != Some(day_key) {
            self.reset_for_day(day_key);
        }

        let tod = Self::beijing_tod(tick.data_time);
        if tod < SESSION_OPEN_NS || tod > SESSION_CLOSE_NS {
            return;
        }
        if !tick.is_valid() || self.triggered {
            return;
        }

        let point = TickPoint {
            ts: tick.data_time,
            price: tick.last_price,
            turnover: tick.turnover,
        };

        // 触发：high_limit - last_price <= high_limit * 0.005（边界值计入）。
        // 涨停价无效时该 tick 只进入窗口，不参与触发判定。
        let near_limit = tick.high_limit > 0.0
            && tick.high_limit.is_finite()
            && tick.high_limit - tick.last_price
                <= tick.high_limit * LIMIT_PROXIMITY_RATIO + EPS;

        self.ticks.push_back(point);
        if !near_limit {
            return;
        }

        self.triggered = true;
        self.emit_once(tick, ctx);
    }
}

impl_signal_factory!(LimitUpMomentumSignal);

#[unsafe(no_mangle)]
pub extern "C" fn create_signal_factory(p: *const c_char) -> *mut c_void {
    let json = if p.is_null() {
        "{}"
    } else {
        unsafe { CStr::from_ptr(p) }.to_str().unwrap_or("{}")
    };
    Box::into_raw(Box::new(LimitUpMomentumSignal::from_json(json))) as *mut c_void
}

#[unsafe(no_mangle)]
pub extern "C" fn factory_create_signal(f: *mut c_void) -> *mut c_void {
    let factory = unsafe { &*(f as *const LimitUpMomentumSignal) };
    Box::into_raw(Box::new(factory.create())) as *mut c_void
}

#[unsafe(no_mangle)]
pub extern "C" fn destroy_signal_factory(f: *mut c_void) {
    if !f.is_null() {
        unsafe { drop(Box::from_raw(f as *mut LimitUpMomentumSignal)); }
    }
}

#[unsafe(no_mangle)]
pub extern "C" fn destroy_signal(s: *mut c_void) {
    if !s.is_null() {
        unsafe { drop(Box::from_raw(s as *mut Box<dyn Signal>)); }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use market_data_types::Tick;

    fn data_time(h: i64, m: i64, s: i64) -> i64 {
        (h * 3600 + m * 60 + s) as i64 * NS_PER_SEC - BEIJING_OFFSET_NS
    }

    fn make_tick(ts: i64, price: f64, turnover: f64, acc_turnover: f64) -> Tick {
        Tick {
            symbol: "SZ300528".to_string(),
            data_time: ts,
            last_price: price,
            pre_close: 10.0,
            open: 10.0,
            high: price,
            low: 10.0,
            high_limit: 12.0,
            low_limit: 8.0,
            bid_price: [price; 10],
            ask_price: [price; 10],
            bid_volume: [100; 10],
            ask_volume: [100; 10],
            volume: 100,
            acc_volume: 400,
            turnover,
            acc_turnover,
            match_items: 1,
            total_bid_vol: 1000,
            total_ask_vol: 1000,
        }
    }

    fn make_ctx(buf: &mut Vec<SignalData>) -> SignalContext<'_> {
        SignalContext::new("SZ300528", data_time(9, 30, 0), buf)
    }

    fn feed(sig: &mut LimitUpMomentumSignal, buf: &mut Vec<SignalData>, tick: Tick) {
        let mut ctx = SignalContext::new("SZ300528", tick.data_time, buf);
        sig.on_tick(&tick, &mut ctx);
    }

    #[test]
    fn first_crossing_emits_all_windows_once() {
        let mut sig = LimitUpMomentumSignal::new();
        let mut buf = Vec::new();
        {
            let mut ctx = make_ctx(&mut buf);
            sig.on_start(&mut ctx);
        }

        feed(&mut sig, &mut buf, make_tick(data_time(9, 30, 0), 10.00, 100.0, 100.0));
        feed(&mut sig, &mut buf, make_tick(data_time(9, 39, 0), 10.20, 200.0, 300.0));
        feed(&mut sig, &mut buf, make_tick(data_time(9, 40, 0), 10.30, 300.0, 600.0));
        // high_limit = 12，12 - 11.94 = 0.06 == 12 * 0.005，边界值计入，触发。
        feed(&mut sig, &mut buf, make_tick(data_time(9, 40, 3), 11.94, 400.0, 1000.0));

        assert_eq!(buf.len(), 1);
        let out = &buf[0];
        let expected = [
            ("ret_3s", 11.94 / 10.30 - 1.0),
            ("ret_10s", 11.94 / 10.20 - 1.0),
            ("ret_30s", 11.94 / 10.20 - 1.0),
        ];
        for (name, value) in expected {
            assert!((out.get(name).unwrap() - value).abs() < 1e-12, "{name}");
        }
        assert!((out.value().unwrap() - (11.94 / 10.00 - 1.0)).abs() < 1e-12);
        assert!((out.get("turnover_share_3s").unwrap() - 0.4).abs() < 1e-12);
        assert!((out.get("turnover_share_10s").unwrap() - 0.7).abs() < 1e-12);
        assert!((out.get("turnover_share_30s").unwrap() - 0.7).abs() < 1e-12);
        assert!((out.get("turnover_share_600s").unwrap() - 0.9).abs() < 1e-12);

        // 触发后不再发送。
        feed(&mut sig, &mut buf, make_tick(data_time(9, 40, 4), 11.95, 100.0, 1100.0));
        assert_eq!(buf.len(), 1);
    }

    #[test]
    fn pre_open_and_below_limit_ticks_do_not_trigger() {
        let mut sig = LimitUpMomentumSignal::new();
        let mut buf = Vec::new();
        {
            let mut ctx = make_ctx(&mut buf);
            sig.on_start(&mut ctx);
        }

        // 09:29:59 已在涨停附近：不在 [09:30, 15:00] 内，忽略。
        feed(&mut sig, &mut buf, make_tick(data_time(9, 29, 59), 11.95, 100.0, 100.0));
        assert!(buf.is_empty());

        // 09:30:00 距离涨停价 0.10 > 0.06，尚未触发。
        feed(&mut sig, &mut buf, make_tick(data_time(9, 30, 0), 11.90, 100.0, 200.0));
        assert!(buf.is_empty());

        // 09:30:03 首次进入涨停邻近区间。
        feed(&mut sig, &mut buf, make_tick(data_time(9, 30, 3), 11.94, 100.0, 300.0));
        assert_eq!(buf.len(), 1);

        // 开盘初期 T-N 早于当天首笔 tick：退化为当天最早可得价（首笔 11.90），
        // 因此 ret_3s / ret_600s 都以 11.90 为基准，而不是 NaN 或 0。
        let expected = 11.94 / 11.90 - 1.0;
        assert!((buf[0].get("ret_3s").unwrap() - expected).abs() < 1e-12);
        assert!((buf[0].value().unwrap() - expected).abs() < 1e-12);
        // 成交额窗口仍按 (T-N, T] 统计。
        assert!((buf[0].get("turnover_share_600s").unwrap() - 200.0 / 300.0).abs() < 1e-12);
    }

    #[test]
    fn first_tick_at_limit_uses_itself_as_reference() {
        let mut sig = LimitUpMomentumSignal::new();
        let mut buf = Vec::new();
        {
            let mut ctx = make_ctx(&mut buf);
            sig.on_start(&mut ctx);
        }

        // 首笔 tick 即在涨停邻近区间：所有 N 秒参考价都退化为该首笔价格，涨幅为 0。
        feed(&mut sig, &mut buf, make_tick(data_time(9, 30, 0), 11.94, 100.0, 100.0));

        assert_eq!(buf.len(), 1);
        let out = &buf[0];
        for name in ["ret_3s", "ret_10s", "ret_30s"] {
            assert_eq!(out.get(name).unwrap(), 0.0, "{name}");
        }
        assert_eq!(out.value().unwrap(), 0.0);
        assert!((out.get("turnover_share_3s").unwrap() - 1.0).abs() < 1e-12);
    }

    #[test]
    fn invalid_high_limit_never_triggers() {
        let mut sig = LimitUpMomentumSignal::new();
        let mut buf = Vec::new();
        {
            let mut ctx = make_ctx(&mut buf);
            sig.on_start(&mut ctx);
        }

        let mut tick = make_tick(data_time(9, 30, 0), 11.95, 100.0, 100.0);
        tick.high_limit = 0.0;
        feed(&mut sig, &mut buf, tick);
        assert!(buf.is_empty());

        let mut tick = make_tick(data_time(9, 30, 3), 11.95, 100.0, 200.0);
        tick.high_limit = f64::NAN;
        feed(&mut sig, &mut buf, tick);
        assert!(buf.is_empty());
    }

    #[test]
    fn day_boundary_resets_state() {
        let mut sig = LimitUpMomentumSignal::new();
        let mut buf = Vec::new();
        {
            let mut ctx = make_ctx(&mut buf);
            sig.on_start(&mut ctx);
        }

        feed(&mut sig, &mut buf, make_tick(data_time(9, 30, 0), 10.00, 100.0, 100.0));
        feed(&mut sig, &mut buf, make_tick(data_time(9, 40, 3), 11.94, 400.0, 1000.0));
        assert_eq!(buf.len(), 1);

        // 次日同一 symbol 的新实例状态，重新允许触发一次。
        let next_day = data_time(9, 30, 0) + NS_PER_DAY;
        feed(&mut sig, &mut buf, make_tick(next_day, 10.00, 100.0, 100.0));
        feed(
            &mut sig,
            &mut buf,
            make_tick(next_day + 3 * NS_PER_SEC, 11.94, 400.0, 500.0),
        );
        assert_eq!(buf.len(), 2);
    }
}