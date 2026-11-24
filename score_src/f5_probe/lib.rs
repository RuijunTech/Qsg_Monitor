//! F5 竞价试盘 —— `factors/f5_probe.py` 的原生 hlib 实现，计算口径与 Python 版一致。
//!
//! T 为当前交易日，信息截至 9:20（含）后第一笔有效快照：
//! - f5_min_price_ratio      = Min(参考价, 9:15–9:20) / Close_{T-1}
//! - f5_max_price_ratio      = Max(参考价, 9:15–9:20) / Close_{T-1}
//! - f5_recovery             = 参考价(9:20 后首笔) / Min(参考价, 9:15–9:20) - 1
//! - f5_unmatched_sell_ratio = max(TotalAskVolume(9:20) - TotalBidVolume(9:20), 0) / Volume_{T-1}
//!
//! 竞价参考价 ref：快照 last_price>0 取 last_price，否则最优买价>0 取买一，再退卖一；
//! 9:15:00（含）至 9:25:00（含）内 ref>0 的快照才参与统计；9:20 前取区间最值，
//! 9:20:00（含）后第一笔有效快照取 p0920、TotalAskVolume、TotalBidVolume。
//!
//! 输出时机（2026-11-24 修订）：四个字段在 9:20:00（含）后第一笔有效快照到达时即已确定，
//! 但按使用方要求改为**窗口内每笔 tick 都 emit**：`[09:20:00, 09:30:00]`（北京，含两端）内
//! 每一笔 tick 在 `on_tick` 内输出一行（`ts_event` = 该 tick 的 `data_time`），
//! 四字段取截至该 tick 的累计口径（p0920 仍为 9:20 后第一笔有效快照，故同一窗口内
//! 各行数值相同、只有时间戳递增）。`on_stop` 只做跨日结转、不输出。
//! 窗口内无任何 tick 时该日没有输出；9:30:00 之后的 tick 不再输出。
//!
//! 跨日输入：本实现只订阅 tick。`lookback_days = 1` 声明需要前一交易日的事件历史；
//! Close_{T-1} 取当日快照的昨收价 `Tick.pre_close`，Volume_{T-1} 取前一交易日最后一条
//! 快照的累计成交量 `Tick.acc_volume`（日终累计量）。前一交易日无任何快照时两者按缺失处理。

use std::ffi::{c_char, c_void, CStr};

use market_data_types::{SignalData, Tick};
use signal::{impl_signal_factory, Signal, SignalContext, SignalFactory};

/// 09:15:00.000，毫秒（当日 0 点起算）
const AUCTION_START_MS: i64 = 9 * 3_600_000 + 15 * 60_000;
/// 09:20:00.000
const AUCTION_0920_MS: i64 = 9 * 3_600_000 + 20 * 60_000;
/// 09:25:00.000
const AUCTION_END_MS: i64 = 9 * 3_600_000 + 25 * 60_000;
/// emit 窗口：09:20:00.000（含）– 09:30:00.000（含）
const EMIT_START_MS: i64 = AUCTION_0920_MS;
const EMIT_END_MS: i64 = 9 * 3_600_000 + 30 * 60_000;
/// 北京时间相对 UTC 的偏移
const BEIJING_OFFSET_NS: i64 = 8 * 3_600 * 1_000_000_000;
const DAY_NS: i64 = 86_400 * 1_000_000_000;
const NS_PER_MS: i64 = 1_000_000;

/// 与 Python `_safe_ratio` 一致：任一输入非有限或分母为 0 时返回 NaN。
#[inline]
fn safe_ratio(numerator: f64, denominator: f64) -> f64 {
    if !numerator.is_finite() || !denominator.is_finite() || denominator == 0.0 {
        f64::NAN
    } else {
        numerator / denominator
    }
}

/// 竞价参考价；与 Python `price.where(price>0, bid1.where(bid1>0, ask1))` 一致。
#[inline]
fn reference_price(tick: &Tick) -> f64 {
    if tick.last_price > 0.0 {
        tick.last_price
    } else if tick.bid1() > 0.0 {
        tick.bid1()
    } else {
        tick.ask1()
    }
}

