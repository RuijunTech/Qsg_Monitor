//! 涨停时间因子（limit_up_time）原生 hlib 实现。
//!
//! 用户定义：统计窗口为 `[09:30:00, 15:00:00]`（含端点），扫描每日 tick 快照，记录最新价
//! 首次满足 `high_limit - last_price <= high_limit * 0.005`（距涨停价 0.5% 以内）的时刻。
//! 每个股票一个独立 Signal 实例：
//! - 逐事件维护“是否已经首次触发”的状态；首次命中时立即输出一次并锁定，
//!   后续快照不再改写；
//! - 输出 `limit_up_time`：触发时刻的北京时间 `HHMMSSFFF` 整数，例如 14:00:00.000 →
//!   140000000.0；
//! - 输出 `seconds_from_open`：自 09:30 开盘至触发的交易秒数，扣除 11:30-13:00；
//! - 输出 `value`：交易秒数的自然对数 `ln(1 + 秒数)`（用户确认，避免 0 秒时无定义）。
//!
//! 有效快照口径与行情数据一致：最新价、涨停价需为正；买一、卖一同时不大于 0 视为
//! 无效行情，涨跌停时单边最优价为 0 属正常行情。全天未满足涨停价条件的股票不输出，
//! 不在 `on_stop` 补发 0 值、不补零、不补收盘事件。输出使用命中快照的真实
//! `data_time` 作为事件时间。

use std::ffi::{CStr, c_char, c_void};

use market_data_types::{SignalData, Tick};
use signal::{Signal, SignalContext, SignalFactory, impl_signal_factory};

/// 距涨停价的判定容差：`high_limit - last_price <= high_limit * 0.005`。
const LIMIT_TOLERANCE: f64 = 0.005;
/// 统计窗口 `[09:30:00, 15:00:00]`（北京时间当日纳秒）。
const WINDOW_START_NS: i64 = 34_200 * 1_000_000_000;
const WINDOW_END_NS: i64 = 54_000 * 1_000_000_000;
/// 开盘 09:30、上午收盘 11:30、下午开盘 13:00（当日秒数）。
const OPEN_SECONDS: f64 = 34_200.0;
const LUNCH_START_SECONDS: f64 = 41_400.0;
const LUNCH_END_SECONDS: f64 = 46_800.0;
/// 北京时间相对 UTC 的偏移与一天的纳秒数。
const BEIJING_OFFSET_NS: i64 = 8 * 3_600 * 1_000_000_000;
const NS_PER_DAY: i64 = 86_400 * 1_000_000_000;

/// 单股票、单交易日的首次触发状态机。
#[derive(Clone)]
pub struct LimitUpTimeSignal {
    /// 当日是否已经首次达到阈值并输出。
    triggered: bool,
}

impl LimitUpTimeSignal {
    pub fn new() -> Self {
        Self { triggered: false }
    }

    /// metadata 的 `[signal.impl.params]` 预留入口；本因子无参数。
    pub fn from_json(_json: &str) -> Self {
        Self::new()
    }
}

impl Default for LimitUpTimeSignal {
    fn default() -> Self {
        Self::new()
    }
}

/// 北京时间的当日纳秒数。
fn beijing_ns_of_day(ts_ns: i64) -> i64 {
    (ts_ns + BEIJING_OFFSET_NS).rem_euclid(NS_PER_DAY)
}

/// 当日纳秒数转 HHMMSSFFF 整数（如 14:00:00.000 → 140000000.0）。
fn hhmmssfff(ns_of_day: i64) -> f64 {
    let secs = ns_of_day / 1_000_000_000;
    let millis = (ns_of_day / 1_000_000) % 1_000;
    let hh = secs / 3_600;
    let mm = (secs / 60) % 60;
    let ss = secs % 60;
    (hh * 10_000_000 + mm * 100_000 + ss * 1_000 + millis) as f64
}

