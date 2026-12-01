//! limit_up_auction_cancel — 集合竞价 [09:15, 09:20] 累计撤单比率，在最新价首次进入今日涨停价 0.5% 带时于 tick 发送一次。
//!
//! 口径（用户 2026-11-22 归一化定义）：
//! - 撤单与新增委托统计窗口固定为北京时间 `[09:15:00, 09:20:00]`（含端点）；触发发生在
//!   窗口内时，实际只统计到触发 tick 的时点 `T`（事件流顺序到达，触发后立即停止累计）。
//! - 触发：`high_limit - last_price <= high_limit * 0.5%`（距今日涨停价 0.5%，与
//!   `limit_up_time` / `limit_up_momentum` / `limit_up_strength` 同口径）的第一次 tick，
//!   在 `on_tick` 中 emit 一次；
//!   不在 `on_stop` 处理或输出。触发判定的行情时段限制为 `[09:15:00, 09:30:00]`（含端点），
//!   避免开盘前测试 tick 与连续竞价时段的行情误触发。
//! - 沪市（.sh）：撤单在委托流，`OrderKind='D'`（`EntrustKind::Delete`）。撤单记录自带
//!   被撤剩余量与委托价，金额直接 `Price * Volume`，因此不缓存订单。
//! - 深市（.sz）：撤单在成交流，`FunctionCode='C'`（`TradeKind::Cancel`）；
//!   `AskOrder==0` 为买方撤单、`BidOrder==0` 为卖方撤单，撤销量取撤单行 `Volume`。
//!   深市撤单行 `Price==0`，撤单金额用委托流缓存的原委托价 × 撤销量。缓存只在统计窗口内
//!   建立，并在订单全部成交、撤销或部分成交后剩余全部撤销时立即移除；触发和日末再清空。
//! - 新增委托分母（同一窗口、截至触发 tick）：
//!   `entrust_count` = 新增委托笔数（沪市 `OrderKind='A'`，深市 `'0'/'1'/'U'`）；
//!   `entrust_amount` = Σ(委托价 × 委托量)，沪市委托量为剩余量口径。
//! - 输出 7 个 `auction_` 前缀比率，分母统一 `max(分母, 1)`：
//!   `auction_cancel_count_ratio = cancel_count / entrust_count`，
//!   `auction_big_cancel_count_ratio = big_cancel_count / cancel_count`，
//!   `auction_cancel_amount_ratio = cancel_amount / entrust_amount`（turnover 口径为窗口新增委托金额），
//!   `auction_big_cancel_amount_ratio = big_cancel_amount / cancel_amount`，
//!   `auction_sell_cancel_count_ratio = sell_cancel_count / cancel_count`，
//!   `auction_sell_big_cancel_amount_ratio = sell_big_cancel_amount / big_cancel_amount`，
//!   `auction_max_1min_cancel_amount_ratio = max_1min_cancel_amount / cancel_amount`。
//! - 大额阈值：单笔撤单金额 `> 100000` 元。
//! - `max_1min_cancel_amount`：相邻撤单间隔 `<= 60s` 续链累加，`> 60s` 时先折叠
//!   `max(历史最大链, 当前链)`，再以当前撤单金额重开一条链；发送前再折叠一次。

use std::collections::HashMap;
use std::ffi::{c_char, c_void, CStr};

use market_data_types::{Entrust, EntrustKind, SignalData, Tick, Transaction};
use signal::{impl_signal_factory, Signal, SignalContext, SignalFactory};

/// 单笔大额撤单阈值（元）。
const BIG_CANCEL_THRESHOLD: f64 = 100_000.0;
/// 连续撤单链允许的最大相邻间隔（纳秒）。
const CHAIN_GAP_NS: i64 = 60_000_000_000;
/// 涨停触发容差：涨停价下方 0.5% × 涨停价。
const LIMIT_UP_TOLERANCE_RATIO: f64 = 0.005;
/// 浮点容差，保证“恰好差 0.5%”也计入触发。
const TRIGGER_EPS: f64 = 1e-9;

const NS_PER_SEC: i64 = 1_000_000_000;
const NS_PER_DAY: i64 = 86_400 * NS_PER_SEC;
const BEIJING_OFFSET_NS: i64 = 8 * 3_600 * NS_PER_SEC;

