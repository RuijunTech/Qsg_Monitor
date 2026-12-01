//! limit_up_strength — 买卖强弱因子族（第三版口径，原生 hlib Signal）
//!
//! 统计窗口：`[09:20:00, 15:00:00)`（北京时间）；`tick` 用于更新微观中间价并确定发送时点，
//! 委托来自 `entrust`，成交来自 `transaction`。
//!
//! emit：2026-11-23 修订——去掉「涨停邻近」触发，自 09:20:00 起按墙钟整 10 秒网格
//! （09:20:00 / 09:20:10 / …），上跨网格边界后的第一笔 tick 在 `on_tick` 输出一次当时的累计快照；
//! 不再在 `on_stop` 输出，也不再只输出一次。
//!
//! 第二版口径要点：
//! - d1 委托强弱：剔除撤单（`is_sse_cancel()` / `price<=0` / `volume<=0`）后累计买卖金额。
//! - d2 主动成交：剔除 `price<=0` 与单边委托号为 0 的行；仅统计 `[09:20, 14:57)`。
//! - d3 成交价偏离：mid 有效时累计 `(成交价 - mid) * volume`；单边委托号为 0 的行不因 d2 规则剔除。
//! - d4/d5：买入/卖出委托按 1 秒入桶，维护 N 秒滚动窗口和 `[sec-N+1, sec]` 的全天历史最大值；
//!   市价单 `price=0` 金额为 0、笔数照计；不是“最近 N 秒内单秒最大值”。
//! - d6：N 秒历史最大买单流 / 卖单流（笔数或金额），分母为 0 → NaN。
//! - 秒桶为定长 60 槽环形缓冲，单实例常驻内存约 1.8KB，不随时间增长。
//! - 输出记录的事件时间取本次 emit 的 tick 真实时间。

use market_data_types::{Entrust, SignalData, Tick, Transaction};
use signal::{impl_signal_factory, Signal, SignalContext, SignalFactory};
use std::ffi::{c_char, c_void, CStr};

const NS_PER_SEC: i64 = 1_000_000_000;
const NS_PER_DAY: i64 = 86_400_000_000_000;
const CST_OFFSET_NS: i64 = 8 * 3600 * NS_PER_SEC;
const START_0920_SEC: i64 = 9 * 3600 + 20 * 60; // 33_600
const END_1457_SEC: i64 = 14 * 3600 + 57 * 60; // 53_820
const END_1500_SEC: i64 = 15 * 3600; // 54_000
const SLOT_COUNT: usize = 60;
const WINDOWS: [usize; 4] = [3, 10, 30, 60];
const SIGNAL_NAME: &str = "limit_up_strength";
/// emit 网格起点：09:20:00（北京日内秒）。
const EMIT_START_SEC: i64 = START_0920_SEC;
/// emit 网格周期：10 秒。
const EMIT_PERIOD_SEC: i64 = 10;

#[derive(Clone)]
struct LimitUpStrengthSignal {
    pre_close: f64,
    mid_price: f64,
    entrust_buy_amt: f64,
    entrust_sell_amt: f64,
    active_buy_amt: f64,
    active_sell_amt: f64,
    price_dev: f64,
    last_sec: i64,
    buy_num: [u32; SLOT_COUNT],
    sell_num: [u32; SLOT_COUNT],
    buy_amt: [f64; SLOT_COUNT],
    sell_amt: [f64; SLOT_COUNT],
    max_buy_num: [f64; 4],
    max_buy_amt: [f64; 4],
    max_sell_num: [f64; 4],
    max_sell_amt: [f64; 4],
    /// 上一次 emit 命中的 10 秒网格编号（自 09:20:00 起）；-1 表示尚未 emit。
    last_grid: i64,
}

