//! limit_up_strength — 涨停前买卖强弱因子族（第二版口径，原生 hlib Signal）
//!
//! 统计窗口：触发 tick 之前的 `[09:30:00, 15:00:00)`；`tick` 用于更新微观中间价并确定发送时点，
//! 委托来自 `entrust`，成交来自 `transaction`。触发后状态冻结；未触发的股票-日不输出。
//!
//! 触发：`high_limit - last_price <= high_limit * 0.005` 首次成立。先更新触发 tick 的盘口（mid），再冻结。
//!
//! 第二版口径要点：
//! - d1 委托强弱：剔除撤单（`is_sse_cancel()` / `price<=0` / `volume<=0`）后累计买卖金额。
//! - d2 主动成交：剔除 `price<=0` 与单边委托号为 0 的行；仅统计 `[09:30, 14:57)`。
//! - d3 成交价偏离：mid 有效时累计 `(成交价 - mid) * volume`；单边委托号为 0 的行不因 d2 规则剔除。
//! - d4/d5：买入/卖出委托按 1 秒入桶，维护 N 秒滚动窗口和 `[sec-N+1, sec]` 的全天历史最大值；
//!   市价单 `price=0` 金额为 0、笔数照计；不是“最近 N 秒内单秒最大值”。
//! - d6：N 秒历史最大买单流 / 卖单流（笔数或金额），分母为 0 → NaN。
//! - 秒桶为定长 60 槽环形缓冲，单实例常驻内存约 1.8KB，不随时间增长。
//! - 日频因子在触发 tick 的 `on_tick` 内立即输出一次，输出记录使用触发 tick 的真实事件时间；
//!   `on_stop` 不输出。

use market_data_types::{Entrust, SignalData, Tick, Transaction};
use signal::{impl_signal_factory, Signal, SignalContext, SignalFactory};
use std::ffi::{c_char, c_void, CStr};

const NS_PER_SEC: i64 = 1_000_000_000;
const NS_PER_DAY: i64 = 86_400_000_000_000;
const CST_OFFSET_NS: i64 = 8 * 3600 * NS_PER_SEC;
const START_0930_SEC: i64 = 9 * 3600 + 30 * 60; // 34_200
const END_1457_SEC: i64 = 14 * 3600 + 57 * 60; // 53_820
const END_1500_SEC: i64 = 15 * 3600; // 54_000
const TRIGGER_TOL_PCT: f64 = 0.005;
const TRIGGER_EPS: f64 = 1e-9;
const SLOT_COUNT: usize = 60;
const WINDOWS: [usize; 4] = [3, 10, 30, 60];
const SIGNAL_NAME: &str = "limit_up_strength";

#[derive(Clone)]
struct LimitUpStrengthSignal {
    triggered: bool,
    trigger_ts: i64,
    trigger_sec: i64,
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
}

impl LimitUpStrengthSignal {
    fn new() -> Self {
        Self {
            triggered: false,
            trigger_ts: 0,
            trigger_sec: -1,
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
        sec >= START_0930_SEC && sec < END_1500_SEC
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

    fn emit_result(&self, ctx: &mut SignalContext) {
        let mut sd = SignalData::scalar(SIGNAL_NAME, ctx.symbol, self.trigger_ts, 0.0);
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
        if self.triggered {
            return;
        }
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

        // 先更新触发 tick 的盘口，再判断触发（d3 要求先更新 mid）。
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

        if tick.high_limit > 0.0 {
            let limit_gap = tick.high_limit - tick.last_price;
            if limit_gap <= tick.high_limit * TRIGGER_TOL_PCT + TRIGGER_EPS {
                self.triggered = true;
                self.trigger_ts = tick.data_time;
                self.trigger_sec = sec;
                // 触发 tick 内立即输出；状态自此冻结，on_stop 不再输出。
                self.emit_result(ctx);
            }
        }
    }

    fn on_entrust(&mut self, e: &Entrust, _ctx: &mut SignalContext) {
        if self.triggered {
            return;
        }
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
        if self.triggered {
            return;
        }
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