/// 撤单统计窗口：09:15:00（北京时间，秒）。
const CANCEL_START_SEC: i64 = 9 * 3_600 + 15 * 60;
/// 撤单统计窗口：09:20:00（北京时间，秒）。
const CANCEL_END_SEC: i64 = 9 * 3_600 + 20 * 60;
/// 触发判定允许的最早时间（09:15:00），过滤开盘前测试 tick。
const TRIGGER_START_SEC: i64 = CANCEL_START_SEC;
/// 触发判定允许的最晚时间（09:30:00），过滤连续竞价时段的行情。
const TRIGGER_END_SEC: i64 = 9 * 3_600 + 30 * 60;

/// 深市订单缓存项：原委托价与剩余未成交量。
#[derive(Debug, Clone, Copy)]
struct SzOrder {
    price: f64,
    remaining: i64,
}

/// 集合竞价累计撤单。
#[derive(Clone)]
pub struct LimitUpCancel {
    fired: bool,
    cancel_count: u64,
    big_cancel_count: u64,
    cancel_amount: f64,
    big_cancel_amount: f64,
    sell_cancel_count: u64,
    sell_big_cancel_amount: f64,
    /// 窗口内新增委托笔数（沪市 Add、深市新委托）。
    entrust_count: u64,
    /// 窗口内新增委托金额，金额分母。
    entrust_amount: f64,
    /// 已折叠的历史最大链金额。
    chain_max: f64,
    /// 当前连续撤单链金额。
    chain_cur: f64,
    /// 当前链上一笔撤单时间（纳秒）。
    chain_last_ts: Option<i64>,
    /// 深市 订单号 -> 原委托价与剩余量；仅缓存统计窗口内的委托。
    sz_orders: HashMap<u64, SzOrder>,
}

impl LimitUpCancel {
    fn new() -> Self {
        Self {
            fired: false,
            cancel_count: 0,
            big_cancel_count: 0,
            cancel_amount: 0.0,
            big_cancel_amount: 0.0,
            sell_cancel_count: 0,
            sell_big_cancel_amount: 0.0,
            entrust_count: 0,
            entrust_amount: 0.0,
            chain_max: 0.0,
            chain_cur: 0.0,
            chain_last_ts: None,
            sz_orders: HashMap::new(),
        }
    }

    fn from_json(_json: &str) -> Self {
        Self::new()
    }

    fn reset(&mut self) {
        *self = Self::new();
    }

    /// 累积一笔统计窗口内的撤单，并维护连续一分钟撤单链。
    ///
    /// `is_sell` 为 `None` 表示方向字段不可用：仍计入总撤单，但不计入卖出撤单。
    fn record_cancel(&mut self, amount: f64, is_sell: Option<bool>, ts: i64) {
        let amount = if amount.is_finite() && amount > 0.0 {
            amount
        } else {
            0.0
        };
        self.cancel_count += 1;
        self.cancel_amount += amount;
        if amount > BIG_CANCEL_THRESHOLD {
            self.big_cancel_count += 1;
            self.big_cancel_amount += amount;
            if is_sell == Some(true) {
                self.sell_big_cancel_amount += amount;
            }
        }
        if is_sell == Some(true) {
            self.sell_cancel_count += 1;
        }

        match self.chain_last_ts {
            None => self.chain_cur = amount,
            Some(prev) if ts - prev <= CHAIN_GAP_NS => self.chain_cur += amount,
            Some(_) => {
                self.chain_max = self.chain_max.max(self.chain_cur);
                self.chain_cur = amount;
            }
        }
        self.chain_last_ts = Some(ts);
    }

    /// 折叠当前链后返回连续一分钟内撤单金额的最大值。
    fn folded_max_1min(&mut self) -> f64 {
        self.chain_max = self.chain_max.max(self.chain_cur);
        self.chain_max
    }
}

impl Signal for LimitUpCancel {
    fn name(&self) -> &str {
        "limit_up_auction_cancel"
    }

    fn on_start(&mut self, _ctx: &mut SignalContext) {
        self.reset();
    }

    fn on_stop(&mut self, _ctx: &mut SignalContext) {
        // 按定义不在 on_stop 计算或输出；仅释放当日缓存。
        self.sz_orders.clear();
    }