impl LimitUpStrengthSignal {
    fn new() -> Self {
        Self {
            pre_close: 0.0,
            mid_price: f64::NAN,
            entrust_buy_amt: 0.0,
            entrust_sell_amt: 0.0,
            active_buy_amt: 0.0,
            active_sell_amt: 0.0,
            price_dev: 0.0,
            last_sec: -1,
            buy_num: [0; SLOT_COUNT],
            sell_num: [0; SLOT_COUNT],
            buy_amt: [0.0; SLOT_COUNT],
            sell_amt: [0.0; SLOT_COUNT],
            max_buy_num: [0.0; 4],
            max_buy_amt: [0.0; 4],
            max_sell_num: [0.0; 4],
            max_sell_amt: [0.0; 4],
            last_grid: -1,
        }
    }

    fn from_json(_json: &str) -> Self {
        Self::new()
    }

    #[inline]
    fn cst_sec_of_day(t: i64) -> i64 {
        ((t + CST_OFFSET_NS).rem_euclid(NS_PER_DAY)) / NS_PER_SEC
    }

    #[inline]
    fn in_day_window(sec: i64) -> bool {
        sec >= START_0920_SEC && sec < END_1500_SEC
    }

    /// 事件时间是否跨越了新的 10 秒网格点；跨越则记录并返回 true。
    fn grid_due(&mut self, sec: i64) -> bool {
        if sec < EMIT_START_SEC {
            return false;
        }
        let grid = (sec - EMIT_START_SEC) / EMIT_PERIOD_SEC;
        if grid > self.last_grid {
            self.last_grid = grid;
            true
        } else {
            false
        }
    }

    #[inline]
    fn clear_slot(&mut self, idx: usize) {
        self.buy_num[idx] = 0;
        self.sell_num[idx] = 0;
        self.buy_amt[idx] = 0.0;
        self.sell_amt[idx] = 0.0;
    }

    fn clear_all_slots(&mut self) {
        for idx in 0..SLOT_COUNT {
            self.clear_slot(idx);
        }
    }

    /// 将环形缓冲推进到 `sec` 秒；被跨过的秒槽清零，保证缓冲只保留最近 60 秒。
    fn advance_to(&mut self, sec: i64) {
        if self.last_sec < 0 {
            self.clear_all_slots();
            self.last_sec = sec;
            return;
        }
        if sec > self.last_sec {
            let gap = (sec - self.last_sec).min(SLOT_COUNT as i64);
            for k in 1..=gap {
                let s = self.last_sec + k;
                let idx = (s as usize) % SLOT_COUNT;
                self.clear_slot(idx);
            }
            self.last_sec = sec;
        }
    }

    /// 每笔有效委托写入后立即结算 4 档 N 秒滚动窗口和，并更新全天历史最大值。
    fn update_max(&mut self, sec: i64) {
        let base = (sec as usize) % SLOT_COUNT;
        for (wi, &win) in WINDOWS.iter().enumerate() {
            let mut bn: u64 = 0;
            let mut sn: u64 = 0;
            let mut ba: f64 = 0.0;
            let mut sa: f64 = 0.0;
            for k in 0..win {
                let idx = (base + SLOT_COUNT - (k % SLOT_COUNT)) % SLOT_COUNT;
                bn += self.buy_num[idx] as u64;
                sn += self.sell_num[idx] as u64;
                ba += self.buy_amt[idx];
                sa += self.sell_amt[idx];
            }
            let bn = bn as f64;
            let sn = sn as f64;
            if bn > self.max_buy_num[wi] {
                self.max_buy_num[wi] = bn;
            }
            if sn > self.max_sell_num[wi] {
                self.max_sell_num[wi] = sn;
            }
            if ba > self.max_buy_amt[wi] {
                self.max_buy_amt[wi] = ba;
            }
            if sa > self.max_sell_amt[wi] {
                self.max_sell_amt[wi] = sa;
            }
        }
    }

