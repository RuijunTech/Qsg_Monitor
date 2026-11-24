//! F6 竞价平稳度 —— `factors/f6_auction.py` 的原生 hlib 实现，计算口径与 Python 版一致。
//!
//! T 为当前交易日，信息截至 9:25（含）后第一笔有效快照：
//! - f6_auction_amp         = (Max(参考价, 9:20–9:25) - Min(参考价, 9:20–9:25)) / 9:20 参考价
//! - f6_auction_stable_flag = 1[f6_auction_amp < 0.01]
//! - f6_last_vs_first       = 9:25 参考价 / 9:20 参考价 - 1
//!
//! 竞价参考价 ref：快照 last_price>0 取 last_price，否则最优买价>0 取买一，再退卖一；
//! ref>0 的快照才参与统计。9:20 参考价取 9:20:00（含）后第一笔有效快照；9:25 参考价取
//! 9:25:00（含）后第一笔有效快照（开盘集中撮合结果）。9:20–9:25 区间的 max/min 不含
//! 9:25:00 本身；若 9:20–9:25 没有任何有效快照，9:20 参考价退化为 9:25 首笔。
//!
//! 输出时机（2026-11-24 修订）：三个字段在 9:25:00（含）后第一笔有效快照到达时即已确定，
//! 但按使用方要求改为**窗口内每笔 tick 都 emit**：`[09:25:00, 09:30:00]`（北京，含两端）内
//! 每一笔 tick 在 `on_tick` 内输出一行（`ts_event` = 该 tick 的 `data_time`），
//! 三字段取截至该 tick 的累计口径（p0920/p0925 与 9:20–9:25 区间最值一旦就位即不再变，
//! 故同一窗口内各行数值相同、只有时间戳递增）。`on_stop` 只清理状态、不输出。
//! 窗口内无任何 tick 时该日没有输出；9:30:00 之后的 tick 不再输出。
//!
//! 本因子只用当日盘中快照，不需要前一交易日历史。

use std::ffi::{c_char, c_void, CStr};

use market_data_types::{SignalData, Tick};
use signal::{impl_signal_factory, Signal, SignalContext, SignalFactory};

/// 09:20:00.000，毫秒（当日 0 点起算）
const AUCTION_0920_MS: i64 = 9 * 3_600_000 + 20 * 60_000;
/// 09:25:00.000
const AUCTION_0925_MS: i64 = 9 * 3_600_000 + 25 * 60_000;
/// emit 窗口：09:25:00.000（含）– 09:30:00.000（含）
const EMIT_START_MS: i64 = AUCTION_0925_MS;
const EMIT_END_MS: i64 = 9 * 3_600_000 + 30 * 60_000;
/// 竞价平稳阈值
const STABLE_THRESHOLD: f64 = 0.01;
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
pub struct F6Auction {
    name: String,
    /// 当前处理日的北京日期序号（UTC+8 的整日数）
    cur_day: Option<i64>,
    /// 9:20 参考价（9:20 后首笔有效快照；无 9:20–9:25 快照时取 9:25 首笔）
    p0920: Option<f64>,
    /// 9:20–9:25 区间参考价最大 / 最小
    max_post: Option<f64>,
    min_post: Option<f64>,
    /// 9:25 参考价（9:25 后首笔有效快照）
    p0925: Option<f64>,
}