    fn on_entrust(&mut self, e: &Entrust, ctx: &mut SignalContext) {
        if self.fired {
            return;
        }

        if is_szse(ctx.symbol) {
            // 深市委托流不含撤单，只缓存统计窗口内新委托的原委托价与剩余量，
            // 供成交流撤单回查价格；订单结束（成交完/撤销）时立即移除。
            if !in_cancel_window(e.data_time) {
                return;
            }
            let is_new_order = matches!(
                e.order_kind,
                EntrustKind::LimitOrder | EntrustKind::MarketOrder | EntrustKind::BestPrice
            );
            if is_new_order && e.volume > 0 {
                self.entrust_count += 1;
                self.entrust_amount += e.price * e.volume as f64;
                self.sz_orders.insert(
                    e.order_number,
                    SzOrder { price: e.price, remaining: e.volume },
                );
            }
            return;
        }

        if !is_sse(ctx.symbol) {
            return;
        }

        // 沪市撤单在委托流：Delete 记录自带被撤剩余量与委托价，无需缓存订单。
        if e.is_sse_cancel() && in_cancel_window(e.data_time) {
            let is_sell = if e.is_sell() {
                Some(true)
            } else if e.is_buy() {
                Some(false)
            } else {
                None
            };
            let amount = e.price * e.volume as f64;
            self.record_cancel(amount, is_sell, e.data_time);
        }

        // 沪市新增委托：累计同窗口分母。委托量为剩余量口径。
        if matches!(e.order_kind, EntrustKind::Add) && in_cancel_window(e.data_time) {
            self.entrust_count += 1;
            self.entrust_amount += e.price * e.volume as f64;
        }
    }

    fn on_transaction(&mut self, t: &Transaction, ctx: &mut SignalContext) {
        if self.fired || !is_szse(ctx.symbol) {
            return;
        }
        // 沪市撤单不在成交流；深市撤单也只可能发生在 [09:15, 09:20]。
        if !in_cancel_window(t.data_time) {
            return;
        }

        if t.is_szse_cancel() {
            if let Some((order_id, is_buy)) = t.szse_cancel_order_id() {
                // 撤单行 Price==0，用缓存的原委托价计算撤单金额；撤单后订单结束，
                // 无论此前是否部分成交，剩余部分撤销后立即移除缓存。
                let price = self
                    .sz_orders
                    .remove(&order_id)
                    .map(|o| o.price)
                    .unwrap_or(0.0);
                let amount = price * t.volume as f64;
                self.record_cancel(amount, Some(!is_buy), t.data_time);
            }
            return;
        }

        // 深市正常成交：扣减买卖双方缓存订单的剩余量，全部成交后移除缓存。
        if t.volume > 0 {
            for order_id in [t.bid_order, t.ask_order] {
                if order_id == 0 {
                    continue;
                }
                let mut exhausted = false;
                if let Some(order) = self.sz_orders.get_mut(&order_id) {
                    order.remaining -= t.volume;
                    exhausted = order.remaining <= 0;
                }
                if exhausted {
                    self.sz_orders.remove(&order_id);
                }
            }
        }
    }

    fn on_tick(&mut self, tick: &Tick, ctx: &mut SignalContext) {
        if self.fired || !in_trigger_window(tick.data_time) {
            return;
        }
        if tick.last_price <= 0.0 || tick.high_limit <= 0.0 {
            return;
        }

        // 首次进入今日涨停价 0.5% 带：发送一次。
        if tick.high_limit - tick.last_price
            > tick.high_limit * LIMIT_UP_TOLERANCE_RATIO + TRIGGER_EPS
        {
            return;
        }

        self.fired = true;
        let max_1min = self.folded_max_1min();

        let cancel_count = self.cancel_count as f64;
        let cancel_amount = self.cancel_amount;
        let big_cancel_count = self.big_cancel_count as f64;
        let big_cancel_amount = self.big_cancel_amount;
        let sell_cancel_count = self.sell_cancel_count as f64;
        let sell_big_cancel_amount = self.sell_big_cancel_amount;
        let entrust_count = self.entrust_count as f64;
        let entrust_amount = self.entrust_amount;

        let ratios = [
            (
                "auction_cancel_count_ratio",
                safe_ratio(cancel_count, entrust_count),
            ),
            (
                "auction_big_cancel_count_ratio",
                safe_ratio(big_cancel_count, cancel_count),
            ),
            (
                "auction_cancel_amount_ratio",
                safe_ratio(cancel_amount, entrust_amount),
            ),
            (
                "auction_big_cancel_amount_ratio",
                safe_ratio(big_cancel_amount, cancel_amount),
            ),
            (
                "auction_sell_cancel_count_ratio",
                safe_ratio(sell_cancel_count, cancel_count),
            ),
            (
                "auction_sell_big_cancel_amount_ratio",
                safe_ratio(sell_big_cancel_amount, big_cancel_amount),
            ),
            (
                "auction_max_1min_cancel_amount_ratio",
                safe_ratio(max_1min, cancel_amount),
            ),
        ];

        // SignalData::scalar 的首个值键固定为 "value"，改为业务字段名，
        // 保证最终表中只出现 outputs 声明的 7 个业务列。
        let mut sig = SignalData::scalar(
            self.name(),
            ctx.symbol,
            tick.data_time,
            ratios[0].1,
        );
        if let Some(first) = sig.values.first_mut() {
            first.0 = ratios[0].0.to_string();
        }
        let mut sig = sig;
        for (key, value) in &ratios[1..] {
            sig = sig.with_value(*key, *value);
        }
        ctx.emit(sig);

        // 触发后不再需要任何订单状态。
        self.sz_orders.clear();
    }
}