    #[inline]
    fn imbalance(buy: f64, sell: f64) -> f64 {
        let total = buy + sell;
        if total > 0.0 {
            (buy - sell) / total
        } else {
            f64::NAN
        }
    }

    #[inline]
    fn ratio(num: f64, den: f64) -> f64 {
        if den > 0.0 {
            num / den
        } else {
            f64::NAN
        }
    }

    fn emit_result(&self, ts: i64, ctx: &mut SignalContext) {
        let mut sd = SignalData::scalar(SIGNAL_NAME, ctx.symbol, ts, 0.0);
        sd.values.clear();

        // d1 / d2 / d3
        sd.values.push((
            "order_imbalance".to_string(),
            Self::imbalance(self.entrust_buy_amt, self.entrust_sell_amt),
        ));
        sd.values.push((
            "active_imbalance".to_string(),
            Self::imbalance(self.active_buy_amt, self.active_sell_amt),
        ));
        sd.values
            .push(("price_deviation".to_string(), self.price_dev));

        // d4 买入委托历史最大（N 秒滚动窗口和）
        sd.values
            .push(("max_buy_order_num_3s".to_string(), self.max_buy_num[0]));
        sd.values
            .push(("max_buy_order_num_10s".to_string(), self.max_buy_num[1]));
        sd.values
            .push(("max_buy_order_num_30s".to_string(), self.max_buy_num[2]));
        sd.values
            .push(("max_buy_order_num_60s".to_string(), self.max_buy_num[3]));
        sd.values
            .push(("max_buy_order_amount_3s".to_string(), self.max_buy_amt[0]));
        sd.values.push((
            "max_buy_order_amount_10s".to_string(),
            self.max_buy_amt[1],
        ));
        sd.values.push((
            "max_buy_order_amount_30s".to_string(),
            self.max_buy_amt[2],
        ));
        sd.values.push((
            "max_buy_order_amount_60s".to_string(),
            self.max_buy_amt[3],
        ));

        // d5 卖出委托历史最大（N 秒滚动窗口和）
        sd.values
            .push(("max_sell_order_num_3s".to_string(), self.max_sell_num[0]));
        sd.values
            .push(("max_sell_order_num_10s".to_string(), self.max_sell_num[1]));
        sd.values
            .push(("max_sell_order_num_30s".to_string(), self.max_sell_num[2]));
        sd.values
            .push(("max_sell_order_num_60s".to_string(), self.max_sell_num[3]));
        sd.values.push((
            "max_sell_order_amount_3s".to_string(),
            self.max_sell_amt[0],
        ));
        sd.values.push((
            "max_sell_order_amount_10s".to_string(),
            self.max_sell_amt[1],
        ));
        sd.values.push((
            "max_sell_order_amount_30s".to_string(),
            self.max_sell_amt[2],
        ));
        sd.values.push((
            "max_sell_order_amount_60s".to_string(),
            self.max_sell_amt[3],
        ));

        // d6 笔数比与金额比
        sd.values.push((
            "max_order_num_ratio_3s".to_string(),
            Self::ratio(self.max_buy_num[0], self.max_sell_num[0]),
        ));
        sd.values.push((
            "max_order_num_ratio_10s".to_string(),
            Self::ratio(self.max_buy_num[1], self.max_sell_num[1]),
        ));
        sd.values.push((
            "max_order_num_ratio_30s".to_string(),
            Self::ratio(self.max_buy_num[2], self.max_sell_num[2]),
        ));
        sd.values.push((
            "max_order_num_ratio_60s".to_string(),
            Self::ratio(self.max_buy_num[3], self.max_sell_num[3]),
        ));
        sd.values.push((
            "max_order_amount_ratio_3s".to_string(),
            Self::ratio(self.max_buy_amt[0], self.max_sell_amt[0]),
        ));
        sd.values.push((
            "max_order_amount_ratio_10s".to_string(),
            Self::ratio(self.max_buy_amt[1], self.max_sell_amt[1]),
        ));
        sd.values.push((
            "max_order_amount_ratio_30s".to_string(),
            Self::ratio(self.max_buy_amt[2], self.max_sell_amt[2]),
        ));
        sd.values.push((
            "max_order_amount_ratio_60s".to_string(),
            Self::ratio(self.max_buy_amt[3], self.max_sell_amt[3]),
        ));

        ctx.emit(sd);
    }
}

