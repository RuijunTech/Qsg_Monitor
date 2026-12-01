//! limit_up_cancel — 涨停累计撤单统计的归一化比率（v4，周期快照版）。
//!
//! 实现口径（2026-11-23 修订：去掉涨停触发，改为周期快照）：
//! - 统计窗口为 `[09:20:00, T]`（北京时间），`T` 为当前 emit 的 tick 时间；
//!   事件时间取事件自身 `data_time`，窗口上界按 `[09:20:00, 15:00:00]` 校验。
//! - emit 节奏：`09:20:00` 起按墙钟整 10 秒网格（09:20:00 / 09:20:10 / …），
//!   由上跨网格边界后的第一笔 tick 在 `on_tick` 输出一次当日至今的累计快照；
//!   不再有「涨停邻近」触发条件，也不再只输出一次。
//! - 沪市（.sh）撤单在委托流：`OrderKind='D'`（`EntrustKind::Delete`）；Delete 记录自带
//!   被撤剩余量与委托价，金额直接 `volume * price`，不缓存订单。
//! - 深市（.sz）撤单在成交流：`FunctionCode='C'`（`TradeKind::Cancel`），`AskOrder==0`
//!   为买方撤单、`BidOrder==0` 为卖方撤单。深市撤单行 `Price==0`，金额用订单流缓存的原
//!   委托价 × 撤销量；订单全部成交、撤销、或部分成交后剩余全部撤销时立即移除缓存。
//! - 大额阈值：单笔撤单金额 `> 100000` 元。
//! - `max_1min_cancel_amount`：相邻撤单间隔 `<= 60s` 续链累加，`> 60s` 先折叠历史最大链
//!   金额，再用当前撤单金额重开一条链；发送前再折叠一次。
//! - 归一化：每次 emit 输出 7 个比率，所有分母做 `max(denom, 1)` 保护；
//!   `entrust_count` 为 `[09:20, T]` 内新增委托笔数（沪市 Add，深市限价/市价/本方最优）；
//!   `turnover` 取 emit tick 的 `acc_turnover`；缺失时用窗口内逐 tick `turnover` 累加（当天到 T 的累计成交额）。
//! - 截面百分位不在本事件实例内计算；本因子只输出归一化比率字段。

use std::collections::HashMap;
use std::ffi::{c_char, c_void, CStr};

use market_data_types::{Entrust, EntrustKind, SignalData, Tick, Transaction};
use signal::{impl_signal_factory, Signal, SignalContext, SignalFactory};

/// 单笔大额撤单阈值（元）。
const BIG_CANCEL_THRESHOLD: f64 = 100_000.0;
/// 连续撤单链的最大相邻间隔（纳秒）。
const CHAIN_GAP_NS: i64 = 60_000_000_000;
/// 统计窗口起点：09:20:00（北京时间，秒）。
const WINDOW_START_SEC: i64 = 9 * 3600 + 20 * 60;
/// 15:00:00（北京时间，秒）。
const WINDOW_END_SEC: i64 = 15 * 3600;
const NS_PER_SEC: i64 = 1_000_000_000;
const NS_PER_DAY: i64 = 86_400 * NS_PER_SEC;
const BEIJING_OFFSET_NS: i64 = 8 * 3600 * NS_PER_SEC;
/// emit 起点：09:20:00（北京日内秒）。
const EMIT_START_SEC: i64 = WINDOW_START_SEC;
/// emit 网格周期：10 秒。
const EMIT_PERIOD_SEC: i64 = 10;

/// 深市订单缓存项：原委托价与剩余未成交量。
#[derive(Debug, Clone, Copy)]
struct SzOrder {
    price: f64,
    remaining: i64,
}