/// 比率：分母统一取 `max(分母, 1)`，非有限值回退 0。
fn safe_ratio(numerator: f64, denominator: f64) -> f64 {
    if numerator.is_finite() && denominator.is_finite() {
        numerator / denominator.max(1.0)
    } else {
        0.0
    }
}

/// 北京时间日内秒数（0..86400）。
fn sec_of_day(ts_ns: i64) -> i64 {
    (ts_ns + BEIJING_OFFSET_NS).rem_euclid(NS_PER_DAY) / NS_PER_SEC
}

/// 撤单事件是否落在 [09:15:00, 09:20:00]。
fn in_cancel_window(ts_ns: i64) -> bool {
    let sec = sec_of_day(ts_ns);
    sec >= CANCEL_START_SEC && sec <= CANCEL_END_SEC
}

/// tick 是否允许参与触发判定：[09:15:00, 09:30:00]。
fn in_trigger_window(ts_ns: i64) -> bool {
    let sec = sec_of_day(ts_ns);
    sec >= TRIGGER_START_SEC && sec <= TRIGGER_END_SEC
}

/// 是否为深市证券；兼容 `002081.sz`、`SZ002081` 与内部 `sz002081`。
fn is_szse(symbol: &str) -> bool {
    let s = symbol.trim().to_ascii_lowercase();
    s.starts_with("sz") || s.ends_with(".sz")
}

/// 是否为沪市证券；兼容 `600396.sh`、`SH600396` 与内部 `sh600396`。
fn is_sse(symbol: &str) -> bool {
    let s = symbol.trim().to_ascii_lowercase();
    s.starts_with("sh") || s.ends_with(".sh")
}

impl_signal_factory!(LimitUpCancel);

#[unsafe(no_mangle)]
pub extern "C" fn create_signal_factory(p: *const c_char) -> *mut c_void {
    let json = if p.is_null() {
        "{}"
    } else {
        unsafe { CStr::from_ptr(p) }.to_str().unwrap_or("{}")
    };
    Box::into_raw(Box::new(LimitUpCancel::from_json(json))) as *mut c_void
}

#[unsafe(no_mangle)]
pub extern "C" fn factory_create_signal(f: *mut c_void) -> *mut c_void {
    let factory = unsafe { &*(f as *const LimitUpCancel) };
    Box::into_raw(Box::new(factory.create())) as *mut c_void
}