/// 自 09:30 起计的交易秒数，扣除 11:30-13:00。
/// 统计窗口已限制在 09:30 之后，`开盘前按 0 计` 仅作兜底。
fn trading_seconds_from_open(seconds_of_day: f64) -> f64 {
    if seconds_of_day <= OPEN_SECONDS {
        0.0
    } else if seconds_of_day <= LUNCH_START_SECONDS {
        seconds_of_day - OPEN_SECONDS
    } else if seconds_of_day <= LUNCH_END_SECONDS {
        LUNCH_START_SECONDS - OPEN_SECONDS
    } else {
        (seconds_of_day - OPEN_SECONDS) - (LUNCH_END_SECONDS - LUNCH_START_SECONDS)
    }
}

impl Signal for LimitUpTimeSignal {
    fn name(&self) -> &str {
        "limit_up_time"
    }

    fn on_start(&mut self, _ctx: &mut SignalContext) {
        self.triggered = false;
    }

    fn on_tick(&mut self, tick: &Tick, ctx: &mut SignalContext) {
        // 只在当日首次满足阈值时输出一次；之后的状态与输出保持不变。
        if self.triggered {
            return;
        }

        if !(tick.last_price > 0.0) || !(tick.high_limit > 0.0) {
            return;
        }
        // 买一、卖一同时不大于 0 属无效行情；涨跌停单边为 0 正常。
        if tick.ask1() <= 0.0 && tick.bid1() <= 0.0 {
            return;
        }

        let ns_of_day = beijing_ns_of_day(tick.data_time);
        if ns_of_day < WINDOW_START_NS || ns_of_day > WINDOW_END_NS {
            return;
        }

        if tick.high_limit - tick.last_price > tick.high_limit * LIMIT_TOLERANCE + 1e-9 {
            return;
        }

        // 首次命中立即输出，事件时间取本条快照的真实行情时间。
        self.triggered = true;
        let seconds_of_day = ns_of_day as f64 / 1_000_000_000.0;
        let trading_seconds = trading_seconds_from_open(seconds_of_day);
        let value = trading_seconds.ln_1p();
        ctx.emit(
            SignalData::scalar(self.name(), ctx.symbol, tick.data_time, value)
                .with_value("limit_up_time", hhmmssfff(ns_of_day))
                .with_value("seconds_from_open", trading_seconds),
        );
    }
}

impl_signal_factory!(LimitUpTimeSignal);

#[unsafe(no_mangle)]
pub extern "C" fn create_signal_factory(p: *const c_char) -> *mut c_void {
    let json = if p.is_null() {
        "{}"
    } else {
        unsafe { CStr::from_ptr(p) }.to_str().unwrap_or("{}")
    };
    Box::into_raw(Box::new(LimitUpTimeSignal::from_json(json))) as *mut c_void
}

#[unsafe(no_mangle)]
pub extern "C" fn factory_create_signal(f: *mut c_void) -> *mut c_void {
    Box::into_raw(Box::new(unsafe { &*(f as *const LimitUpTimeSignal) }.create()))
        as *mut c_void
}