#[derive(Clone)]
pub struct F5Probe {
    name: String,
    /// 当前处理日的北京日期序号（UTC+8 的整日数）
    cur_day: Option<i64>,
    /// 前一交易日累计成交量（最后一条快照的 acc_volume），缺失为 NaN
    prev_day_volume: f64,
    /// 当前日最后一条快照的累计成交量
    today_last_acc_volume: Option<f64>,
    /// 当前日昨收价（快照 pre_close）
    pre_close: f64,
    /// 当前日是否收到过快照
    has_today_tick: bool,
    /// 9:15–9:20 有效参考价最小 / 最大值
    min_pre: Option<f64>,
    max_pre: Option<f64>,
    /// 9:20 后第一笔有效快照的参考价与总委卖 / 总委买量
    p0920: Option<f64>,
    ask20: Option<f64>,
    bid20: Option<f64>,
}

impl F5Probe {
    pub fn from_json(params: &str) -> Self {
        let name = serde_json::from_str::<serde_json::Value>(params)
            .ok()
            .and_then(|v| v.get("name").and_then(|n| n.as_str()).map(str::to_string))
            .unwrap_or_else(|| "f5_probe".to_string());
        Self {
            name,
            cur_day: None,
            prev_day_volume: f64::NAN,
            today_last_acc_volume: None,
            pre_close: f64::NAN,
            has_today_tick: false,
            min_pre: None,
            max_pre: None,
            p0920: None,
            ask20: None,
            bid20: None,
        }
    }

    /// 北京日期序号（UTC+8 的整日数）
    #[inline]
    fn beijing_day(ts_ns: i64) -> i64 {
        (ts_ns + BEIJING_OFFSET_NS).div_euclid(DAY_NS)
    }

    /// 北京当日毫秒（0 点起算）
    #[inline]
    fn beijing_ms_of_day(ts_ns: i64) -> i64 {
        let ns = (ts_ns + BEIJING_OFFSET_NS).rem_euclid(DAY_NS);
        ns / NS_PER_MS
    }

    /// 清空当日竞价状态；不动 `prev_day_volume`。
    fn reset_today(&mut self) {
        self.has_today_tick = false;
        self.today_last_acc_volume = None;
        self.pre_close = f64::NAN;
        self.min_pre = None;
        self.max_pre = None;
        self.p0920 = None;
        self.ask20 = None;
        self.bid20 = None;
    }

    /// 一天结束（或开始新一天）时，用该日最后一条快照的累计成交量确定 Volume_{T-1}。
    /// `cur_day` 只有收到过快照才会被设置，因此 Some 即代表该日有行情。
    fn finalize_open_day(&mut self) {
        if self.cur_day.is_some() {
            self.prev_day_volume = self.today_last_acc_volume.unwrap_or(f64::NAN);
        }
    }

    fn update_auction(&mut self, tick: &Tick) {
        let ms = Self::beijing_ms_of_day(tick.data_time);
        if ms < AUCTION_START_MS || ms > AUCTION_END_MS {
            return;
        }
        let r = reference_price(tick);
        if !(r > 0.0) {
            return;
        }
        if ms < AUCTION_0920_MS {
            self.min_pre = Some(self.min_pre.map_or(r, |m| m.min(r)));
            self.max_pre = Some(self.max_pre.map_or(r, |m| m.max(r)));
        } else if self.p0920.is_none() {
            // 9:20（含）后第一笔有效快照：参考价与总委买 / 委卖量同源同一快照
            self.p0920 = Some(r);
            self.ask20 = Some(tick.total_ask_vol as f64);
            self.bid20 = Some(tick.total_bid_vol as f64);
        }
    }

    /// 按 Python `_stats` + `_safe_ratio` 的口径汇总当日 4 个字段。
    fn daily_values(&self) -> (f64, f64, f64, f64) {
        let min_pre = self.min_pre.unwrap_or(f64::NAN);
        let max_pre = self.max_pre.unwrap_or(f64::NAN);
        let p0920 = self.p0920.unwrap_or(f64::NAN);
        let ask20 = self.ask20.unwrap_or(f64::NAN);
        let bid20 = self.bid20.unwrap_or(f64::NAN);

        let min_ratio = safe_ratio(min_pre, self.pre_close);
        let max_ratio = safe_ratio(max_pre, self.pre_close);
        let recovery = safe_ratio(p0920, min_pre) - 1.0;
        let gap = ask20 - bid20;
        let unmatched = if gap.is_finite() { gap.max(0.0) } else { f64::NAN };
        let sell_ratio = safe_ratio(unmatched, self.prev_day_volume);
        (min_ratio, max_ratio, recovery, sell_ratio)
    }