#[unsafe(no_mangle)]
pub extern "C" fn destroy_signal_factory(f: *mut c_void) {
    if !f.is_null() {
        unsafe {
            drop(Box::from_raw(f as *mut LimitUpCancel));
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

#[cfg(test)]
mod tests {
    use super::*;
    use market_data_types::{BsFlag, TradeKind};

    const DAY: i64 = 20_000 * NS_PER_DAY; // 任意基准日，仅用于测试

    fn ts(h: i64, m: i64, s: i64) -> i64 {
        DAY + (h * 3_600 + m * 60 + s) * NS_PER_SEC - BEIJING_OFFSET_NS
    }

    fn make_signal() -> LimitUpCancel {
        LimitUpCancel::new()
    }

    fn make_tick(symbol: &str, t: i64, last: f64, pre: f64) -> Tick {
        Tick {
            symbol: symbol.to_string(),
            data_time: t,
            last_price: last,
            pre_close: pre,
            open: pre,
            high: last,
            low: pre,
            high_limit: pre * 1.1,
            low_limit: pre * 0.9,
            bid_price: [0.0; 10],
            ask_price: [0.0; 10],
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

    fn make_entrust(
        symbol: &str,
        t: i64,
        order_number: u64,
        order_ori_no: u64,
        kind: EntrustKind,
        code: u8,
        price: f64,
        volume: i64,
    ) -> Entrust {
        Entrust {
            symbol: symbol.to_string(),
            data_time: t,
            order_number,
            order_ori_no,
            order_kind: kind,
            function_code: code,
            price,
            volume,
        }
    }

    fn make_tx(
        symbol: &str,
        t: i64,
        bid: u64,
        ask: u64,
        kind: TradeKind,
        price: f64,
        volume: i64,
    ) -> Transaction {
        Transaction {
            symbol: symbol.to_string(),
            data_time: t,
            index: 0,
            bid_order: bid,
            ask_order: ask,
            trade_kind: kind,
            bs_flag: BsFlag::Unknown,
            price,
            volume,
        }
    }

    fn run(sig: &mut LimitUpCancel, events: impl FnOnce(&mut LimitUpCancel, &mut SignalContext), symbol: &str) -> Vec<SignalData> {
        let mut buf = Vec::new();
        let mut ctx = SignalContext::new(symbol, ts(9, 16, 0), &mut buf);
        events(sig, &mut ctx);
        buf
    }

    fn assert_ratio(data: &SignalData, key: &str, expected: f64) {
        let got = data.get(key).unwrap_or_else(|| panic!("missing {key}"));
        assert!(
            (got - expected).abs() < 1e-9,
            "{key}: got {got}, expected {expected}"
        );
    }

    #[test]
    fn sse_delete_uses_own_price_and_volume() {
        let mut sig = make_signal();
        let buf = run(&mut sig, |s, ctx| {
            // 09:14:59 窗口前新增委托，忽略
            let e = make_entrust("600000.sh", ts(9, 14, 59), 9, 0, EntrustKind::Add, b'B', 10.0, 50_000);
            s.on_entrust(&e, ctx);
            // 09:15:30 买入新增 200000 元
            let e = make_entrust("600000.sh", ts(9, 15, 30), 10, 0, EntrustKind::Add, b'B', 10.0, 20_000);
            s.on_entrust(&e, ctx);
            // 09:15:40 卖出新增 100000 元
            let e = make_entrust("600000.sh", ts(9, 15, 40), 12, 0, EntrustKind::Add, b'S', 10.0, 10_000);
            s.on_entrust(&e, ctx);
            // 09:15:50 系统消息，忽略
            let e = make_entrust("600000.sh", ts(9, 15, 50), 14, 0, EntrustKind::System, b'B', 10.0, 9_999);
            s.on_entrust(&e, ctx);
            // 09:16 买入撤单：120000 元
            let e = make_entrust("600000.sh", ts(9, 16, 0), 11, 10, EntrustKind::Delete, b'B', 10.0, 12_000);
            s.on_entrust(&e, ctx);
            // 09:17 卖出撤单：90000 元（非大额）
            let e = make_entrust("600000.sh", ts(9, 17, 0), 13, 12, EntrustKind::Delete, b'S', 10.0, 9_000);
            s.on_entrust(&e, ctx);
            // 09:21 超出窗口，忽略
            let e = make_entrust("600000.sh", ts(9, 21, 0), 15, 14, EntrustKind::Delete, b'B', 10.0, 1_000);
            s.on_entrust(&e, ctx);
            let tick = make_tick("600000.sh", ts(9, 25, 0), 11.0, 10.0);
            s.on_tick(&tick, ctx);
        }, "600000.sh");
        assert_eq!(buf.len(), 1);
        let data = &buf[0];
        assert!(data.get("value").is_none());
        assert!(data.get("cancel_count").is_none());
        assert_ratio(data, "auction_cancel_count_ratio", 1.0);
        assert_ratio(data, "auction_big_cancel_count_ratio", 0.5);
        assert_ratio(data, "auction_cancel_amount_ratio", 0.7);
        assert_ratio(data, "auction_big_cancel_amount_ratio", 120_000.0 / 210_000.0);
        assert_ratio(data, "auction_sell_cancel_count_ratio", 0.5);
        assert_ratio(data, "auction_sell_big_cancel_amount_ratio", 0.0);
        assert_ratio(data, "auction_max_1min_cancel_amount_ratio", 1.0);
    }

    #[test]
    fn szse_cancel_uses_cached_order_price() {
        let mut sig = make_signal();
        let buf = run(&mut sig, |s, ctx| {
            // 09:15:30 买单 6000 @ 20.00
            let e = make_entrust("000001.sz", ts(9, 15, 30), 100, 0, EntrustKind::LimitOrder, b'B', 20.0, 6_000);
            s.on_entrust(&e, ctx);
            // 09:15:40 卖单 500 @ 21.00
            let e = make_entrust("000001.sz", ts(9, 15, 40), 200, 0, EntrustKind::LimitOrder, b'S', 21.0, 500);
            s.on_entrust(&e, ctx);
            // 09:16:00 买撤 6000，撤单行 Price=0
            let t = make_tx("000001.sz", ts(9, 16, 0), 100, 0, TradeKind::Cancel, 0.0, 6_000);
            s.on_transaction(&t, ctx);
            // 09:16:30 卖撤 500
            let t = make_tx("000001.sz", ts(9, 16, 30), 0, 200, TradeKind::Cancel, 0.0, 500);
            s.on_transaction(&t, ctx);
            let tick = make_tick("000001.sz", ts(9, 25, 0), 11.0, 10.0);
            s.on_tick(&tick, ctx);
        }, "000001.sz");
        assert_eq!(buf.len(), 1);
        let data = &buf[0];
        assert_ratio(data, "auction_cancel_count_ratio", 1.0);
        assert_ratio(data, "auction_big_cancel_count_ratio", 0.5);
        assert_ratio(data, "auction_cancel_amount_ratio", 1.0);
        assert_ratio(data, "auction_big_cancel_amount_ratio", 120_000.0 / 130_500.0);
        assert_ratio(data, "auction_sell_cancel_count_ratio", 0.5);
        assert_ratio(data, "auction_sell_big_cancel_amount_ratio", 0.0);
        assert_ratio(data, "auction_max_1min_cancel_amount_ratio", 1.0);
    }

    #[test]
    fn szse_partial_fill_then_cancel_removes_cache_and_uses_cancel_volume() {
        let mut sig = make_signal();
        let buf = run(&mut sig, |s, ctx| {
            let e = make_entrust("000001.sz", ts(9, 15, 30), 100, 0, EntrustKind::LimitOrder, b'B', 20.0, 1_000);
            s.on_entrust(&e, ctx);
            // 成交 400，缓存剩余 600
            let t = make_tx("000001.sz", ts(9, 15, 50), 100, 999, TradeKind::Trade, 20.0, 400);
            s.on_transaction(&t, ctx);
            // 剩余 600 全部撤销
            let t = make_tx("000001.sz", ts(9, 16, 0), 100, 0, TradeKind::Cancel, 0.0, 600);
            s.on_transaction(&t, ctx);
            // 再次撤同一订单（不应再命中缓存）
            let t = make_tx("000001.sz", ts(9, 16, 10), 100, 0, TradeKind::Cancel, 0.0, 100);
            s.on_transaction(&t, ctx);
            let tick = make_tick("000001.sz", ts(9, 25, 0), 11.0, 10.0);
            s.on_tick(&tick, ctx);
        }, "000001.sz");
        let data = &buf[0];
        assert_ratio(data, "auction_cancel_count_ratio", 2.0);
        assert_ratio(data, "auction_big_cancel_count_ratio", 0.0);
        assert_ratio(data, "auction_cancel_amount_ratio", 0.6); // 12000 / 20000
        assert_ratio(data, "auction_big_cancel_amount_ratio", 0.0);
        assert_ratio(data, "auction_sell_cancel_count_ratio", 0.0);
        assert_ratio(data, "auction_sell_big_cancel_amount_ratio", 0.0);
        assert_ratio(data, "auction_max_1min_cancel_amount_ratio", 1.0);
    }

    #[test]
    fn trigger_only_once_and_uses_limit_band() {
        let mut sig = make_signal();
        // 昨收 10.00 → 涨停 11.00，0.5% × 涨停价 = 0.055，触发价 10.945：未进带不触发。
        let buf = run(&mut sig, |s, ctx| {
            let tick = make_tick("600000.sh", ts(9, 24, 0), 10.94, 10.0);
            s.on_tick(&tick, ctx);
        }, "600000.sh");
        assert!(buf.is_empty());
        // 第一次越过触发，后续 tick 不再触发；无委托时比率均为 0
        let buf = run(&mut sig, |s, ctx| {
            let tick = make_tick("600000.sh", ts(9, 24, 3), 11.0, 10.0);
            s.on_tick(&tick, ctx);
            let tick = make_tick("600000.sh", ts(9, 24, 6), 11.0, 10.0);
            s.on_tick(&tick, ctx);
        }, "600000.sh");
        assert_eq!(buf.len(), 1);
        assert_ratio(&buf[0], "auction_cancel_count_ratio", 0.0);
        assert_ratio(&buf[0], "auction_cancel_amount_ratio", 0.0);
        assert_ratio(&buf[0], "auction_max_1min_cancel_amount_ratio", 0.0);
        assert_eq!(buf[0].ts_event, ts(9, 24, 3));
    }

    #[test]
    fn out_of_window_szse_add_ignored_for_denominator() {
        let mut sig = make_signal();
        let buf = run(&mut sig, |s, ctx| {
            let e = make_entrust("000001.sz", ts(9, 14, 59), 1, 0, EntrustKind::LimitOrder, b'B', 20.0, 1_000);
            s.on_entrust(&e, ctx);
            let e = make_entrust("000001.sz", ts(9, 21, 0), 2, 0, EntrustKind::LimitOrder, b'B', 20.0, 1_000);
            s.on_entrust(&e, ctx);
            let e = make_entrust("000001.sz", ts(9, 15, 30), 3, 0, EntrustKind::LimitOrder, b'B', 20.0, 1_000);
            s.on_entrust(&e, ctx);
            let t = make_tx("000001.sz", ts(9, 16, 0), 3, 0, TradeKind::Cancel, 0.0, 500);
            s.on_transaction(&t, ctx);
            let tick = make_tick("000001.sz", ts(9, 25, 0), 11.0, 10.0);
            s.on_tick(&tick, ctx);
        }, "000001.sz");
        // 只有窗口内 1 笔新增委托（20000 元）与 1 笔撤单（10000 元）
        assert_ratio(&buf[0], "auction_cancel_count_ratio", 1.0);
        assert_ratio(&buf[0], "auction_cancel_amount_ratio", 0.5);
    }

    #[test]
    fn test_is_szse_accepts_formats() {
        assert!(is_szse("002081.sz"));
        assert!(is_szse("SZ002081"));
        assert!(is_szse("sz002081"));
        assert!(!is_szse("600396.SH"));
        assert!(is_sse("600396.SH"));
        assert!(is_sse("sh600396"));
    }
    #[test]
    fn signal_name_is_limit_up_auction_cancel() {
        // 与 limit_up_cancel_v4 的 `limit_up_cancel` 区分，避免同名撞车。
        assert_eq!(make_signal().name(), "limit_up_auction_cancel");
    }

    #[test]
    fn trigger_after_0930_ignored() {
        // 09:30:00 恰在触发窗内（含端点），可输出。
        let mut sig = make_signal();
        let buf = run(&mut sig, |s, ctx| {
            let e = make_entrust("600000.sh", ts(9, 16, 0), 11, 10, EntrustKind::Delete, b'B', 10.0, 12_000);
            s.on_entrust(&e, ctx);
            let tick = make_tick("600000.sh", ts(9, 30, 0), 11.0, 10.0);
            s.on_tick(&tick, ctx);
        }, "600000.sh");
        assert_eq!(buf.len(), 1);
        assert_eq!(buf[0].ts_event, ts(9, 30, 0));

        // 09:30:01 已在触发窗外：不输出。
        let mut sig = make_signal();
        let buf = run(&mut sig, |s, ctx| {
            let tick = make_tick("600000.sh", ts(9, 30, 1), 11.0, 10.0);
            s.on_tick(&tick, ctx);
            let tick = make_tick("600000.sh", ts(10, 30, 0), 11.0, 10.0);
            s.on_tick(&tick, ctx);
        }, "600000.sh");
        assert!(buf.is_empty(), "9:30 后首次进入涨停带不再输出");
    }
}