#[unsafe(no_mangle)]
pub extern "C" fn destroy_signal_factory(f: *mut c_void) {
    if !f.is_null() {
        unsafe { drop(Box::from_raw(f as *mut LimitUpTimeSignal)); }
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

    fn make_tick(
        seconds_of_day: f64,
        last_price: f64,
        high_limit: f64,
        ask1: f64,
        bid1: f64,
    ) -> Tick {
        let mut bid_price = [0.0_f64; 10];
        let mut ask_price = [0.0_f64; 10];
        bid_price[0] = bid1;
        ask_price[0] = ask1;
        Tick {
            symbol: "SZ000586".to_string(),
            data_time: (seconds_of_day * 1_000_000_000.0).round() as i64
                - BEIJING_OFFSET_NS,
            last_price,
            pre_close: high_limit / 1.1,
            open: high_limit / 1.1,
            high: last_price,
            low: high_limit / 1.1,
            high_limit,
            low_limit: 0.0,
            bid_price,
            ask_price,
            bid_volume: [0; 10],
            ask_volume: [0; 10],
            volume: 0,
            acc_volume: 0,
            turnover: 0.0,
            acc_turnover: 0.0,
            match_items: 0,
            total_bid_vol: 0,
            total_ask_vol: 0,
        }
    }

    /// 跑完一个交易日，返回缓冲中的全部输出。
    fn run_day(ticks: &[(f64, f64, f64, f64, f64)]) -> Vec<SignalData> {
        let mut sig = LimitUpTimeSignal::new();
        let mut pending = Vec::new();
        {
            let mut ctx = SignalContext::new("SZ000586", 0, &mut pending);
            sig.on_start(&mut ctx);
            for &(t, last, high_limit, ask1, bid1) in ticks {
                sig.on_tick(&make_tick(t, last, high_limit, ask1, bid1), &mut ctx);
            }
            sig.on_stop(&mut ctx);
        }
        pending
    }

    fn close(actual: f64, expected: f64, label: &str) {
        assert!(
            (actual - expected).abs() < 1e-9,
            "{label}: {actual} != {expected}"
        );
    }

    #[test]
    fn hhmmssfff_formats_milliseconds() {
        close(hhmmssfff(50_400_123_000_000), 140_000_123.0, "14:00:00.123");
        close(hhmmssfff(33_300_000_000_000), 91_500_000.0, "09:15:00.000");
        close(hhmmssfff(55_800_000_000_000), 153_000_000.0, "15:30:00.000");
    }

    #[test]
    fn window_starts_at_0930_and_keeps_first_trigger() {
        // 09:29:59 在窗口外忽略；09:30:00 触发；后续更晚事件不再改写。
        let out = run_day(&[
            (34_199.0, 10.95, 11.0, 0.0, 10.95),
            (34_200.0, 10.95, 11.0, 0.0, 10.95),
            (34_224.0, 11.0, 11.0, 0.0, 11.0),
        ]);
        assert_eq!(out.len(), 1, "每个交易日最多输出一次");

        let data = &out[0];
        assert_eq!(data.name, "limit_up_time");
        assert_eq!(data.symbol, "SZ000586");
        assert_eq!(
            data.ts_event,
            34_200 * 1_000_000_000 - BEIJING_OFFSET_NS
        );
        close(data.get("limit_up_time").unwrap(), 93_000_000.0, "HHMMSSFFF");
        close(data.get("seconds_from_open").unwrap(), 0.0, "seconds_from_open");
        close(data.get("value").unwrap(), 0.0, "value");
    }

    #[test]
    fn emits_immediately_on_first_trigger() {
        let mut sig = LimitUpTimeSignal::new();
        let mut pending = Vec::new();

        {
            let mut ctx = SignalContext::new("SZ000586", 0, &mut pending);
            sig.on_start(&mut ctx);
            sig.on_tick(&make_tick(34_224.0, 11.0, 11.0, 0.0, 11.0), &mut ctx);
        }
        assert_eq!(pending.len(), 1, "首次触发应立即输出");

        {
            let mut ctx = SignalContext::new("SZ000586", 0, &mut pending);
            sig.on_tick(&make_tick(34_225.0, 11.5, 11.5, 0.0, 11.5), &mut ctx);
            sig.on_stop(&mut ctx);
        }
        assert_eq!(pending.len(), 1, "后续快照与 on_stop 不应重复输出");
    }

    #[test]
    fn trading_seconds_exclude_lunch_and_skip_pre_open() {
        // 09:25 的集合竞价快照已在窗口外：不输出，也不补发。
        let auction = run_day(&[(33_900.0, 10.95, 11.0, 0.0, 10.95)]);
        assert!(auction.is_empty(), "集合竞价触发应忽略");

        let open = run_day(&[(34_224.0, 7.67, 7.70, 0.0, 7.67)]);
        assert_eq!(open.len(), 1, "09:30:24 应输出");
        close(open[0].get("limit_up_time").unwrap(), 93_024_000.0, "open time");
        close(open[0].get("seconds_from_open").unwrap(), 24.0, "early seconds");
        close(open[0].get("value").unwrap(), 24.0_f64.ln_1p(), "early value");

        let morning = run_day(&[(39_939.0, 4.00, 4.02, 4.00, 3.99)]);
        assert_eq!(morning.len(), 1, "11:05:39 应输出");
        close(morning[0].get("limit_up_time").unwrap(), 110_539_000.0, "morning time");
        close(morning[0].get("seconds_from_open").unwrap(), 5_739.0, "morning seconds");

        let afternoon = run_day(&[(46_810.0, 12.70, 12.76, 12.70, 12.69)]);
        assert_eq!(afternoon.len(), 1, "13:00:10 应输出");
        close(afternoon[0].get("limit_up_time").unwrap(), 130_010_000.0, "afternoon time");
        close(
            afternoon[0].get("seconds_from_open").unwrap(),
            7_210.0,
            "afternoon seconds",
        );

        let tail = run_day(&[(53_744.0, 13.48, 13.54, 0.0, 13.48)]);
        assert_eq!(tail.len(), 1, "14:55:44 应输出");
        close(tail[0].get("limit_up_time").unwrap(), 145_544_000.0, "tail time");
        close(tail[0].get("seconds_from_open").unwrap(), 14_144.0, "tail seconds");
    }

    #[test]
    fn window_ends_at_1500() {
        // 15:00:00 恰在窗口内，仍可触发。
        let at_end = run_day(&[(54_000.0, 11.0, 11.0, 0.0, 11.0)]);
        assert_eq!(at_end.len(), 1, "15:00:00 应输出");
        close(at_end[0].get("limit_up_time").unwrap(), 150_000_000.0, "window end");
        close(
            at_end[0].get("seconds_from_open").unwrap(),
            14_400.0,
            "seconds at 15:00",
        );

        // 15:00:01 已在窗口外：不触发，未触发日不输出。
        let after_end = run_day(&[
            (53_999.0, 10.50, 11.00, 10.51, 10.50),
            (54_001.0, 11.00, 11.00, 0.0, 11.00),
        ]);
        assert!(after_end.is_empty(), "窗口外触发应忽略，且未触发不补发");
    }

    #[test]
    fn invalid_book_and_untriggered_days_emit_nothing() {
        let out = run_day(&[(34_224.0, 11.0, 11.0, 0.0, 0.0)]);
        assert!(out.is_empty(), "买卖一同时为 0 的行情应过滤");

        let out = run_day(&[(34_224.0, 0.0, 11.00, 10.51, 10.50)]);
        assert!(out.is_empty(), "最新价非正应过滤");

        let out = run_day(&[(34_224.0, 11.0, 0.0, 10.51, 10.50)]);
        assert!(out.is_empty(), "涨停价非正应过滤");

        let out = run_day(&[]);
        assert!(out.is_empty(), "当日无任何快照（停牌）不输出");

        let out = run_day(&[(34_224.0, 10.50, 11.00, 10.51, 10.50)]);
        assert!(out.is_empty(), "未涨停日不输出，不在 on_stop 补 0");
    }

    #[test]
    fn limit_tolerance_boundary_is_inclusive() {
        // 涨停价 10.00、最新价 9.95：差距恰为 0.5%，浮点误差内应触发。
        let hit = run_day(&[(34_224.0, 9.95, 10.00, 10.00, 9.95)]);
        assert_eq!(hit.len(), 1);
        close(hit[0].get("limit_up_time").unwrap(), 93_024_000.0, "boundary time");
        close(hit[0].get("seconds_from_open").unwrap(), 24.0, "boundary seconds");

        // 最新价 9.949：差距超过 0.5%：不输出。
        let miss = run_day(&[(34_224.0, 9.949, 10.00, 10.00, 9.95)]);
        assert!(miss.is_empty(), "超出容差不应输出");
    }
}