    /// emit 窗口内每笔 tick 输出一行，`ts_event` 为本笔快照的事件时间。
    fn emit_at(&self, ts: i64, ctx: &mut SignalContext) {
        let (min_ratio, max_ratio, recovery, sell_ratio) = self.daily_values();
        let mut signal = SignalData::scalar(self.name(), ctx.symbol, ts, min_ratio)
            .with_value("f5_max_price_ratio", max_ratio)
            .with_value("f5_recovery", recovery)
            .with_value("f5_unmatched_sell_ratio", sell_ratio);
        // 首个分量改为业务字段名，使输出列与 Python 版 output_fields 逐字一致。
        signal.values[0].0 = "f5_min_price_ratio".to_string();
        ctx.emit(signal);
    }
}

impl Signal for F5Probe {
    fn name(&self) -> &str {
        &self.name
    }

    fn on_start(&mut self, _ctx: &mut SignalContext) {
        // 兼容两种调度：按日回调时在这里收尾上一天；若上一交易日的行情已回放，
        // 也在此确定 Volume_{T-1}。随后清空当日状态，等待首条快照确定日期。
        self.finalize_open_day();
        self.reset_today();
        self.cur_day = None;
    }

    fn on_tick(&mut self, tick: &Tick, ctx: &mut SignalContext) {
        let day = Self::beijing_day(tick.data_time);
        match self.cur_day {
            Some(cur) if cur != day => {
                // 未按日触发 on_start/on_stop 时，在这里完成日切与跨日成交量结转。
                self.finalize_open_day();
                self.reset_today();
                self.cur_day = Some(day);
            }
            None => {
                self.reset_today();
                self.cur_day = Some(day);
            }
            _ => {}
        }
        self.has_today_tick = true;
        if tick.pre_close > 0.0 {
            // 只接受有效昨收，避免异常快照把 pre_close 覆盖成 0。
            self.pre_close = tick.pre_close;
        }
        self.today_last_acc_volume = Some(tick.acc_volume as f64);
        self.update_auction(tick);

        // 窗口 [09:20:00, 09:30:00] 内每笔 tick 都输出一行。
        let ms = Self::beijing_ms_of_day(tick.data_time);
        if ms >= EMIT_START_MS && ms <= EMIT_END_MS {
            self.emit_at(tick.data_time, ctx);
        }
    }

    fn on_stop(&mut self, _ctx: &mut SignalContext) {
        // 事件已在行情回调内输出；这里只做跨日结转，不产生信号。
        if self.has_today_tick {
            // 下一交易日的 Volume_{T-1}
            self.prev_day_volume = self.today_last_acc_volume.unwrap_or(f64::NAN);
        } else {
            // 当日没有快照：不把更早的累计量当作 T-1 成交量。
            self.prev_day_volume = f64::NAN;
        }
        self.reset_today();
        self.cur_day = None;
    }
}

impl_signal_factory!(F5Probe);

#[unsafe(no_mangle)]
pub extern "C" fn create_signal_factory(p: *const c_char) -> *mut c_void {
    let json = if p.is_null() {
        "{}"
    } else {
        unsafe { CStr::from_ptr(p) }.to_str().unwrap_or("{}")
    };
    Box::into_raw(Box::new(F5Probe::from_json(json))) as *mut c_void
}

#[unsafe(no_mangle)]
pub extern "C" fn factory_create_signal(f: *mut c_void) -> *mut c_void {
    Box::into_raw(Box::new(unsafe { &*(f as *const F5Probe) }.create())) as *mut c_void
}