impl Signal for LimitUpStrengthSignal {
    fn name(&self) -> &str {
        SIGNAL_NAME
    }

    fn on_start(&mut self, _ctx: &mut SignalContext) {
        *self = Self::new();
    }

    fn on_tick(&mut self, tick: &Tick, ctx: &mut SignalContext) {
        let sec = Self::cst_sec_of_day(tick.data_time);
        if !Self::in_day_window(sec) {
            return;
        }
        if tick.last_price <= 0.0 {
            return;
        }
        if tick.pre_close > 0.0 {
            self.pre_close = tick.pre_close;
        }

        // 先更新本笔 tick 的盘口（d3 依赖最新 mid），再判断是否到 emit 网格点。
        let bid_vol = tick.bid_volume[0].max(0) as f64;
        let ask_vol = tick.ask_volume[0].max(0) as f64;
        let denom = bid_vol + ask_vol;
        if denom > 0.0 {
            let bid_px = tick.bid_price[0];
            let ask_px = tick.ask_price[0];
            let mid = if ask_vol == 0.0 && bid_px > 0.0 {
                // 涨停卖侧空：退化为买一价。
                bid_px
            } else if bid_vol == 0.0 && ask_px > 0.0 {
                ask_px
            } else if bid_px > 0.0 && ask_px > 0.0 {
                (bid_px * bid_vol + ask_px * ask_vol) / denom
            } else if bid_px > 0.0 {
                bid_px
            } else if ask_px > 0.0 {
                ask_px
            } else {
                f64::NAN
            };
            if mid.is_finite() && mid > 0.0 {
                self.mid_price = mid;
            }
        }

        // 每跨过一个 10 秒网格点输出一次当时的累计快照（无涨停触发条件）。
        if self.grid_due(sec) {
            self.emit_result(tick.data_time, ctx);
        }
    }

    fn on_entrust(&mut self, e: &Entrust, _ctx: &mut SignalContext) {
        let sec = Self::cst_sec_of_day(e.data_time);
        if !Self::in_day_window(sec) {
            return;
        }
        if e.is_sse_cancel() || e.volume <= 0 {
            return;
        }
        let is_buy = e.is_buy();
        let is_sell = e.is_sell();
        if !is_buy && !is_sell {
            return;
        }
        let amount = e.price * e.volume as f64;

        // d1：剔除 price<=0 后累计委托金额。
        if e.price > 0.0 {
            if is_buy {
                self.entrust_buy_amt += amount;
            } else {
                self.entrust_sell_amt += amount;
            }
        }

        // d4/d5：市价单 price=0 金额为 0、笔数照计；负价格视为无效。
        if e.price < 0.0 {
            return;
        }
        let sec = sec.max(self.last_sec);
        self.advance_to(sec);
        let idx = (sec as usize) % SLOT_COUNT;
        if is_buy {
            self.buy_num[idx] = self.buy_num[idx].saturating_add(1);
            self.buy_amt[idx] += amount;
        } else {
            self.sell_num[idx] = self.sell_num[idx].saturating_add(1);
            self.sell_amt[idx] += amount;
        }
        self.update_max(sec);
    }