/// 涨停前累计撤单的归一化比率（09:20 起每 10 秒输出一次累计快照）。
#[derive(Clone)]
pub struct LimitUpCancel {
    cancel_count: u64,
    big_cancel_count: u64,
    cancel_amount: f64,
    big_cancel_amount: f64,
    sell_cancel_count: u64,
    sell_big_cancel_amount: f64,
    /// `[09:20, T]` 内新增委托笔数。
    entrust_count: u64,
    /// `[09:20, T]` 内逐 tick 累计成交额（AccTurnover 缺失时的兜底）。
    turnover_acc: f64,
    /// 已折叠的历史最大链金额。
    chain_max: f64,
    /// 当前连续撤单链金额。
    chain_cur: f64,
    /// 当前链上一笔撤单时间（纳秒）。
    chain_last_ts: Option<i64>,
    /// 深市 订单号 -> 原委托价与剩余量；及时移除已结束订单，避免内存膨胀。
    sz_orders: HashMap<u64, SzOrder>,
    /// 上一次 emit 命中的 10 秒网格编号（自 09:20:00 起）；-1 表示尚未 emit。
    last_grid: i64,
}

impl LimitUpCancel {
    fn new() -> Self {
        Self {
            cancel_count: 0,
            big_cancel_count: 0,
            cancel_amount: 0.0,
            big_cancel_amount: 0.0,
            sell_cancel_count: 0,
            sell_big_cancel_amount: 0.0,
            entrust_count: 0,
            turnover_acc: 0.0,
            chain_max: 0.0,
            chain_cur: 0.0,
            chain_last_ts: None,
            sz_orders: HashMap::new(),
            last_grid: -1,
        }
    }

    fn from_json(_json: &str) -> Self {
        Self::new()
    }

    fn reset(&mut self) {
        *self = Self::new();
    }