#[unsafe(no_mangle)]
pub extern "C" fn destroy_signal_factory(f: *mut c_void) {
    if !f.is_null() {
        unsafe { drop(Box::from_raw(f as *mut F5Probe)); }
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

    /// 北京某日某时刻的事件纳秒；day 为 UTC+8 的整日序号。
    fn ts(day: i64, ms_of_day: i64) -> i64 {
        day * DAY_NS - BEIJING_OFFSET_NS + ms_of_day * NS_PER_MS
    }

    #[allow(clippy::too_many_arguments)]
    fn mk_tick(
        data_time: i64,
        last_price: f64,
        bid1: f64,
        ask1: f64,
        total_ask_vol: i64,
        total_bid_vol: i64,
        acc_volume: i64,
        pre_close: f64,
    ) -> Tick {
        Tick {
            symbol: "SH600261".to_string(),
            data_time,
            last_price,
            pre_close,
            open: 0.0,
            high: 0.0,
            low: 0.0,
            high_limit: 0.0,
            low_limit: 0.0,
            bid_price: [bid1, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            ask_price: [ask1, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            bid_volume: [0; 10],
            ask_volume: [0; 10],
            volume: 0,
            acc_volume,
            turnover: 0.0,
            acc_turnover: 0.0,
            match_items: 0,
            total_bid_vol,
            total_ask_vol,
        }
    }

    /// 逐条喂行情，返回回调内 emit 的全部信号。
    fn feed(sig: &mut F5Probe, ticks: &[Tick]) -> Vec<SignalData> {
        let mut out = Vec::new();
        for t in ticks {
            let mut buf = Vec::new();
            {
                let mut ctx = SignalContext::new("SH600261", t.data_time, &mut buf);
                sig.on_tick(t, &mut ctx);
            }
            out.extend(buf);
        }
        out
    }

    fn start_day(sig: &mut F5Probe) {
        let mut buf = Vec::new();
        let mut ctx = SignalContext::new("SH600261", 0, &mut buf);
        sig.on_start(&mut ctx);
    }

    /// on_stop 只做跨日结转，不应再产生信号。
    fn stop_day(sig: &mut F5Probe) -> Vec<SignalData> {
        let mut buf = Vec::new();
        {
            let mut ctx = SignalContext::new("SH600261", 0, &mut buf);
            sig.on_stop(&mut ctx);
        }
        buf
    }

    fn run_day(sig: &mut F5Probe, ticks: &[Tick]) -> Vec<SignalData> {
        let mut out = feed(sig, ticks);
        out.extend(stop_day(sig));
        out
    }

    fn one(mut events: Vec<SignalData>) -> SignalData {
        assert_eq!(events.len(), 1, "expect exactly one emission, got {}", events.len());
        events.remove(0)
    }

    fn val(sig: &SignalData, name: &str) -> f64 {
        sig.get(name).unwrap_or_else(|| panic!("missing {name}"))
    }

    fn assert_close(a: f64, b: f64) {
        assert!((a - b).abs() < 1e-12, "{a} != {b}");
    }

    /// 与 Python 版同一口径：9:15–9:20 最值、9:20 后首笔快照、昨收与昨日累计量分母。
    #[test]
    fn matches_python_formula() {
        let prev_day = 20_000;
        let day = 20_001;

        let mut sig = F5Probe::from_json("{}");
        // 前一交易日：最后一条快照累计量 1,000,000 股 → Volume_{T-1}
        let prev = vec![
            mk_tick(ts(prev_day, AUCTION_END_MS), 9.7, 9.7, 9.7, 0, 0, 900_000, 9.6),
            mk_tick(ts(prev_day, 54_000_000), 9.9, 9.9, 9.9, 0, 0, 1_000_000, 9.6),
        ];
        assert_eq!(run_day(&mut sig, &prev).len(), 1);

        let t = vec![
            // 9:14 不在窗口
            mk_tick(ts(day, AUCTION_START_MS - 1), 99.0, 99.0, 99.0, 0, 0, 10, 10.0),
            // 9:15:00.000 Price 有效
            mk_tick(ts(day, AUCTION_START_MS), 10.0, 9.9, 10.1, 0, 0, 100, 10.0),
            // Price 无效，退买一
            mk_tick(ts(day, AUCTION_START_MS + 60_000), 0.0, 9.8, 10.2, 0, 0, 200, 10.0),
            // Price、买一都无效，退卖一
            mk_tick(ts(day, AUCTION_START_MS + 120_000), 0.0, 0.0, 10.4, 0, 0, 300, 10.0),
            // 9:19:59.999
            mk_tick(ts(day, AUCTION_0920_MS - 1), 10.1, 10.0, 10.2, 0, 0, 400, 10.0),
            // 9:20:00.000 首笔有效：p0920 / TotalAskVolume / TotalBidVolume，同时输出信号
            mk_tick(ts(day, AUCTION_0920_MS), 10.2, 10.1, 10.3, 5_000, 2_000, 500, 10.0),
            // 之后快照不改变 9:20 首笔，也不再重复输出
            mk_tick(ts(day, AUCTION_0920_MS + 100), 10.5, 10.4, 10.6, 9_000, 1_000, 600, 10.0),
            // 9:25:00.000 仍在窗口内
            mk_tick(ts(day, AUCTION_END_MS), 10.3, 10.3, 10.3, 9_000, 3_000, 700, 10.0),
            // 9:25 之后不参与统计
            mk_tick(ts(day, AUCTION_END_MS + 1), 88.0, 88.0, 88.0, 0, 0, 800, 10.0),
        ];
        let out = run_day(&mut sig, &t);
        // emit 窗口 [09:20:00, 09:30:00]：9:20:00 / 9:20:00.100 / 9:25:00 / 9:25:00.001 共 4 行
        assert_eq!(out.len(), 4);
        assert_eq!(out[0].ts_event, ts(day, AUCTION_0920_MS));
        for row in &out {
            assert_close(val(row, "f5_min_price_ratio"), 9.8 / 10.0);
            assert_close(val(row, "f5_max_price_ratio"), 10.4 / 10.0);
            assert_close(val(row, "f5_recovery"), 10.2 / 9.8 - 1.0);
            assert_close(val(row, "f5_unmatched_sell_ratio"), 3_000.0 / 1_000_000.0);
        }
    }

    /// emit 窗口 [09:20:00, 09:30:00]（含两端）内每笔 tick 输出一行；窗口外不输出。
    #[test]
    fn emits_every_tick_in_emit_window() {
        let prev_day = 20_004;
        let day = 20_005;
        let mut sig = F5Probe::from_json("{}");
        // 前一交易日：给出 Volume_{T-1} = 1,000,000（其 9:20 那笔也会输出一行）
        assert_eq!(
            run_day(&mut sig, &[
                mk_tick(ts(prev_day, AUCTION_0920_MS), 9.9, 9.9, 9.9, 0, 0, 900_000, 9.8),
                mk_tick(ts(prev_day, 54_000_000), 9.9, 9.9, 9.9, 0, 0, 1_000_000, 9.8),
            ])
            .len(),
            1
        );

        let before = feed(&mut sig, &[
            mk_tick(ts(day, AUCTION_START_MS), 10.0, 9.9, 10.1, 0, 0, 100, 10.0),
            mk_tick(ts(day, AUCTION_0920_MS - 1), 10.1, 10.0, 10.2, 0, 0, 200, 10.0),
        ]);
        assert!(before.is_empty(), "9:20 前不应输出");

        // 09:20:00 / 09:20:03 / 09:20:06 / 09:25:00 / 09:30:00 → 5 行
        let out = feed(&mut sig, &[
            mk_tick(ts(day, AUCTION_0920_MS), 10.2, 10.1, 10.3, 5_000, 2_000, 300, 10.0),
            mk_tick(ts(day, AUCTION_0920_MS + 3_000), 10.3, 10.2, 10.4, 6_000, 2_000, 350, 10.0),
            mk_tick(ts(day, AUCTION_0920_MS + 6_000), 10.3, 10.2, 10.4, 6_000, 2_000, 400, 10.0),
            mk_tick(ts(day, AUCTION_END_MS), 10.3, 10.2, 10.4, 6_000, 2_000, 500, 10.0),
            mk_tick(ts(day, AUCTION_END_MS + 300_000), 10.4, 10.3, 10.5, 7_000, 3_000, 600, 10.0),
        ]);
        assert_eq!(out.len(), 5, "窗口内每笔 tick 一行，含 09:30:00 端点");
        assert_eq!(out[0].ts_event, ts(day, AUCTION_0920_MS));
        assert_eq!(out[4].ts_event, ts(day, AUCTION_END_MS + 300_000));
        // 9:20 后首笔有效快照保留：后续快照不改变 p0920 / ask20 / bid20
        // 9:15–9:20 的 min=10.0；9:20 后首笔 p0920=10.2、ask20=5,000、bid20=2,000
        for row in &out {
            assert_close(val(row, "f5_min_price_ratio"), 10.0 / 10.0);
            assert_close(val(row, "f5_max_price_ratio"), 10.1 / 10.0);
            assert_close(val(row, "f5_recovery"), 10.2 / 10.0 - 1.0);
            assert_close(val(row, "f5_unmatched_sell_ratio"), 3_000.0 / 1_000_000.0);
        }

        // 09:30:00.001 之后不再输出
        let after = feed(&mut sig, &[mk_tick(
            ts(day, AUCTION_END_MS + 300_001),
            10.4,
            10.3,
            10.5,
            0,
            0,
            700,
            10.0,
        )]);
        assert!(after.is_empty(), "09:30:00 之后不应输出");
        assert!(stop_day(&mut sig).is_empty(), "on_stop 不应输出");
    }

    /// 只有 9:20 后快照、没有 9:15–9:20 区间时，最值与修复率按缺失处理。
    #[test]
    fn missing_inputs_are_nan() {
        let day = 20_010;
        let mut sig = F5Probe::from_json("{}");
        let t = vec![mk_tick(ts(day, AUCTION_0920_MS), 10.0, 9.9, 10.1, 0, 0, 100, 10.0)];
        let out = one(run_day(&mut sig, &t));
        assert!(val(&out, "f5_min_price_ratio").is_nan());
        assert!(val(&out, "f5_max_price_ratio").is_nan());
        assert!(val(&out, "f5_recovery").is_nan());
        assert!(val(&out, "f5_unmatched_sell_ratio").is_nan());
    }

    /// 当日无任何快照时不输出。
    #[test]
    fn no_tick_no_output() {
        let mut sig = F5Probe::from_json("{}");
        assert!(stop_day(&mut sig).is_empty());
    }

    /// 连续两个交易日：第二天的 Volume_{T-1} 取第一天最后的累计量。
    #[test]
    fn carries_volume_across_days() {
        let d1 = 20_020;
        let d2 = 20_021;
        let mut sig = F5Probe::from_json("{}");
        let day1 = vec![
            mk_tick(ts(d1, AUCTION_0920_MS), 10.0, 9.9, 10.1, 4_000, 1_000, 500, 9.5),
            mk_tick(ts(d1, 54_000_000), 10.2, 10.1, 10.3, 0, 0, 2_000_000, 9.5),
        ];
        assert_eq!(run_day(&mut sig, &day1).len(), 1);

        let day2 = vec![
            mk_tick(ts(d2, AUCTION_START_MS), 10.0, 9.9, 10.1, 0, 0, 100, 10.2),
            mk_tick(ts(d2, AUCTION_0920_MS), 10.0, 9.9, 10.1, 8_000, 3_000, 300, 10.2),
        ];
        let out = one(run_day(&mut sig, &day2));
        assert_close(val(&out, "f5_min_price_ratio"), 10.0 / 10.2);
        assert_close(val(&out, "f5_unmatched_sell_ratio"), 5_000.0 / 2_000_000.0);
    }

    /// 目标日 on_start 之前已回放上一交易日：on_start 时结转 Volume_{T-1}。
    #[test]
    fn on_start_after_prior_day_replay_carries_volume() {
        let d1 = 20_030;
        let d2 = 20_031;
        let mut sig = F5Probe::from_json("{}");
        feed(&mut sig, &[
            mk_tick(ts(d1, AUCTION_0920_MS), 9.9, 9.9, 9.9, 0, 0, 100, 9.8),
            mk_tick(ts(d1, 54_000_000), 9.9, 9.9, 9.9, 0, 0, 1_234_000, 9.8),
        ]);
        start_day(&mut sig);
        let out = one(run_day(&mut sig, &[
            mk_tick(ts(d2, AUCTION_START_MS), 10.0, 9.9, 10.1, 0, 0, 10, 10.0),
            mk_tick(ts(d2, AUCTION_0920_MS), 10.0, 9.9, 10.1, 6_000, 2_000, 20, 10.0),
        ]));
        assert_close(val(&out, "f5_unmatched_sell_ratio"), 4_000.0 / 1_234_000.0);
    }

    /// 按日触发 on_start / on_stop 时也正确结转。
    #[test]
    fn per_day_callbacks_carry_volume() {
        let d1 = 20_040;
        let d2 = 20_041;
        let mut sig = F5Probe::from_json("{}");
        start_day(&mut sig);
        let day1 = vec![
            mk_tick(ts(d1, AUCTION_0920_MS), 10.0, 9.9, 10.1, 3_000, 1_000, 500, 9.9),
            mk_tick(ts(d1, 54_000_000), 10.0, 9.9, 10.1, 0, 0, 700_000, 9.9),
        ];
        assert_eq!(run_day(&mut sig, &day1).len(), 1);

        start_day(&mut sig);
        let day2 = vec![
            mk_tick(ts(d2, AUCTION_START_MS), 10.1, 10.0, 10.2, 0, 0, 10, 10.0),
            mk_tick(ts(d2, AUCTION_0920_MS), 10.1, 10.0, 10.2, 5_000, 1_000, 20, 10.0),
        ];
        let out = one(run_day(&mut sig, &day2));
        assert_close(val(&out, "f5_unmatched_sell_ratio"), 4_000.0 / 700_000.0);
    }
}