    fn on_transaction(&mut self, t: &Transaction, _ctx: &mut SignalContext) {
        let sec = Self::cst_sec_of_day(t.data_time);
        if !Self::in_day_window(sec) {
            return;
        }
        if t.is_szse_cancel() || t.price <= 0.0 || t.volume <= 0 {
            return;
        }

        // d3：累计成交价相对最新有效 mid 的偏离；mid 尚无效时该笔不计。
        if self.mid_price.is_finite() {
            self.price_dev += (t.price - self.mid_price) * t.volume as f64;
        }

        // d2：仅连续竞价段，且双边委托号均大于 0 才判定主动方。
        if sec < END_1457_SEC && t.bid_order > 0 && t.ask_order > 0 {
            let amount = t.price * t.volume as f64;
            if t.bid_order > t.ask_order {
                self.active_buy_amt += amount;
            } else if t.ask_order > t.bid_order {
                self.active_sell_amt += amount;
            }
        }
    }
}

impl_signal_factory!(LimitUpStrengthSignal);

#[unsafe(no_mangle)]
pub extern "C" fn create_signal_factory(p: *const c_char) -> *mut c_void {
    let json = if p.is_null() {
        "{}"
    } else {
        unsafe { CStr::from_ptr(p) }.to_str().unwrap_or("{}")
    };
    Box::into_raw(Box::new(LimitUpStrengthSignal::from_json(json))) as *mut c_void
}

#[unsafe(no_mangle)]
pub extern "C" fn factory_create_signal(f: *mut c_void) -> *mut c_void {
    Box::into_raw(Box::new(unsafe { &*(f as *const LimitUpStrengthSignal) }.create()))
        as *mut c_void
}