    /// 累积一笔窗口内撤单，并维护 1 分钟连续撤单链。
    fn record_cancel(&mut self, amount: f64, is_sell: bool, ts: i64) {
        self.cancel_count += 1;
        self.cancel_amount += amount;
        if is_sell {
            self.sell_cancel_count += 1;
        }
        if amount > BIG_CANCEL_THRESHOLD {
            self.big_cancel_count += 1;
            self.big_cancel_amount += amount;
            if is_sell {
                self.sell_big_cancel_amount += amount;
            }
        }

        match self.chain_last_ts {
            None => {
                self.chain_cur = amount;
            }
            Some(prev) if ts - prev <= CHAIN_GAP_NS => {
                self.chain_cur += amount;
            }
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

    /// 事件时间是否跨越了新的 10 秒网格点；跨越则记录并返回 true。
    ///
    /// 网格自 09:20:00 起按墙钟对齐（09:20:00 / 09:20:10 / …），跨越网格边界后的
    /// 第一笔事件负责 emit，因此报点时间会略晚于网格点（行情事件驱动）。
    fn grid_due(&mut self, ts_ns: i64) -> bool {
        let sec = sec_of_day(ts_ns);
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
}

impl Signal for LimitUpCancel {
    fn name(&self) -> &str {
        // 信号名与 crate/文件名一致：`limit_up_cancel` 是**旧版**（原始计数/金额），
        // 本 crate 是**新版比率**。同名会让"指向旧段"的配置静默取到错误的列。
        "limit_up_cancel_v4"
    }

    fn on_start(&mut self, _ctx: &mut SignalContext) {
        self.reset();
    }

    fn on_stop(&mut self, _ctx: &mut SignalContext) {
        // 按用户要求不在 on_stop 输出；仅释放当日缓存。
        self.sz_orders.clear();
    }

    fn on_entrust(&mut self, e: &Entrust, ctx: &mut SignalContext) {
        if is_szse(ctx.symbol) {
            // 深市委托流不含撤单：缓存原委托价与原始委托量，供成交流撤单回查。
            // 缓存从日初开始保留（含 09:20 前挂单），这样 09:20 后撤销的早盘订单也能取到价格。
            let is_new_order = matches!(
                e.order_kind,
                EntrustKind::LimitOrder | EntrustKind::MarketOrder | EntrustKind::BestPrice
            );
            if is_new_order && e.volume > 0 {
                self.sz_orders.insert(
                    e.order_number,
                    SzOrder {
                        price: e.price,
                        remaining: e.volume,
                    },
                );
                if in_window(e.data_time) {
                    self.entrust_count += 1;
                }
            }
            return;
        }

        // 沪市：Add 记录计入同窗口委托笔数；Delete 记录自带被撤剩余量与委托价。
        if e.order_kind == EntrustKind::Add && e.volume > 0 && in_window(e.data_time) {
            self.entrust_count += 1;
        }
        if e.is_sse_cancel() && in_window(e.data_time) {
            let amount = e.price * e.volume as f64;
            let is_sell = e.function_code == b'S';
            self.record_cancel(amount, is_sell, e.data_time);
        }
    }

    fn on_transaction(&mut self, t: &Transaction, ctx: &mut SignalContext) {
        // 沪市撤单不在成交流；上交所成交不参与本因子。
        if !is_szse(ctx.symbol) {
            return;
        }

        if t.is_szse_cancel() {
            if let Some((order_id, is_buy)) = t.szse_cancel_order_id() {
                // 撤单行 Price==0，用订单流缓存的原委托价计算撤单金额；
                // 撤单后该订单结束（含部分成交后剩余全部撤销），立即移除缓存。
                let price = self
                    .sz_orders
                    .remove(&order_id)
                    .map(|o| o.price)
                    .unwrap_or(0.0);
                if in_window(t.data_time) {
                    let amount = price * t.volume as f64;
                    self.record_cancel(amount, !is_buy, t.data_time);
                }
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
        if !in_window(tick.data_time) {
            return;
        }
        if tick.last_price <= 0.0 || tick.high_limit <= 0.0 || tick.pre_close <= 0.0 {
            return;
        }

        // 窗口内逐 tick 累计成交额；若快照自带 AccTurnover 则优先使用它。
        if tick.turnover > 0.0 {
            self.turnover_acc += tick.turnover;
        }

        // 每跨过一个 10 秒网格点输出一次当日至今的累计快照（无涨停触发条件）。
        if !self.grid_due(tick.data_time) {
            return;
        }

        let max_1min = self.folded_max_1min();

        let denom_entrust = safe_denom(self.entrust_count as f64);
        let denom_cancel_count = safe_denom(self.cancel_count as f64);
        let turnover = if tick.acc_turnover > 0.0 {
            tick.acc_turnover
        } else {
            self.turnover_acc
        };
        // 量纲：`tick.acc_turnover` 在摄入端（qsg-aggregation market-ingest
        // pipeline.rs:215-216）已按 TURNOVER_YUAN_TO_WAN 从「元」换算成「万元」，
        // 而撤单金额来自订单侧、仍是「元」。分母补回 1e4 才能与分子同单位 ——
        // 否则 cancel_amount_ratio 虚高 10000 倍（实测中位 6010，真实约 0.60）。
        // 沪市/深市走同一处换算，不分市场。
        const TURNOVER_WAN_TO_YUAN: f64 = 10_000.0;
        let denom_turnover = safe_denom(turnover) * TURNOVER_WAN_TO_YUAN;
        let denom_cancel_amount = safe_denom(self.cancel_amount);
        let denom_big_cancel_amount = safe_denom(self.big_cancel_amount);

        let cancel_count_ratio = self.cancel_count as f64 / denom_entrust;
        let big_cancel_count_ratio = self.big_cancel_count as f64 / denom_cancel_count;
        let cancel_amount_ratio = self.cancel_amount / denom_turnover;
        let big_cancel_amount_ratio = self.big_cancel_amount / denom_cancel_amount;
        let sell_cancel_count_ratio = self.sell_cancel_count as f64 / denom_cancel_count;
        let sell_big_cancel_amount_ratio =
            self.sell_big_cancel_amount / denom_big_cancel_amount;
        let max_1min_cancel_amount_ratio = max_1min / denom_cancel_amount;

        // SignalData::scalar 的首个值键固定为 "value"，这里改为业务字段名，保证最终表中
        // 只出现 outputs 声明的 7 个比率列。
        let mut sig = SignalData::scalar(
            self.name(),
            ctx.symbol,
            tick.data_time,
            cancel_count_ratio,
        );
        if let Some(first) = sig.values.first_mut() {
            first.0 = "cancel_count_ratio".to_string();
        }
        let sig = sig
            .with_value("big_cancel_count_ratio", big_cancel_count_ratio)
            .with_value("cancel_amount_ratio", cancel_amount_ratio)
            .with_value("big_cancel_amount_ratio", big_cancel_amount_ratio)
            .with_value("sell_cancel_count_ratio", sell_cancel_count_ratio)
            .with_value(
                "sell_big_cancel_amount_ratio",
                sell_big_cancel_amount_ratio,
            )
            .with_value(
                "max_1min_cancel_amount_ratio",
                max_1min_cancel_amount_ratio,
            );
        ctx.emit(sig);
    }
}

/// 分母保护：所有比率的分母至少为 1。
#[inline]
fn safe_denom(x: f64) -> f64 {
    if x > 1.0 {
        x
    } else {
        1.0
    }
}

/// 北京时间日内秒数（0..86400）。
fn sec_of_day(ts_ns: i64) -> i64 {
    (ts_ns + BEIJING_OFFSET_NS).rem_euclid(NS_PER_DAY) / NS_PER_SEC
}

/// 事件是否落在 [09:20:00, 15:00:00]。
fn in_window(ts_ns: i64) -> bool {
    let sec = sec_of_day(ts_ns);
    sec >= WINDOW_START_SEC && sec <= WINDOW_END_SEC
}

/// 是否为深市证券（symbol 形如 000001.sz）。
fn is_szse(symbol: &str) -> bool {
    // 兼容 factor-cli 内部格式 `sz002081` 与平台/缓存格式 `002081.sz`/`SZ002081`。
    let s = symbol.trim().to_ascii_lowercase();
    s.starts_with("sz") || s.ends_with(".sz")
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

    #[test]
    fn safe_denom_protects_zero_and_one() {
        assert_eq!(safe_denom(0.0), 1.0);
        assert_eq!(safe_denom(1.0), 1.0);
        assert_eq!(safe_denom(1.5), 1.5);
    }

    #[test]
    fn grid_aligned_every_10s_from_0920() {
        // 构造北京日内秒对应的 epoch 纳秒。
        let at = |sec: i64| sec * NS_PER_SEC - BEIJING_OFFSET_NS;
        let start = 9 * 3600 + 20 * 60;
        let mut s = LimitUpCancel::new();
        // 09:19:59 尚未开始
        assert!(!s.grid_due(at(start - 1)));
        // 09:20:00 命中网格 0
        assert!(s.grid_due(at(start)));
        // 同网格内的后续 tick 不重复 emit
        assert!(!s.grid_due(at(start + 3)));
        assert!(!s.grid_due(at(start + 9)));
        // 跨 09:20:10 → 网格 1
        assert!(s.grid_due(at(start + 10)));
        assert!(!s.grid_due(at(start + 15)));
        // 跨 09:20:30 → 网格 3（跨多格只 emit 一次）
        assert!(s.grid_due(at(start + 31)));
        assert!(!s.grid_due(at(start + 39)));
    }

    #[test]
    fn chain_folds_after_gap() {
        let mut s = LimitUpCancel::new();
        s.record_cancel(1000.0, false, 0);
        s.record_cancel(2000.0, false, 30 * NS_PER_SEC);
        // 间隔 30s，续链
        assert!((s.chain_cur - 3000.0).abs() < 1e-9);
        s.record_cancel(500.0, false, 100 * NS_PER_SEC);
        // 间隔 70s，折叠前链
        assert!((s.chain_max - 3000.0).abs() < 1e-9);
        assert!((s.chain_cur - 500.0).abs() < 1e-9);
        let folded = s.folded_max_1min();
        assert!((folded - 3000.0).abs() < 1e-9);
    }

    #[test]
    fn is_szse_accepts_internal_and_suffix_formats() {
        assert!(is_szse("sz002081"));
        assert!(is_szse("SZ002081"));
        assert!(is_szse("002081.sz"));
        assert!(!is_szse("sh600396"));
        assert!(!is_szse("600396.SH"));
    }
}