impl F6Auction {
    pub fn from_json(params: &str) -> Self {
        let name = serde_json::from_str::<serde_json::Value>(params)
            .ok()
            .and_then(|v| v.get("name").and_then(|n| n.as_str()).map(str::to_string))
            .unwrap_or_else(|| "f6_auction".to_string());
        Self {
            name,
            cur_day: None,
            p0920: None,
            max_post: None,
            min_post: None,
            p0925: None,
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

    fn reset_today(&mut self) {
        self.p0920 = None;
        self.max_post = None;
        self.min_post = None;
        self.p0925 = None;
    }

    fn update_auction(&mut self, tick: &Tick) {
        let ms = Self::beijing_ms_of_day(tick.data_time);
        if ms < AUCTION_0920_MS {
            return;
        }
        let r = reference_price(tick);
        if !(r > 0.0) {
            return;
        }
        if ms < AUCTION_0925_MS {
            if self.p0920.is_none() {
                self.p0920 = Some(r);
            }
            self.max_post = Some(self.max_post.map_or(r, |m| m.max(r)));
            self.min_post = Some(self.min_post.map_or(r, |m| m.min(r)));
        } else if self.p0925.is_none() {
            // 9:20–9:25 无有效快照时，Python 的 9:20 首笔也会取到这条 9:25 快照。
            if self.p0920.is_none() {
                self.p0920 = Some(r);
            }
            self.p0925 = Some(r);
        }
    }

    /// 按 Python `_stats` + `_safe_ratio` 的口径汇总当日 3 个字段。
    fn daily_values(&self) -> (f64, f64, f64) {
        let p0920 = self.p0920.unwrap_or(f64::NAN);
        let max_post = self.max_post.unwrap_or(f64::NAN);
        let min_post = self.min_post.unwrap_or(f64::NAN);
        let p0925 = self.p0925.unwrap_or(f64::NAN);

        let spread = max_post - min_post;
        let amp = safe_ratio(spread, p0920);
        let stable = if amp.is_finite() {
            if amp < STABLE_THRESHOLD { 1.0 } else { 0.0 }
        } else {
            f64::NAN
        };
        let last_vs_first = safe_ratio(p0925, p0920) - 1.0;
        (amp, stable, last_vs_first)
    }

    /// emit 窗口内每笔 tick 输出一行，`ts_event` 为本笔快照的事件时间。
    fn emit_at(&self, ts: i64, ctx: &mut SignalContext) {
        let (amp, stable, last_vs_first) = self.daily_values();
        let mut signal = SignalData::scalar(self.name(), ctx.symbol, ts, amp)
            .with_value("f6_auction_stable_flag", stable)
            .with_value("f6_last_vs_first", last_vs_first);
        // 首个分量改为业务字段名，使输出列与 Python 版 output_fields 逐字一致。
        signal.values[0].0 = "f6_auction_amp".to_string();
        ctx.emit(signal);
    }
}

impl Signal for F6Auction {
    fn name(&self) -> &str {
        &self.name
    }

    fn on_start(&mut self, _ctx: &mut SignalContext) {
        self.reset_today();
        self.cur_day = None;
    }

    fn on_tick(&mut self, tick: &Tick, ctx: &mut SignalContext) {
        let day = Self::beijing_day(tick.data_time);
        match self.cur_day {
            Some(cur) if cur != day => {
                self.reset_today();
                self.cur_day = Some(day);
            }
            None => {
                self.reset_today();
                self.cur_day = Some(day);
            }
            _ => {}
        }
        self.update_auction(tick);

        // 窗口 [09:25:00, 09:30:00] 内每笔 tick 都输出一行。
        let ms = Self::beijing_ms_of_day(tick.data_time);
        if ms >= EMIT_START_MS && ms <= EMIT_END_MS {
            self.emit_at(tick.data_time, ctx);
        }
    }

    fn on_stop(&mut self, _ctx: &mut SignalContext) {
        // 事件已在行情回调内输出；这里只清理当日状态。
        self.reset_today();
        self.cur_day = None;
    }
}

impl_signal_factory!(F6Auction);

#[unsafe(no_mangle)]
pub extern "C" fn create_signal_factory(p: *const c_char) -> *mut c_void {
    let json = if p.is_null() {
        "{}"
    } else {
        unsafe { CStr::from_ptr(p) }.to_str().unwrap_or("{}")
    };
    Box::into_raw(Box::new(F6Auction::from_json(json))) as *mut c_void
}

#[unsafe(no_mangle)]
pub extern "C" fn factory_create_signal(f: *mut c_void) -> *mut c_void {
    Box::into_raw(Box::new(unsafe { &*(f as *const F6Auction) }.create())) as *mut c_void
}

#[unsafe(no_mangle)]
pub extern "C" fn destroy_signal_factory(f: *mut c_void) {
    if !f.is_null() {
        unsafe { drop(Box::from_raw(f as *mut F6Auction)); }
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
        acc_volume: i64,
    ) -> Tick {
        Tick {
            symbol: "SH600261".to_string(),
            data_time,
            last_price,
            pre_close: 0.0,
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
            total_bid_vol: 0,
            total_ask_vol: 0,
        }
    }

    /// 逐条喂行情，返回回调内 emit 的全部信号。
    fn feed(sig: &mut F6Auction, ticks: &[Tick]) -> Vec<SignalData> {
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

    fn start_day(sig: &mut F6Auction) {
        let mut buf = Vec::new();
        let mut ctx = SignalContext::new("SH600261", 0, &mut buf);
        sig.on_start(&mut ctx);
    }

    /// on_stop 只清理状态，不应再产生信号。
    fn stop_day(sig: &mut F6Auction) -> Vec<SignalData> {
        let mut buf = Vec::new();
        {
            let mut ctx = SignalContext::new("SH600261", 0, &mut buf);
            sig.on_stop(&mut ctx);
        }
        buf
    }

    fn run_day(sig: &mut F6Auction, ticks: &[Tick]) -> Vec<SignalData> {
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

    /// 与 Python 版同一口径：9:20–9:25 区间最值、9:20/9:25 首笔、参考价三级回退。
    #[test]
    fn matches_python_formula() {
        let day = 20_100;
        let mut sig = F6Auction::from_json("{}");
        let t = vec![
            // 9:19:59 不参与
            mk_tick(ts(day, AUCTION_0920_MS - 1), 99.0, 99.0, 99.0, 10),
            // 9:20:00 Price 有效 → 9:20 参考价
            mk_tick(ts(day, AUCTION_0920_MS), 10.2, 10.1, 10.3, 100),
            // Price 无效，退买一 → 区间最大 10.5
            mk_tick(ts(day, AUCTION_0920_MS + 60_000), 0.0, 10.5, 10.6, 200),
            // Price、买一无效，退卖一 → 区间最小 10.1
            mk_tick(ts(day, AUCTION_0920_MS + 120_000), 0.0, 0.0, 10.1, 300),
            // 9:24:59.999
            mk_tick(ts(day, AUCTION_0925_MS - 1), 10.3, 10.2, 10.4, 400),
            // 9:25:00 首笔有效 → 9:25 参考价，同时输出
            mk_tick(ts(day, AUCTION_0925_MS), 10.4, 10.3, 10.5, 500),
            // 9:25 之后不参与
            mk_tick(ts(day, AUCTION_0925_MS + 100), 12.0, 12.0, 12.0, 600),
        ];
        let out = run_day(&mut sig, &t);
        // emit 窗口 [09:25:00, 09:30:00]：9:25:00 与 9:25:00.100 两笔 → 2 行
        assert_eq!(out.len(), 2);
        assert_eq!(out[0].ts_event, ts(day, AUCTION_0925_MS));
        for row in &out {
            assert_close(val(row, "f6_auction_amp"), (10.5 - 10.1) / 10.2);
            assert_close(val(row, "f6_auction_stable_flag"), 0.0);
            assert_close(val(row, "f6_last_vs_first"), 10.4 / 10.2 - 1.0);
        }
    }

    /// 振幅低于 1% 时稳定标记为 1。
    #[test]
    fn stable_flag_is_one_below_threshold() {
        let day = 20_110;
        let mut sig = F6Auction::from_json("{}");
        let out = one(run_day(&mut sig, &[
            mk_tick(ts(day, AUCTION_0920_MS), 10.0, 9.9, 10.1, 10),
            mk_tick(ts(day, AUCTION_0920_MS + 60_000), 10.01, 10.0, 10.02, 20),
            mk_tick(ts(day, AUCTION_0925_MS), 10.02, 10.01, 10.03, 30),
        ]));
        assert_close(val(&out, "f6_auction_amp"), 0.01 / 10.0);
        assert_close(val(&out, "f6_auction_stable_flag"), 1.0);
        assert_close(val(&out, "f6_last_vs_first"), 10.02 / 10.0 - 1.0);
    }

    /// emit 窗口 [09:25:00, 09:30:00]（含两端）内每笔 tick 输出一行；窗口外不输出。
    #[test]
    fn emits_every_tick_in_emit_window() {
        let day = 20_120;
        let mut sig = F6Auction::from_json("{}");
        let before = feed(&mut sig, &[
            mk_tick(ts(day, AUCTION_0920_MS), 10.0, 9.9, 10.1, 10),
            mk_tick(ts(day, AUCTION_0925_MS - 1), 10.3, 10.2, 10.4, 20),
        ]);
        assert!(before.is_empty(), "9:25 前不应输出");

        // 09:25:00 / 09:25:03 / 09:29:57 / 09:30:00 → 4 行
        let out = feed(&mut sig, &[
            mk_tick(ts(day, AUCTION_0925_MS), 10.2, 10.1, 10.3, 30),
            mk_tick(ts(day, AUCTION_0925_MS + 3_000), 10.3, 10.2, 10.4, 40),
            mk_tick(ts(day, AUCTION_0925_MS + 297_000), 10.4, 10.3, 10.5, 50),
            mk_tick(ts(day, AUCTION_0925_MS + 300_000), 10.5, 10.4, 10.6, 60),
        ]);
        assert_eq!(out.len(), 4, "窗口内每笔 tick 一行，含 09:30:00 端点");
        assert_eq!(out[0].ts_event, ts(day, AUCTION_0925_MS));
        assert_eq!(out[3].ts_event, ts(day, AUCTION_0925_MS + 300_000));
        // p0920 / p0925 与 [9:20,9:25) 最值一旦就位即不再变，故各行数值相同
        for row in &out {
            // [9:20,9:25) 内 ref 为 10.0 → 10.3，振幅 0.3/10.0（> 1%，标记为 0）
            assert_close(val(row, "f6_auction_amp"), 0.3 / 10.0);
            assert_close(val(row, "f6_auction_stable_flag"), 0.0);
            assert_close(val(row, "f6_last_vs_first"), 10.2 / 10.0 - 1.0);
        }

        // 09:30:00.001 之后不再输出
        let after = feed(&mut sig, &[mk_tick(
            ts(day, AUCTION_0925_MS + 300_001),
            10.5,
            10.4,
            10.6,
            70,
        )]);
        assert!(after.is_empty(), "09:30:00 之后不应输出");
        assert!(stop_day(&mut sig).is_empty(), "on_stop 不应输出");
    }

    /// 只有 9:25 后快照时：9:20 参考价取同一笔，振幅与标记按缺失处理。
    #[test]
    fn missing_post_window_is_nan() {
        let day = 20_130;
        let mut sig = F6Auction::from_json("{}");
        let out = one(run_day(&mut sig, &[
            mk_tick(ts(day, AUCTION_0925_MS), 10.0, 9.9, 10.1, 10),
        ]));
        assert!(val(&out, "f6_auction_amp").is_nan());
        assert!(val(&out, "f6_auction_stable_flag").is_nan());
        assert_close(val(&out, "f6_last_vs_first"), 0.0);
    }

    /// 当日无任何快照时不输出。
    #[test]
    fn no_tick_no_output() {
        let mut sig = F6Auction::from_json("{}");
        assert!(stop_day(&mut sig).is_empty());
    }

    /// 连续两个交易日互不串状态，各自在 9:25 输出一次。
    #[test]
    fn resets_between_days() {
        let d1 = 20_140;
        let d2 = 20_141;
        let mut sig = F6Auction::from_json("{}");
        start_day(&mut sig);
        let out1 = one(run_day(&mut sig, &[
            mk_tick(ts(d1, AUCTION_0920_MS), 10.0, 9.9, 10.1, 10),
            mk_tick(ts(d1, AUCTION_0920_MS + 60_000), 10.5, 10.4, 10.6, 20),
            mk_tick(ts(d1, AUCTION_0925_MS), 10.6, 10.5, 10.7, 30),
        ]));
        assert_close(val(&out1, "f6_auction_amp"), 0.5 / 10.0);

        start_day(&mut sig);
        let out2 = one(run_day(&mut sig, &[
            mk_tick(ts(d2, AUCTION_0920_MS), 20.0, 19.9, 20.1, 10),
            mk_tick(ts(d2, AUCTION_0920_MS + 60_000), 20.1, 20.0, 20.2, 20),
            mk_tick(ts(d2, AUCTION_0925_MS), 20.2, 20.1, 20.3, 30),
        ]));
        assert_close(val(&out2, "f6_auction_amp"), 0.1 / 20.0);
        assert_close(val(&out2, "f6_auction_stable_flag"), 1.0);
        assert_close(val(&out2, "f6_last_vs_first"), 20.2 / 20.0 - 1.0);
    }
}