#[unsafe(no_mangle)]
pub extern "C" fn destroy_signal_factory(f: *mut c_void) {
    if !f.is_null() {
        unsafe {
            drop(Box::from_raw(f as *mut LimitUpStrengthSignal));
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
// ── 单元测试 ─────────────────────────────────────────────────────────────────

#[cfg(test)]
mod tests {
    use super::*;
    use market_data_types::EntrustKind;

    fn at(sec_of_day: i64) -> i64 {
        sec_of_day * NS_PER_SEC - CST_OFFSET_NS
    }

    fn make_tick(ts: i64, price: f64, bid1: f64, ask1: f64) -> Tick {
        let mut bid_price = [0.0_f64; 10];
        let mut ask_price = [0.0_f64; 10];
        bid_price[0] = bid1;
        ask_price[0] = ask1;
        Tick {
            symbol: "000001.sz".to_string(),
            data_time: ts,
            last_price: price,
            pre_close: 10.0,
            open: price,
            high: price,
            low: price,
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

    fn make_entrust(ts: i64, is_buy: bool, price: f64, volume: i64) -> Entrust {
        Entrust {
            symbol: "000001.sz".to_string(),
            data_time: ts,
            order_number: 1,
            order_ori_no: 0,
            order_kind: EntrustKind::LimitOrder,
            function_code: if is_buy { b'B' } else { b'S' },
            price,
            volume,
        }
    }

    fn feed_tick(sig: &mut LimitUpStrengthSignal, ts: i64, buf: &mut Vec<SignalData>) {
        let mut ctx = SignalContext::new("000001.sz", ts, buf);
        sig.on_tick(&make_tick(ts, 10.0, 9.99, 10.01), &mut ctx);
    }

    fn feed_entrust(sig: &mut LimitUpStrengthSignal, e: &Entrust, buf: &mut Vec<SignalData>) {
        let mut ctx = SignalContext::new("000001.sz", e.data_time, buf);
        sig.on_entrust(e, &mut ctx);
    }

    fn new_sig() -> LimitUpStrengthSignal {
        let mut sig = LimitUpStrengthSignal::new();
        let mut buf = Vec::new();
        {
            let mut ctx = SignalContext::new("000001.sz", 0, &mut buf);
            sig.on_start(&mut ctx);
        }
        sig
    }

    /// 09:20:00 起每 10 秒 emit 一次；同网格内不重复。
    #[test]
    fn emits_on_each_10s_grid_from_0920() {
        let mut sig = new_sig();
        let mut buf = Vec::new();

        feed_tick(&mut sig, at(9 * 3600 + 19 * 60 + 59), &mut buf);
        assert!(buf.is_empty(), "09:19:59 窗口外不输出");

        feed_tick(&mut sig, at(9 * 3600 + 20 * 60), &mut buf);
        assert_eq!(buf.len(), 1);

        feed_tick(&mut sig, at(9 * 3600 + 20 * 60 + 3), &mut buf);
        feed_tick(&mut sig, at(9 * 3600 + 20 * 60 + 9), &mut buf);
        assert_eq!(buf.len(), 1, "同一 10 秒网格内不重复 emit");

        feed_tick(&mut sig, at(9 * 3600 + 20 * 60 + 10), &mut buf);
        assert_eq!(buf.len(), 2);
        assert_eq!(buf[1].ts_event, at(9 * 3600 + 20 * 60 + 10));
    }

    /// 09:20 起的委托计入统计；09:20 之前的不计。
    #[test]
    fn entrusts_counted_from_0920() {
        let mut sig = new_sig();
        let mut buf = Vec::new();

        // 09:19:59 的委托落在窗口外
        feed_entrust(&mut sig, &make_entrust(at(9 * 3600 + 19 * 60 + 59), true, 10.0, 1_000), &mut buf);
        // 09:20:05 的买单计入
        feed_entrust(&mut sig, &make_entrust(at(9 * 3600 + 20 * 60 + 5), true, 10.0, 1_000), &mut buf);
        feed_tick(&mut sig, at(9 * 3600 + 20 * 60), &mut buf);
        feed_tick(&mut sig, at(9 * 3600 + 20 * 60 + 10), &mut buf);

        let out = buf.last().unwrap();
        assert!((out.get("order_imbalance").unwrap() - 1.0).abs() < 1e-12);
        // d4：N 秒历史最大买单笔数/金额
        assert!((out.get("max_buy_order_num_10s").unwrap() - 1.0).abs() < 1e-12);
        assert!((out.get("max_buy_order_amount_10s").unwrap() - 10_000.0).abs() < 1e-12);
    }

    /// on_stop 不再输出（输出全部由 on_tick 的 10 秒网格驱动）。
    #[test]
    fn on_stop_emits_nothing() {
        let mut sig = new_sig();
        let mut buf = Vec::new();
        feed_tick(&mut sig, at(9 * 3600 + 20 * 60), &mut buf);
        assert_eq!(buf.len(), 1);
        {
            let mut ctx = SignalContext::new("000001.sz", at(15 * 3600), &mut buf);
            sig.on_stop(&mut ctx);
        }
        assert_eq!(buf.len(), 1, "on_stop 不得再补发");
    }

    /// 跨日（宿主每交易日调一次 on_start）重置网格与全部累计状态。
    #[test]
    fn on_start_resets_day_state() {
        let mut sig = new_sig();
        let mut buf = Vec::new();
        feed_entrust(
            &mut sig,
            &make_entrust(at(9 * 3600 + 20 * 60 + 5), true, 10.0, 1_000),
            &mut buf,
        );
        feed_tick(&mut sig, at(9 * 3600 + 20 * 60), &mut buf);
        assert_eq!(buf.len(), 1);
        assert!((buf[0].get("order_imbalance").unwrap() - 1.0).abs() < 1e-12);

        // 次日 on_start：累计清零、网格回到起点，09:20:00 重新输出
        {
            let mut ctx = SignalContext::new("000001.sz", 0, &mut buf);
            sig.on_start(&mut ctx);
        }
        feed_tick(&mut sig, at(9 * 3600 + 20 * 60) + NS_PER_DAY, &mut buf);
        assert_eq!(buf.len(), 2);
        // 累计量已清零 → 买卖金额都为 0，imbalance 为 NaN
        assert!(buf[1].get("order_imbalance").unwrap().is_nan());
    }
}
