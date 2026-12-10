//! 涨停封板监控因子组 v2（1 分钟常规采样 + 高危 3 秒高频输出）。
//!
//! 口径说明
//! --------
//! - 同一代码同时订阅 Level2 快照（tick）、逐笔成交（transaction）与逐笔委托（entrust），
//!   三者共用同一状态机；底层逐事件维护全部特征，输出频率由「常规 / 高危」模式决定。
//! - 监控区间：当日首次触板（最新价达到涨停价）起，到首次炸板（最新价跌破涨停价）止；
//!   首次炸板即锁存并停止累计与输出，同时释放订单簿，不再跟踪之后的回封。
//! - 常规模式（emit_mode=0）：每分钟末输出一行，行时间对齐整分钟（09:31:00、…、
//!   11:30:00、13:01:00、…）。bar 左开右闭；13:00 的首个快照用于关闭 11:30 bar。
//! - 高危模式（emit_mode=1）：满足任一触发条件后，每来一条有效快照输出一行 3 秒微观
//!   特征（约 3 秒），直到退出条件满足才切回 1 分钟；高危期间不输出 1 分钟行。
//! - 触发（滚动 60 秒窗口，按快照评估，各类取或；封单类条件要求当前仍封板）：
//!   1) 封单消耗占比突增：drain_to_seal_ratio_60s > th_drain_to_seal 或
//!      active_sell_to_seal_ratio_60s > th_active_sell_to_seal；
//!   2) 买单撤单明显放大：cancel_amt_60s > min_cancel_amt_1m 且（buy_cancel_ratio_60s >
//!      th_buy_cancel_ratio 或 buy_cancel_burst_60s > th_cancel_burst 或
//!      big_buy_cancel_ratio_60s > th_big_buy_cancel_ratio）；
//!   3) 封单明显萎缩：seal_net_change_60s < th_seal_change 或
//!      seal_net_change_accel_60s < th_seal_accel；
//!   4) 买一均单明显下降 avg_bid1_amt_change_60s < th_avg_bid1_change。
//! - 退出：进入高危后至少驻留 min_dwell_secs，且最近 calm_secs 秒内没有新触发才切回 1 分钟。
//! - 买一均单：快照无「买一委托笔数」，用逐笔委托重建涨停价活动买单的笔数与剩余金额，
//!   avg_bid1_amt = 快照买一金额 / 活动买单笔数；属近似（沪市完全成交委托无委托记录）。
//! - 大单口径：单笔买撤金额严格大于 big_cancel_thresh（默认 20 万元）。
//! - 内存控制：当日首次触板后才开始跟踪订单簿，触板前不保存委托；
//!   委托表只保留未完成委托，成交与撤单即删除；单票未完成委托数上限 max_live_orders。
//!   因此触板首行的活动买单笔数只含触板后新增的涨停价委托（近似）。
//! - 涨停价优先取快照 high_limit；缺失时按板块涨跌幅上限由昨收取整到分。
//! - 深市撤单在逐笔成交 Cancel（Price=0）；沪市撤单在逐笔委托 Delete。委托身份：
//!   深市 OrderNumber、沪市 OrderOriNo，按市场分别建键。
//! - 所有行的主值 value = seal_amt（封单金额，元）；高危行额外给出 3 秒微观字段，
//!   常规行额外给出 1 分钟聚合字段，另一组字段留空（NaN）。

use std::collections::{HashMap, VecDeque};
use std::ffi::{c_char, c_void, CStr};

use market_data_types::{
    price::limit_price, Entrust, EntrustKind, SignalData, Tick, TradeKind, Transaction,
};
use signal::{Signal, SignalContext, SignalFactory};

const SIGNAL_NAME: &str = "hx_limit_up_watch_v2";
const NS_PER_SEC: i64 = 1_000_000_000;
const NS_PER_DAY: i64 = 86_400 * NS_PER_SEC;
const BEIJING_OFFSET_NS: i64 = 8 * 3_600 * NS_PER_SEC;
const START_SECS: i64 = 9 * 3_600 + 30 * 60;
const END_SECS: i64 = 14 * 3_600 + 57 * 60;
const MORNING_END_SECS: i64 = 11 * 3_600 + 30 * 60;
const AFTERNOON_START_SECS: i64 = 13 * 3_600;
const TOTAL_SECS: i64 = 237 * 60;
/// 触发窗口、参考价窗口长度（秒）。
const WINDOW_SECS: i64 = 60;

#[derive(Clone, Copy, Default)]
struct BucketSnapshot {
    cancel_amt: f64,
    cancel_z: f64,
    buy_cancel_amt: f64,
    sell_cancel_amt: f64,
    big_buy_cancel_amt: f64,
    big_buy_cancel_ratio: f64,
    active_buy_amt: f64,
    active_sell_amt: f64,
    cancel_to_amt_ratio: f64,
    buy_cancel_ratio: f64,
    net_buy_cancel_ratio: f64,
    active_sell_ratio: f64,
    net_active_flow_3s: f64,
    cum_net_active_flow_6s: f64,
    seal_net_change_3s: f64,
    seal_net_change_accel_3s: f64,
    net_drain_amt_3s: f64,
    drain_to_seal_ratio_3s: f64,
    active_sell_to_seal_ratio_3s: f64,
    time_to_break_est_3s: f64,
    cancel_sell_synergy_3s: f64,
}

impl BucketSnapshot {
    fn nan() -> Self {
        Self {
            cancel_amt: 0.0,
            cancel_z: f64::NAN,
            buy_cancel_amt: 0.0,
            sell_cancel_amt: 0.0,
            big_buy_cancel_amt: 0.0,
            big_buy_cancel_ratio: f64::NAN,
            active_buy_amt: 0.0,
            active_sell_amt: 0.0,
            cancel_to_amt_ratio: f64::NAN,
            buy_cancel_ratio: f64::NAN,
            net_buy_cancel_ratio: f64::NAN,
            active_sell_ratio: f64::NAN,
            net_active_flow_3s: 0.0,
            cum_net_active_flow_6s: f64::NAN,
            seal_net_change_3s: f64::NAN,
            seal_net_change_accel_3s: f64::NAN,
            net_drain_amt_3s: 0.0,
            drain_to_seal_ratio_3s: f64::NAN,
            active_sell_to_seal_ratio_3s: f64::NAN,
            time_to_break_est_3s: 0.0,
            cancel_sell_synergy_3s: f64::NAN,
        }
    }
}

#[derive(Clone, Copy, Default)]
struct RiskMetrics {
    score: f64,
    drain_to_seal_ratio_60s: f64,
    active_sell_to_seal_ratio_60s: f64,
    buy_cancel_burst_60s: f64,
    big_buy_cancel_ratio_60s: f64,
    seal_net_change_60s: f64,
    seal_net_change_accel_60s: f64,
    seal_amt_ma_60s: f64,
    avg_bid1_amt_change_60s: f64,
}

impl RiskMetrics {
    fn nan() -> Self {
        Self {
            score: 0.0,
            drain_to_seal_ratio_60s: f64::NAN,
            active_sell_to_seal_ratio_60s: f64::NAN,
            buy_cancel_burst_60s: f64::NAN,
            big_buy_cancel_ratio_60s: f64::NAN,
            seal_net_change_60s: f64::NAN,
            seal_net_change_accel_60s: f64::NAN,
            seal_amt_ma_60s: f64::NAN,
            avg_bid1_amt_change_60s: f64::NAN,
        }
    }
}

#[derive(Clone, Copy, Default)]
struct FlowEntry {
    tod: i64,
    cancel_amt: f64,
    buy_cancel_amt: f64,
    sell_cancel_amt: f64,
    big_buy_cancel_amt: f64,
    active_buy_amt: f64,
    active_sell_amt: f64,
}

/// 滚动 60 秒触发窗口，维护增量汇总，避免逐快照扫描历史。
#[derive(Clone, Default)]
struct FlowWindow {
    entries: VecDeque<FlowEntry>,
    cancel_amt: f64,
    buy_cancel_amt: f64,
    sell_cancel_amt: f64,
    big_buy_cancel_amt: f64,
    active_buy_amt: f64,
    active_sell_amt: f64,
}

impl FlowWindow {
    fn push(&mut self, entry: FlowEntry, cutoff: i64) {
        self.cancel_amt += entry.cancel_amt;
        self.buy_cancel_amt += entry.buy_cancel_amt;
        self.sell_cancel_amt += entry.sell_cancel_amt;
        self.big_buy_cancel_amt += entry.big_buy_cancel_amt;
        self.active_buy_amt += entry.active_buy_amt;
        self.active_sell_amt += entry.active_sell_amt;
        self.entries.push_back(entry);
        while let Some(front) = self.entries.front() {
            if front.tod <= cutoff {
                let f = *front;
                self.entries.pop_front();
                self.cancel_amt -= f.cancel_amt;
                self.buy_cancel_amt -= f.buy_cancel_amt;
                self.sell_cancel_amt -= f.sell_cancel_amt;
                self.big_buy_cancel_amt -= f.big_buy_cancel_amt;
                self.active_buy_amt -= f.active_buy_amt;
                self.active_sell_amt -= f.active_sell_amt;
            } else {
                break;
            }
        }
    }
}

/// 带 60 秒 / 120 秒滞后参考的滚动均值窗口。
///
/// `cur` 保存最近 60 秒的样本，`lag` 保存 60~120 秒前的样本；
/// `ref60`/`ref120` 分别是「不晚于 now-60 秒 / now-120 秒」的最近样本值。
#[derive(Clone)]
struct AgeWindow {
    cur: VecDeque<(i64, f64)>,
    lag: VecDeque<(i64, f64)>,
    sum: f64,
    n: usize,
    ref60: f64,
    ref120: f64,
}

impl AgeWindow {
    fn new() -> Self {
        Self {
            cur: VecDeque::new(),
            lag: VecDeque::new(),
            sum: 0.0,
            n: 0,
            ref60: f64::NAN,
            ref120: f64::NAN,
        }
    }

    fn push(&mut self, tod: i64, value: f64) {
        while let Some(&(t, v)) = self.cur.front() {
            if t <= tod - WINDOW_SECS {
                self.cur.pop_front();
                self.sum -= v;
                self.n -= 1;
                self.lag.push_back((t, v));
                self.ref60 = v;
            } else {
                break;
            }
        }
        while let Some(&(t, v)) = self.lag.front() {
            if t < tod - 2 * WINDOW_SECS {
                self.lag.pop_front();
                self.ref120 = v;
            } else {
                break;
            }
        }
        if let Some(&(t, v)) = self.lag.front() {
            if t <= tod - 2 * WINDOW_SECS {
                self.ref120 = v;
            }
        }
        self.cur.push_back((tod, value));
        self.sum += value;
        self.n += 1;
    }

    fn mean(&self) -> f64 {
        if self.n > 0 {
            self.sum / self.n as f64
        } else {
            f64::NAN
        }
    }

    fn reset(&mut self) {
        self.cur.clear();
        self.lag.clear();
        self.sum = 0.0;
        self.n = 0;
        self.ref60 = f64::NAN;
        self.ref120 = f64::NAN;
    }
}

impl Default for AgeWindow {
    fn default() -> Self {
        Self::new()
    }
}

#[derive(Clone)]
pub struct LimitUpWatchV2 {
    // 参数
    eps: f64,
    limit_price_tol: f64,
    big_cancel_thresh: f64,
    min_seal_floor: f64,
    ema_span: f64,
    bc_ema_span: f64,
    th_drain_to_seal: f64,
    th_active_sell_to_seal: f64,
    min_cancel_amt_1m: f64,
    th_buy_cancel_ratio: f64,
    th_cancel_burst: f64,
    th_big_buy_cancel_ratio: f64,
    th_seal_change: f64,
    th_seal_accel: f64,
    th_avg_bid1_change: f64,
    exit_ratio: f64,
    min_dwell_secs: i64,
    calm_secs: i64,
    start_secs: i64,
    end_secs: i64,
    /// 单票未完成委托表上限，超过后不再接收新委托，防止极端行情下无界增长。
    max_live_orders: usize,
    // 价格与实时订单簿（首次触板后才跟踪，只保留未完成委托）
    limit: Option<f64>,
    buy_orders: HashMap<u64, (f64, i64)>,
    sell_orders: HashMap<u64, (f64, i64)>,
    limit_buy_count: i64,
    limit_buy_amt: f64,
    // 3 秒桶
    acc_cancel: f64,
    acc_buy_cancel: f64,
    acc_sell_cancel: f64,
    acc_big_buy_cancel: f64,
    acc_active_buy: f64,
    acc_active_sell: f64,
    bucket_cancel_hist: VecDeque<f64>,
    bucket_seal_hist: VecDeque<f64>,
    bucket_net_flow_prev: Option<f64>,
    bucket_seal_change_prev: Option<f64>,
    bucket_drain_ema: Option<f64>,
    last_bucket: BucketSnapshot,
    last_bucket_amt: f64,
    // 分钟 bar
    bar_idx: Option<usize>,
    bar_last_finalized: Option<usize>,
    bar_n: usize,
    bar_amt: f64,
    bar_volume: f64,
    bar_cancel: f64,
    bar_buy_cancel: f64,
    bar_sell_cancel: f64,
    bar_big_buy_cancel: f64,
    bar_active_buy: f64,
    bar_active_sell: f64,
    bar_start_seal: f64,
    bar_prev_change: f64,
    bar_prev_net_flow: f64,
    bar_last_seal: f64,
    bar_last_price: f64,
    bar_last_avg: f64,
    bar_last_ts: i64,
    bar_last_tod: i64,
    bar_last_risk: RiskMetrics,
    // 滚动窗口
    flow_win: FlowWindow,
    seal_win: AgeWindow,
    avg_win: AgeWindow,
    bucket_count: u64,
    bc_ema: Option<f64>,
    // 状态
    touched: bool,
    touch_tod: i64,
    high_risk: bool,
    risk_since_tod: i64,
    last_trigger_tod: i64,
    /// 当日首次炸板已发生：之后不再累计、不再输出，订单簿已释放。
    first_broken: bool,
    finished: bool,
    last_ts: i64,
    last_tod: i64,
    last_price: f64,
    last_seal: f64,
    last_vwap: f64,
    last_avg_bid1: f64,
    last_intra_pos: f64,
    prev_price: Option<f64>,
    prev_high: Option<f64>,
    prev_low: Option<f64>,
    risk: RiskMetrics,
}

impl Default for LimitUpWatchV2 {
    fn default() -> Self {
        Self {
            eps: 1e-6,
            limit_price_tol: 0.005,
            big_cancel_thresh: 2e5,
            min_seal_floor: 1e5,
            ema_span: 3.0,
            bc_ema_span: 20.0,
            th_drain_to_seal: 0.50,
            th_active_sell_to_seal: 0.30,
            min_cancel_amt_1m: 5e5,
            th_buy_cancel_ratio: 0.60,
            th_cancel_burst: 3.0,
            th_big_buy_cancel_ratio: 0.50,
            th_seal_change: -0.20,
            th_seal_accel: -0.10,
            th_avg_bid1_change: -0.30,
            exit_ratio: 0.70,
            min_dwell_secs: 30,
            calm_secs: 60,
            start_secs: START_SECS,
            end_secs: END_SECS,
            max_live_orders: 500_000,
            limit: None,
            buy_orders: HashMap::new(),
            sell_orders: HashMap::new(),
            limit_buy_count: 0,
            limit_buy_amt: 0.0,
            acc_cancel: 0.0,
            acc_buy_cancel: 0.0,
            acc_sell_cancel: 0.0,
            acc_big_buy_cancel: 0.0,
            acc_active_buy: 0.0,
            acc_active_sell: 0.0,
            bucket_cancel_hist: VecDeque::with_capacity(4),
            bucket_seal_hist: VecDeque::with_capacity(2),
            bucket_net_flow_prev: None,
            bucket_seal_change_prev: None,
            bucket_drain_ema: None,
            last_bucket: BucketSnapshot::nan(),
            last_bucket_amt: 0.0,
            bar_idx: None,
            bar_last_finalized: None,
            bar_n: 0,
            bar_amt: 0.0,
            bar_volume: 0.0,
            bar_cancel: 0.0,
            bar_buy_cancel: 0.0,
            bar_sell_cancel: 0.0,
            bar_big_buy_cancel: 0.0,
            bar_active_buy: 0.0,
            bar_active_sell: 0.0,
            bar_start_seal: f64::NAN,
            bar_prev_change: f64::NAN,
            bar_prev_net_flow: f64::NAN,
            bar_last_seal: 0.0,
            bar_last_price: f64::NAN,
            bar_last_avg: f64::NAN,
            bar_last_ts: 0,
            bar_last_tod: 0,
            bar_last_risk: RiskMetrics::nan(),
            flow_win: FlowWindow::default(),
            seal_win: AgeWindow::new(),
            avg_win: AgeWindow::new(),
            bucket_count: 0,
            bc_ema: None,
            touched: false,
            touch_tod: 0,
            high_risk: false,
            risk_since_tod: 0,
            last_trigger_tod: 0,
            first_broken: false,
            finished: false,
            last_ts: 0,
            last_tod: 0,
            last_price: f64::NAN,
            last_seal: 0.0,
            last_vwap: f64::NAN,
            last_avg_bid1: f64::NAN,
            last_intra_pos: f64::NAN,
            prev_price: None,
            prev_high: None,
            prev_low: None,
            risk: RiskMetrics::nan(),
        }
    }
}impl LimitUpWatchV2 {
    fn from_json(json: &str) -> Self {
        let mut s = Self::default();
        let Ok(v) = serde_json::from_str::<serde_json::Value>(json) else {
            return s;
        };
        macro_rules! f {
            ($field:ident, $key:literal) => {
                if let Some(x) = v.get($key).and_then(|x| x.as_f64()) {
                    s.$field = x;
                }
            };
        }
        macro_rules! i {
            ($field:ident, $key:literal) => {
                if let Some(x) = v.get($key).and_then(|x| x.as_i64()) {
                    s.$field = x;
                }
            };
        }
        f!(eps, "eps");
        f!(limit_price_tol, "limit_price_tol");
        f!(big_cancel_thresh, "big_cancel_thresh");
        f!(min_seal_floor, "min_seal_floor");
        f!(ema_span, "ema_span");
        f!(bc_ema_span, "bc_ema_span");
        f!(th_drain_to_seal, "th_drain_to_seal");
        f!(th_active_sell_to_seal, "th_active_sell_to_seal");
        f!(min_cancel_amt_1m, "min_cancel_amt_1m");
        f!(th_buy_cancel_ratio, "th_buy_cancel_ratio");
        f!(th_cancel_burst, "th_cancel_burst");
        f!(th_big_buy_cancel_ratio, "th_big_buy_cancel_ratio");
        f!(th_seal_change, "th_seal_change");
        f!(th_seal_accel, "th_seal_accel");
        f!(th_avg_bid1_change, "th_avg_bid1_change");
        f!(exit_ratio, "exit_ratio");
        i!(min_dwell_secs, "min_dwell_secs");
        i!(calm_secs, "calm_secs");
        i!(start_secs, "start_secs");
        i!(end_secs, "end_secs");
        if let Some(x) = v.get("max_live_orders").and_then(|x| x.as_i64()) {
            if x > 0 {
                s.max_live_orders = x as usize;
            }
        }
        s
    }

    fn reset_day(&mut self) {
        self.limit = None;
        self.buy_orders.clear();
        self.sell_orders.clear();
        self.limit_buy_count = 0;
        self.limit_buy_amt = 0.0;
        self.reset_bucket_acc();
        self.bucket_cancel_hist.clear();
        self.bucket_seal_hist.clear();
        self.bucket_net_flow_prev = None;
        self.bucket_seal_change_prev = None;
        self.bucket_drain_ema = None;
        self.last_bucket = BucketSnapshot::nan();
        self.last_bucket_amt = 0.0;
        self.bar_idx = None;
        self.bar_last_finalized = None;
        self.bar_n = 0;
        self.bar_amt = 0.0;
        self.bar_volume = 0.0;
        self.bar_cancel = 0.0;
        self.bar_buy_cancel = 0.0;
        self.bar_sell_cancel = 0.0;
        self.bar_big_buy_cancel = 0.0;
        self.bar_active_buy = 0.0;
        self.bar_active_sell = 0.0;
        self.bar_start_seal = f64::NAN;
        self.bar_prev_change = f64::NAN;
        self.bar_prev_net_flow = f64::NAN;
        self.bar_last_seal = 0.0;
        self.bar_last_price = f64::NAN;
        self.bar_last_avg = f64::NAN;
        self.bar_last_ts = 0;
        self.bar_last_tod = 0;
        self.bar_last_risk = RiskMetrics::nan();
        self.flow_win = FlowWindow::default();
        self.seal_win.reset();
        self.avg_win.reset();
        self.bucket_count = 0;
        self.bc_ema = None;
        self.touched = false;
        self.touch_tod = 0;
        self.high_risk = false;
        self.risk_since_tod = 0;
        self.last_trigger_tod = 0;
        self.first_broken = false;
        self.finished = false;
        self.last_ts = 0;
        self.last_tod = 0;
        self.last_price = f64::NAN;
        self.last_seal = 0.0;
        self.last_vwap = f64::NAN;
        self.last_avg_bid1 = f64::NAN;
        self.last_intra_pos = f64::NAN;
        self.prev_price = None;
        self.prev_high = None;
        self.prev_low = None;
        self.risk = RiskMetrics::nan();
    }

    fn reset_bucket_acc(&mut self) {
        self.acc_cancel = 0.0;
        self.acc_buy_cancel = 0.0;
        self.acc_sell_cancel = 0.0;
        self.acc_big_buy_cancel = 0.0;
        self.acc_active_buy = 0.0;
        self.acc_active_sell = 0.0;
    }

    fn in_session(&self, tod: i64) -> bool {
        tod >= self.start_secs && tod <= self.end_secs
    }

    fn limit_price(&self, tick: &Tick) -> f64 {
        if tick.high_limit.is_finite() && tick.high_limit > 0.0 {
            return tick.high_limit;
        }
        let rate_bps = board_limit_rate_bps(&tick.symbol);
        let cents = limit_price(tick.pre_close as f32, rate_bps);
        cents as f64 / 100.0
    }

    fn ensure_limit(&mut self, tick: &Tick) {
        if self.limit.is_some() {
            return;
        }
        let limit = self.limit_price(tick);
        if limit.is_finite() && limit > 0.0 {
            self.limit = Some(limit);
            self.rebuild_limit_agg();
        }
    }

    /// 跨日时清理上一天的订单簿，避免委托表跨日累积。
    fn maybe_reset_day(&mut self, ts: i64) {
        if self.last_ts > 0 && day_start_ns(ts) != day_start_ns(self.last_ts) {
            self.reset_day();
        }
    }

    fn book_full(&self) -> bool {
        self.buy_orders.len() + self.sell_orders.len() >= self.max_live_orders
    }

    /// 首次炸板后不再需要订单簿，立即释放，避免占用内存。
    fn release_book(&mut self) {
        self.buy_orders.clear();
        self.sell_orders.clear();
        self.limit_buy_count = 0;
        self.limit_buy_amt = 0.0;
    }

    /// 涨停价首次可用时，把此前已到达的买单补入活动买单聚合。
    fn rebuild_limit_agg(&mut self) {
        let Some(limit) = self.limit else {
            return;
        };
        self.limit_buy_count = 0;
        self.limit_buy_amt = 0.0;
        for (price, remaining) in self.buy_orders.values() {
            if *remaining > 0 && *price >= limit - self.limit_price_tol {
                self.limit_buy_count += 1;
                self.limit_buy_amt += *price * *remaining as f64;
            }
        }
    }

    fn is_limit_buy(&self, price: f64) -> bool {
        match self.limit {
            Some(limit) => price >= limit - self.limit_price_tol,
            None => false,
        }
    }

    fn add_buy_order(&mut self, id: u64, price: f64, volume: i64) {
        if id == 0 || !(price > 0.0) || volume <= 0 || self.book_full() {
            return;
        }
        self.buy_orders.insert(id, (price, volume));
        if self.is_limit_buy(price) {
            self.limit_buy_count += 1;
            self.limit_buy_amt += price * volume as f64;
        }
    }

    fn add_sell_order(&mut self, id: u64, price: f64, volume: i64) {
        if id == 0 || !(price > 0.0) || volume <= 0 || self.book_full() {
            return;
        }
        self.sell_orders.insert(id, (price, volume));
    }

    fn reduce_buy_order(&mut self, id: u64, volume: i64) {
        if volume <= 0 {
            return;
        }
        let limit = self.limit;
        let mut remove = false;
        let mut delta_amt = 0.0;
        let mut at_limit = false;
        if let Some((price, remaining)) = self.buy_orders.get_mut(&id) {
            let dec = volume.min(*remaining);
            at_limit = match limit {
                Some(l) => *price >= l - self.limit_price_tol,
                None => false,
            };
            if at_limit {
                delta_amt = *price * dec as f64;
            }
            *remaining -= dec;
            remove = *remaining <= 0;
        }
        if at_limit {
            self.limit_buy_amt = (self.limit_buy_amt - delta_amt).max(0.0);
        }
        if remove {
            self.buy_orders.remove(&id);
            if at_limit {
                self.limit_buy_count = (self.limit_buy_count - 1).max(0);
            }
        }
    }

    fn remove_buy_order(&mut self, id: u64, volume: i64) {
        if let Some((price, remaining)) = self.buy_orders.remove(&id) {
            let canceled = if volume > 0 { volume.min(remaining) } else { remaining };
            if canceled > 0 && self.is_limit_buy(price) {
                self.limit_buy_amt = (self.limit_buy_amt - price * canceled as f64).max(0.0);
                self.limit_buy_count = (self.limit_buy_count - 1).max(0);
            }
        }
    }

    fn reduce_sell_order(&mut self, id: u64, volume: i64) {
        if volume <= 0 {
            return;
        }
        let mut remove = false;
        if let Some((_, remaining)) = self.sell_orders.get_mut(&id) {
            *remaining -= volume.min(*remaining);
            remove = *remaining <= 0;
        }
        if remove {
            self.sell_orders.remove(&id);
        }
    }

    fn remove_sell_order(&mut self, id: u64) {
        self.sell_orders.remove(&id);
    }

    fn add_cancel(&mut self, amt: f64, is_buy: bool) {
        self.acc_cancel += amt;
        if is_buy {
            self.acc_buy_cancel += amt;
            if amt > self.big_cancel_thresh {
                self.acc_big_buy_cancel += amt;
            }
        } else {
            self.acc_sell_cancel += amt;
        }
    }

    /// 结算当前 3 秒桶并复位累加器。
    fn close_bucket(&mut self, amt: f64, seal: f64) -> BucketSnapshot {
        let cancel_amt = self.acc_cancel;
        let buy_cancel_amt = self.acc_buy_cancel;
        let sell_cancel_amt = self.acc_sell_cancel;
        let big_buy_cancel_amt = self.acc_big_buy_cancel;
        let active_buy_amt = self.acc_active_buy;
        let active_sell_amt = self.acc_active_sell;

        if self.bucket_cancel_hist.len() == 4 {
            self.bucket_cancel_hist.pop_front();
        }
        self.bucket_cancel_hist.push_back(cancel_amt);
        let cancel_z = if self.bucket_cancel_hist.len() == 4 {
            let n = self.bucket_cancel_hist.len() as f64;
            let mean = self.bucket_cancel_hist.iter().sum::<f64>() / n;
            let var = self
                .bucket_cancel_hist
                .iter()
                .map(|x| (x - mean) * (x - mean))
                .sum::<f64>()
                / n;
            (cancel_amt - mean) / (var.sqrt() + self.eps)
        } else {
            f64::NAN
        };

        let big_buy_cancel_ratio = if buy_cancel_amt > self.eps {
            big_buy_cancel_amt / (buy_cancel_amt + self.eps)
        } else {
            f64::NAN
        };
        let cancel_to_amt_ratio = ratio_to_amt(cancel_amt, amt);
        let (buy_cancel_ratio, net_buy_cancel_ratio) = if cancel_amt > 1e4 {
            (
                buy_cancel_amt / (cancel_amt + self.eps),
                (buy_cancel_amt - sell_cancel_amt) / (cancel_amt + self.eps),
            )
        } else {
            (0.0, 0.0)
        };
        let active_sell_ratio = ratio_to_amt(active_sell_amt, amt);
        let net_active_flow_3s = active_buy_amt - active_sell_amt;
        let cum_net_active_flow_6s = self.bucket_net_flow_prev.unwrap_or(0.0) + net_active_flow_3s;
        self.bucket_net_flow_prev = Some(net_active_flow_3s);

        let seal_prev = self.bucket_seal_hist.back().copied();
        let seal_net_change_3s = match seal_prev {
            Some(p) => (seal - p) / (p.max(self.min_seal_floor) + self.eps),
            None => f64::NAN,
        };
        let seal_net_change_accel_3s = match self.bucket_seal_change_prev {
            Some(p) => seal_net_change_3s - p,
            None => f64::NAN,
        };
        self.bucket_seal_change_prev = Some(seal_net_change_3s);
        if self.bucket_seal_hist.len() == 2 {
            self.bucket_seal_hist.pop_front();
        }
        self.bucket_seal_hist.push_back(seal);
        let seal_mean = self.bucket_seal_hist.iter().sum::<f64>()
            / self.bucket_seal_hist.len().max(1) as f64;
        let seal_ref = seal_mean.max(self.min_seal_floor);

        let net_drain_amt_3s = active_sell_amt + buy_cancel_amt;
        let drain_to_seal_ratio_3s = net_drain_amt_3s / (seal_ref + self.eps);
        let active_sell_to_seal_ratio_3s = active_sell_amt / (seal_ref + self.eps);
        let alpha = 2.0 / (self.ema_span + 1.0);
        let drain_ema = alpha * net_drain_amt_3s + (1.0 - alpha) * self.bucket_drain_ema.unwrap_or(0.0);
        self.bucket_drain_ema = Some(drain_ema);
        let time_to_break_est_3s = if drain_ema > self.eps {
            3.0 * seal / (drain_ema + self.eps)
        } else {
            f64::NAN
        };
        let cancel_sell_synergy_3s = net_buy_cancel_ratio * active_sell_ratio;

        self.reset_bucket_acc();

        BucketSnapshot {
            cancel_amt,
            cancel_z,
            buy_cancel_amt,
            sell_cancel_amt,
            big_buy_cancel_amt,
            big_buy_cancel_ratio,
            active_buy_amt,
            active_sell_amt,
            cancel_to_amt_ratio,
            buy_cancel_ratio,
            net_buy_cancel_ratio,
            active_sell_ratio,
            net_active_flow_3s,
            cum_net_active_flow_6s,
            seal_net_change_3s,
            seal_net_change_accel_3s,
            net_drain_amt_3s,
            drain_to_seal_ratio_3s,
            active_sell_to_seal_ratio_3s,
            time_to_break_est_3s,
            cancel_sell_synergy_3s,
        }
    }/// 滚动 60 秒触发评估 + 高危状态切换。
    fn evaluate_risk(&mut self, tod: i64, seal: f64, avg_bid1: f64) {
        let b = self.last_bucket;
        let entry = FlowEntry {
            tod,
            cancel_amt: b.cancel_amt,
            buy_cancel_amt: b.buy_cancel_amt,
            sell_cancel_amt: b.sell_cancel_amt,
            big_buy_cancel_amt: b.big_buy_cancel_amt,
            active_buy_amt: b.active_buy_amt,
            active_sell_amt: b.active_sell_amt,
        };
        self.flow_win.push(entry, tod - WINDOW_SECS);
        self.seal_win.push(tod, seal);
        if avg_bid1.is_finite() && avg_bid1 > 0.0 {
            self.avg_win.push(tod, avg_bid1);
        }

        let seal_ma = self.seal_win.mean();
        let seal_ref = if seal_ma.is_finite() {
            seal_ma.max(self.min_seal_floor)
        } else {
            self.min_seal_floor
        };
        let cancel_60 = self.flow_win.cancel_amt;
        let buy_cancel_60 = self.flow_win.buy_cancel_amt;
        let active_sell_60 = self.flow_win.active_sell_amt;
        let net_drain_60 = active_sell_60 + buy_cancel_60;
        let drain_ratio = net_drain_60 / (seal_ref + self.eps);
        let active_sell_ratio = active_sell_60 / (seal_ref + self.eps);
        let buy_ratio = if cancel_60 > 1e4 {
            buy_cancel_60 / (cancel_60 + self.eps)
        } else {
            0.0
        };
        let big_ratio = if buy_cancel_60 > self.eps {
            self.flow_win.big_buy_cancel_amt / (buy_cancel_60 + self.eps)
        } else {
            f64::NAN
        };
        let baseline = self.bc_ema.unwrap_or(0.0) * (WINDOW_SECS as f64 / 3.0);
        let burst = buy_cancel_60 / baseline.max(5e4);

        let ref60 = self.seal_win.ref60;
        let ref120 = self.seal_win.ref120;
        let change60 = if ref60.is_finite() && ref60 > self.eps {
            (seal - ref60) / (ref60.max(self.min_seal_floor) + self.eps)
        } else {
            f64::NAN
        };
        let change60_ago = if ref60.is_finite() && ref60 > self.eps && ref120.is_finite() && ref120 > self.eps {
            (ref60 - ref120) / (ref120.max(self.min_seal_floor) + self.eps)
        } else {
            f64::NAN
        };
        let accel60 = if change60.is_finite() && change60_ago.is_finite() {
            change60 - change60_ago
        } else {
            f64::NAN
        };
        let avg_ref = self.avg_win.ref60;
        let avg_change = if avg_bid1.is_finite() && avg_bid1 > 0.0 && avg_ref.is_finite() && avg_ref > 0.0 {
            avg_bid1 / avg_ref - 1.0
        } else {
            f64::NAN
        };

        // 封单类条件只在当前仍封板时成立：炸板后封单为 0，分母退化到下限，
        // 会把任意主动卖放大成“封单消耗”，导致高危状态被长期锁死。
        let sealed = seal > self.eps;
        let t_drain = sealed
            && (drain_ratio > self.th_drain_to_seal
                || active_sell_ratio > self.th_active_sell_to_seal);
        let t_cancel = cancel_60 > self.min_cancel_amt_1m
            && (buy_ratio > self.th_buy_cancel_ratio
                || burst > self.th_cancel_burst
                || big_ratio > self.th_big_buy_cancel_ratio);
        let t_seal = sealed
            && (change60 < self.th_seal_change || accel60 < self.th_seal_accel);
        let t_price = avg_change < self.th_avg_bid1_change;
        let score = t_drain as u8 + t_cancel as u8 + t_seal as u8 + t_price as u8;

        let score_f = score as f64;
        if !self.high_risk {
            if score > 0 {
                self.high_risk = true;
                self.risk_since_tod = tod;
                self.last_trigger_tod = tod;
            }
        } else {
            if score > 0 {
                self.last_trigger_tod = tod;
            }
            let dwell = tod - self.risk_since_tod >= self.min_dwell_secs;
            let calm = tod - self.last_trigger_tod >= self.calm_secs;
            if dwell && calm {
                self.high_risk = false;
            }
        }

        self.risk = RiskMetrics {
            score: score_f,
            drain_to_seal_ratio_60s: drain_ratio,
            active_sell_to_seal_ratio_60s: active_sell_ratio,
            buy_cancel_burst_60s: burst,
            big_buy_cancel_ratio_60s: big_ratio,
            seal_net_change_60s: change60,
            seal_net_change_accel_60s: accel60,
            seal_amt_ma_60s: if seal_ma.is_finite() { seal_ma } else { f64::NAN },
            avg_bid1_amt_change_60s: avg_change,
        };

        let alpha = 2.0 / (self.bc_ema_span + 1.0);
        let prev = self.bc_ema.unwrap_or(b.buy_cancel_amt);
        self.bc_ema = Some(alpha * b.buy_cancel_amt + (1.0 - alpha) * prev);
        self.bucket_count += 1;
    }

    fn add_to_bar(&mut self, amt: f64, volume: i64, bucket: &BucketSnapshot, seal: f64) {
        self.bar_amt += amt;
        self.bar_volume += volume as f64;
        self.bar_cancel += bucket.cancel_amt;
        self.bar_buy_cancel += bucket.buy_cancel_amt;
        self.bar_sell_cancel += bucket.sell_cancel_amt;
        self.bar_big_buy_cancel += bucket.big_buy_cancel_amt;
        self.bar_active_buy += bucket.active_buy_amt;
        self.bar_active_sell += bucket.active_sell_amt;
        self.bar_n += 1;
        self.bar_last_seal = seal;
        self.bar_last_price = self.last_price;
        self.bar_last_avg = self.last_avg_bid1;
        self.bar_last_ts = self.last_ts;
        self.bar_last_tod = self.last_tod;
        self.bar_last_risk = self.risk;
    }

    fn begin_bar(&mut self, idx: usize, start_seal: f64, gap: bool) {
        if gap {
            self.bar_prev_change = f64::NAN;
            self.bar_prev_net_flow = f64::NAN;
        }
        self.bar_idx = Some(idx);
        self.bar_n = 0;
        self.bar_amt = 0.0;
        self.bar_volume = 0.0;
        self.bar_cancel = 0.0;
        self.bar_buy_cancel = 0.0;
        self.bar_sell_cancel = 0.0;
        self.bar_big_buy_cancel = 0.0;
        self.bar_active_buy = 0.0;
        self.bar_active_sell = 0.0;
        self.bar_start_seal = start_seal;
        self.bar_last_seal = start_seal;
        self.bar_last_price = f64::NAN;
        self.bar_last_avg = f64::NAN;
        self.bar_last_ts = 0;
        self.bar_last_tod = 0;
        self.bar_last_risk = RiskMetrics::nan();
    }

    /// 结束当前分钟 bar：必要时输出 1 分钟行，然后复位累加器。
    fn finalize_bar(&mut self, ctx: &mut SignalContext, idx: usize) {
        let seal = self.bar_last_seal;
        let amt = self.bar_amt;
        let cancel = self.bar_cancel;
        let buy_cancel = self.bar_buy_cancel;
        let sell_cancel = self.bar_sell_cancel;
        let big_buy_cancel = self.bar_big_buy_cancel;
        let active_buy = self.bar_active_buy;
        let active_sell = self.bar_active_sell;
        let net_flow = active_buy - active_sell;
        let cum2 = if self.bar_prev_net_flow.is_finite() {
            self.bar_prev_net_flow + net_flow
        } else {
            f64::NAN
        };
        let seal_ref = seal.max(self.min_seal_floor);
        let big_ratio = if buy_cancel > self.eps {
            big_buy_cancel / (buy_cancel + self.eps)
        } else {
            f64::NAN
        };
        let (buy_ratio, net_buy_ratio) = if cancel > 1e4 {
            (buy_cancel / (cancel + self.eps), (buy_cancel - sell_cancel) / (cancel + self.eps))
        } else {
            (0.0, 0.0)
        };
        let change = if self.bar_start_seal.is_finite()
            && self.bar_start_seal > self.eps
            && seal >= 0.0
        {
            (seal - self.bar_start_seal) / (self.bar_start_seal.max(self.min_seal_floor) + self.eps)
        } else {
            f64::NAN
        };
        let accel = if change.is_finite() && self.bar_prev_change.is_finite() {
            change - self.bar_prev_change
        } else {
            f64::NAN
        };
        let net_drain = active_sell + buy_cancel;
        let drain_ratio = net_drain / (seal_ref + self.eps);
        let active_sell_ratio = active_sell / (seal_ref + self.eps);
        let time_to_break = if net_drain > self.eps {
            60.0 * seal / (net_drain + self.eps)
        } else {
            f64::NAN
        };

        if self.bar_n >= 2 && !self.high_risk {
            let mut row = Row::nan();
            row.emit_mode = 0.0;
            row.high_risk = 0.0;
            row.seal_amt = seal;
            row.price_gap_bps = gap_bps(self.limit, self.bar_last_price);
            row.vwap_to_limit_bps = if self.bar_volume > 0.0 && self.limit.unwrap_or(0.0) > 0.0 {
                (self.limit.unwrap() - amt / self.bar_volume) / self.limit.unwrap() * 1e4
            } else {
                f64::NAN
            };
            row.secs_to_close = (TOTAL_SECS - secs_since_open(self.bar_last_tod)) as f64;
            row.secs_since_touch = (self.bar_last_tod - self.touch_tod) as f64;
            row.avg_bid1_amt = self.bar_last_avg;
            row.avg_bid1_amt_change_60s = self.bar_last_risk.avg_bid1_amt_change_60s;
            row.seal_amt_ma_60s = self.bar_last_risk.seal_amt_ma_60s;
            row.amt_1m = amt;
            row.cancel_amt_1m = cancel;
            row.buy_cancel_amt_1m = buy_cancel;
            row.sell_cancel_amt_1m = sell_cancel;
            row.big_buy_cancel_amt_1m = big_buy_cancel;
            row.big_buy_cancel_ratio_1m = big_ratio;
            row.active_buy_amt_1m = active_buy;
            row.active_sell_amt_1m = active_sell;
            row.cancel_to_amt_ratio_1m = ratio_to_amt(cancel, amt);
            row.buy_cancel_ratio_1m = buy_ratio;
            row.net_buy_cancel_ratio_1m = net_buy_ratio;
            row.active_sell_ratio_1m = ratio_to_amt(active_sell, amt);
            row.net_active_flow_1m = net_flow;
            row.cum_net_active_flow_2m = cum2;
            row.seal_net_change_1m = change;
            row.seal_net_change_accel_1m = accel;
            row.net_drain_amt_1m = net_drain;
            row.drain_to_seal_ratio_1m = drain_ratio;
            row.active_sell_to_seal_ratio_1m = active_sell_ratio;
            row.time_to_break_est_1m = time_to_break;
            row.fill_risk(&self.bar_last_risk);
            let ts = bar_ts_ns(self.bar_last_ts, idx);
            emit_row(ctx, ts, &row);
        }

        self.bar_prev_change = change;
        self.bar_prev_net_flow = net_flow;
        self.bar_last_finalized = Some(idx);
        self.bar_idx = None;
        self.bar_start_seal = seal;
        self.bar_last_seal = seal;
        self.bar_n = 0;
        self.bar_amt = 0.0;
        self.bar_volume = 0.0;
        self.bar_cancel = 0.0;
        self.bar_buy_cancel = 0.0;
        self.bar_sell_cancel = 0.0;
        self.bar_big_buy_cancel = 0.0;
        self.bar_active_buy = 0.0;
        self.bar_active_sell = 0.0;
    }

    fn emit_3s(&self, ctx: &mut SignalContext, ts: i64) {
        let b = self.last_bucket;
        let mut row = Row::nan();
        row.emit_mode = 1.0;
        row.high_risk = 1.0;
        row.seal_amt = self.last_seal;
        row.price_gap_bps = gap_bps(self.limit, self.last_price);
        row.vwap_to_limit_bps = if self.limit.unwrap_or(0.0) > 0.0 && self.last_vwap.is_finite() {
            (self.limit.unwrap() - self.last_vwap) / self.limit.unwrap() * 1e4
        } else {
            f64::NAN
        };
        row.secs_to_close = (TOTAL_SECS - secs_since_open(self.last_tod)) as f64;
        row.secs_since_touch = (self.last_tod - self.touch_tod) as f64;
        row.avg_bid1_amt = self.last_avg_bid1;
        row.avg_bid1_amt_change_60s = self.risk.avg_bid1_amt_change_60s;
        row.seal_amt_ma_60s = self.risk.seal_amt_ma_60s;
        row.amt_3s = self.last_bucket_amt;
        row.cancel_amt_3s = b.cancel_amt;
        row.cancel_z_12s = b.cancel_z;
        row.buy_cancel_amt_3s = b.buy_cancel_amt;
        row.sell_cancel_amt_3s = b.sell_cancel_amt;
        row.big_buy_cancel_ratio_3s = b.big_buy_cancel_ratio;
        row.active_buy_amt_3s = b.active_buy_amt;
        row.active_sell_amt_3s = b.active_sell_amt;
        row.cancel_to_amt_ratio_3s = b.cancel_to_amt_ratio;
        row.buy_cancel_ratio_3s = b.buy_cancel_ratio;
        row.net_buy_cancel_ratio_3s = b.net_buy_cancel_ratio;
        row.active_sell_ratio_3s = b.active_sell_ratio;
        row.net_active_flow_3s = b.net_active_flow_3s;
        row.cum_net_active_flow_6s = b.cum_net_active_flow_6s;
        row.seal_net_change_3s = b.seal_net_change_3s;
        row.seal_net_change_accel_3s = b.seal_net_change_accel_3s;
        row.net_drain_amt_3s = b.net_drain_amt_3s;
        row.drain_to_seal_ratio_3s = b.drain_to_seal_ratio_3s;
        row.active_sell_to_seal_ratio_3s = b.active_sell_to_seal_ratio_3s;
        row.time_to_break_est_3s = b.time_to_break_est_3s;
        row.cancel_sell_synergy_3s = b.cancel_sell_synergy_3s;
        row.intra_bar_pos_3s = self.last_intra_pos;
        row.fill_risk(&self.risk);
        emit_row(ctx, ts, &row);
    }
}fn tod_secs(ts: i64) -> i64 {
    (ts + BEIJING_OFFSET_NS).rem_euclid(NS_PER_DAY) / NS_PER_SEC
}

fn day_start_ns(ts: i64) -> i64 {
    (ts + BEIJING_OFFSET_NS).div_euclid(NS_PER_DAY) * NS_PER_DAY - BEIJING_OFFSET_NS
}

fn secs_since_open(tod: i64) -> i64 {
    if tod < START_SECS {
        0
    } else if tod < MORNING_END_SECS {
        tod - START_SECS
    } else if tod < AFTERNOON_START_SECS {
        7200
    } else if tod <= END_SECS {
        7200 + (tod - AFTERNOON_START_SECS)
    } else {
        TOTAL_SECS
    }
}

fn bar_index(tod: i64) -> usize {
    if tod < MORNING_END_SECS {
        (((tod - START_SECS + 59) / 60).max(1) as usize).min(120)
    } else if tod < AFTERNOON_START_SECS {
        120
    } else {
        (120 + ((tod - AFTERNOON_START_SECS + 59) / 60).max(0) as usize).min(237)
    }
}

fn bar_boundary_secs(idx: usize) -> i64 {
    if idx <= 120 {
        START_SECS + idx as i64 * 60
    } else {
        AFTERNOON_START_SECS + (idx as i64 - 120) * 60
    }
}

fn bar_ts_ns(ts: i64, idx: usize) -> i64 {
    day_start_ns(ts) + bar_boundary_secs(idx) * NS_PER_SEC
}

fn gap_bps(limit: Option<f64>, price: f64) -> f64 {
    match limit {
        Some(l) if l.is_finite() && l > 0.0 && price.is_finite() => (l - price) / l * 1e4,
        _ => f64::NAN,
    }
}

/// 以区间成交额为分母的比率：成交额为 0 而分子非 0 时返回 NaN，
/// 避免除 eps 后产生无意义的极大值。
fn ratio_to_amt(num: f64, amt: f64) -> f64 {
    if amt > 1e-6 {
        num / amt
    } else if num > 1e-6 {
        f64::NAN
    } else {
        0.0
    }
}

/// 按证券代码判断涨停幅度：创业板/科创板 20%，北交所 30%，其余主板 10%。
fn board_limit_rate_bps(symbol: &str) -> i64 {
    let code: String = symbol.chars().filter(|c| c.is_ascii_digit()).collect();
    if code.starts_with("300")
        || code.starts_with("301")
        || code.starts_with("688")
        || code.starts_with("689")
    {
        120
    } else if code.starts_with('4') || code.starts_with('8') || code.starts_with("92") {
        130
    } else {
        110
    }
}

#[derive(Clone, Copy)]
struct Row {
    emit_mode: f64,
    high_risk: f64,
    seal_amt: f64,
    price_gap_bps: f64,
    vwap_to_limit_bps: f64,
    secs_to_close: f64,
    secs_since_touch: f64,
    avg_bid1_amt: f64,
    avg_bid1_amt_change_60s: f64,
    seal_amt_ma_60s: f64,
    amt_1m: f64,
    cancel_amt_1m: f64,
    buy_cancel_amt_1m: f64,
    sell_cancel_amt_1m: f64,
    big_buy_cancel_amt_1m: f64,
    big_buy_cancel_ratio_1m: f64,
    active_buy_amt_1m: f64,
    active_sell_amt_1m: f64,
    cancel_to_amt_ratio_1m: f64,
    buy_cancel_ratio_1m: f64,
    net_buy_cancel_ratio_1m: f64,
    active_sell_ratio_1m: f64,
    net_active_flow_1m: f64,
    cum_net_active_flow_2m: f64,
    seal_net_change_1m: f64,
    seal_net_change_accel_1m: f64,
    net_drain_amt_1m: f64,
    drain_to_seal_ratio_1m: f64,
    active_sell_to_seal_ratio_1m: f64,
    time_to_break_est_1m: f64,
    amt_3s: f64,
    cancel_amt_3s: f64,
    cancel_z_12s: f64,
    buy_cancel_amt_3s: f64,
    sell_cancel_amt_3s: f64,
    big_buy_cancel_ratio_3s: f64,
    active_buy_amt_3s: f64,
    active_sell_amt_3s: f64,
    cancel_to_amt_ratio_3s: f64,
    buy_cancel_ratio_3s: f64,
    net_buy_cancel_ratio_3s: f64,
    active_sell_ratio_3s: f64,
    net_active_flow_3s: f64,
    cum_net_active_flow_6s: f64,
    seal_net_change_3s: f64,
    seal_net_change_accel_3s: f64,
    net_drain_amt_3s: f64,
    drain_to_seal_ratio_3s: f64,
    active_sell_to_seal_ratio_3s: f64,
    time_to_break_est_3s: f64,
    cancel_sell_synergy_3s: f64,
    intra_bar_pos_3s: f64,
    risk_score: f64,
    drain_to_seal_ratio_60s: f64,
    active_sell_to_seal_ratio_60s: f64,
    buy_cancel_burst_60s: f64,
    big_buy_cancel_ratio_60s: f64,
    seal_net_change_60s: f64,
    seal_net_change_accel_60s: f64,
}

impl Row {
    fn nan() -> Self {
        Self {
            emit_mode: f64::NAN,
            high_risk: f64::NAN,
            seal_amt: f64::NAN,
            price_gap_bps: f64::NAN,
            vwap_to_limit_bps: f64::NAN,
            secs_to_close: f64::NAN,
            secs_since_touch: f64::NAN,
            avg_bid1_amt: f64::NAN,
            avg_bid1_amt_change_60s: f64::NAN,
            seal_amt_ma_60s: f64::NAN,
            amt_1m: f64::NAN,
            cancel_amt_1m: f64::NAN,
            buy_cancel_amt_1m: f64::NAN,
            sell_cancel_amt_1m: f64::NAN,
            big_buy_cancel_amt_1m: f64::NAN,
            big_buy_cancel_ratio_1m: f64::NAN,
            active_buy_amt_1m: f64::NAN,
            active_sell_amt_1m: f64::NAN,
            cancel_to_amt_ratio_1m: f64::NAN,
            buy_cancel_ratio_1m: f64::NAN,
            net_buy_cancel_ratio_1m: f64::NAN,
            active_sell_ratio_1m: f64::NAN,
            net_active_flow_1m: f64::NAN,
            cum_net_active_flow_2m: f64::NAN,
            seal_net_change_1m: f64::NAN,
            seal_net_change_accel_1m: f64::NAN,
            net_drain_amt_1m: f64::NAN,
            drain_to_seal_ratio_1m: f64::NAN,
            active_sell_to_seal_ratio_1m: f64::NAN,
            time_to_break_est_1m: f64::NAN,
            amt_3s: f64::NAN,
            cancel_amt_3s: f64::NAN,
            cancel_z_12s: f64::NAN,
            buy_cancel_amt_3s: f64::NAN,
            sell_cancel_amt_3s: f64::NAN,
            big_buy_cancel_ratio_3s: f64::NAN,
            active_buy_amt_3s: f64::NAN,
            active_sell_amt_3s: f64::NAN,
            cancel_to_amt_ratio_3s: f64::NAN,
            buy_cancel_ratio_3s: f64::NAN,
            net_buy_cancel_ratio_3s: f64::NAN,
            active_sell_ratio_3s: f64::NAN,
            net_active_flow_3s: f64::NAN,
            cum_net_active_flow_6s: f64::NAN,
            seal_net_change_3s: f64::NAN,
            seal_net_change_accel_3s: f64::NAN,
            net_drain_amt_3s: f64::NAN,
            drain_to_seal_ratio_3s: f64::NAN,
            active_sell_to_seal_ratio_3s: f64::NAN,
            time_to_break_est_3s: f64::NAN,
            cancel_sell_synergy_3s: f64::NAN,
            intra_bar_pos_3s: f64::NAN,
            risk_score: f64::NAN,
            drain_to_seal_ratio_60s: f64::NAN,
            active_sell_to_seal_ratio_60s: f64::NAN,
            buy_cancel_burst_60s: f64::NAN,
            big_buy_cancel_ratio_60s: f64::NAN,
            seal_net_change_60s: f64::NAN,
            seal_net_change_accel_60s: f64::NAN,
        }
    }

    fn fill_risk(&mut self, r: &RiskMetrics) {
        self.risk_score = r.score;
        self.drain_to_seal_ratio_60s = r.drain_to_seal_ratio_60s;
        self.active_sell_to_seal_ratio_60s = r.active_sell_to_seal_ratio_60s;
        self.buy_cancel_burst_60s = r.buy_cancel_burst_60s;
        self.big_buy_cancel_ratio_60s = r.big_buy_cancel_ratio_60s;
        self.seal_net_change_60s = r.seal_net_change_60s;
        self.seal_net_change_accel_60s = r.seal_net_change_accel_60s;
    }
}

fn emit_row(ctx: &mut SignalContext, ts: i64, r: &Row) {
    let data = SignalData::scalar(SIGNAL_NAME, ctx.symbol, ts, r.seal_amt);
    // 主值 value 已承载 seal_amt，此处不再重复写同名派生字段。
    let values: [(&str, f64); 58] = [
        ("emit_mode", r.emit_mode),
        ("high_risk", r.high_risk),
        ("price_gap_bps", r.price_gap_bps),
        ("vwap_to_limit_bps", r.vwap_to_limit_bps),
        ("secs_to_close", r.secs_to_close),
        ("secs_since_touch", r.secs_since_touch),
        ("avg_bid1_amt", r.avg_bid1_amt),
        ("avg_bid1_amt_change_60s", r.avg_bid1_amt_change_60s),
        ("seal_amt_ma_60s", r.seal_amt_ma_60s),
        ("amt_1m", r.amt_1m),
        ("cancel_amt_1m", r.cancel_amt_1m),
        ("buy_cancel_amt_1m", r.buy_cancel_amt_1m),
        ("sell_cancel_amt_1m", r.sell_cancel_amt_1m),
        ("big_buy_cancel_amt_1m", r.big_buy_cancel_amt_1m),
        ("big_buy_cancel_ratio_1m", r.big_buy_cancel_ratio_1m),
        ("active_buy_amt_1m", r.active_buy_amt_1m),
        ("active_sell_amt_1m", r.active_sell_amt_1m),
        ("cancel_to_amt_ratio_1m", r.cancel_to_amt_ratio_1m),
        ("buy_cancel_ratio_1m", r.buy_cancel_ratio_1m),
        ("net_buy_cancel_ratio_1m", r.net_buy_cancel_ratio_1m),
        ("active_sell_ratio_1m", r.active_sell_ratio_1m),
        ("net_active_flow_1m", r.net_active_flow_1m),
        ("cum_net_active_flow_2m", r.cum_net_active_flow_2m),
        ("seal_net_change_1m", r.seal_net_change_1m),
        ("seal_net_change_accel_1m", r.seal_net_change_accel_1m),
        ("net_drain_amt_1m", r.net_drain_amt_1m),
        ("drain_to_seal_ratio_1m", r.drain_to_seal_ratio_1m),
        ("active_sell_to_seal_ratio_1m", r.active_sell_to_seal_ratio_1m),
        ("time_to_break_est_1m", r.time_to_break_est_1m),
        ("amt_3s", r.amt_3s),
        ("cancel_amt_3s", r.cancel_amt_3s),
        ("cancel_z_12s", r.cancel_z_12s),
        ("buy_cancel_amt_3s", r.buy_cancel_amt_3s),
        ("sell_cancel_amt_3s", r.sell_cancel_amt_3s),
        ("big_buy_cancel_ratio_3s", r.big_buy_cancel_ratio_3s),
        ("active_buy_amt_3s", r.active_buy_amt_3s),
        ("active_sell_amt_3s", r.active_sell_amt_3s),
        ("cancel_to_amt_ratio_3s", r.cancel_to_amt_ratio_3s),
        ("buy_cancel_ratio_3s", r.buy_cancel_ratio_3s),
        ("net_buy_cancel_ratio_3s", r.net_buy_cancel_ratio_3s),
        ("active_sell_ratio_3s", r.active_sell_ratio_3s),
        ("net_active_flow_3s", r.net_active_flow_3s),
        ("cum_net_active_flow_6s", r.cum_net_active_flow_6s),
        ("seal_net_change_3s", r.seal_net_change_3s),
        ("seal_net_change_accel_3s", r.seal_net_change_accel_3s),
        ("net_drain_amt_3s", r.net_drain_amt_3s),
        ("drain_to_seal_ratio_3s", r.drain_to_seal_ratio_3s),
        ("active_sell_to_seal_ratio_3s", r.active_sell_to_seal_ratio_3s),
        ("time_to_break_est_3s", r.time_to_break_est_3s),
        ("cancel_sell_synergy_3s", r.cancel_sell_synergy_3s),
        ("intra_bar_pos_3s", r.intra_bar_pos_3s),
        ("risk_score", r.risk_score),
        ("drain_to_seal_ratio_60s", r.drain_to_seal_ratio_60s),
        ("active_sell_to_seal_ratio_60s", r.active_sell_to_seal_ratio_60s),
        ("buy_cancel_burst_60s", r.buy_cancel_burst_60s),
        ("big_buy_cancel_ratio_60s", r.big_buy_cancel_ratio_60s),
        ("seal_net_change_60s", r.seal_net_change_60s),
        ("seal_net_change_accel_60s", r.seal_net_change_accel_60s),
    ];
    let mut data = data;
    for (name, value) in values {
        data = data.with_value(name, value);
    }
    ctx.emit(data);
}impl Signal for LimitUpWatchV2 {
    fn name(&self) -> &str {
        SIGNAL_NAME
    }

    fn on_start(&mut self, _ctx: &mut SignalContext) {
        self.reset_day();
    }

    fn on_tick(&mut self, tick: &Tick, ctx: &mut SignalContext) {
        if !(tick.last_price > 0.0) {
            return;
        }
        if self.last_ts > 0 && day_start_ns(tick.data_time) != day_start_ns(self.last_ts) {
            self.reset_day();
        }
        // 所有快照都推进 last_ts，未触板股票也能在跨日时清理上一日状态。
        self.last_ts = tick.data_time;
        // 当日首次炸板后不再采样，即使随后回封也不恢复。
        if self.first_broken {
            return;
        }
        let tod = tod_secs(tick.data_time);
        if tod < self.start_secs {
            self.ensure_limit(tick);
            return;
        }
        if tod > self.end_secs {
            return;
        }
        self.ensure_limit(tick);
        let Some(limit) = self.limit else {
            return;
        };

        let price = tick.last_price;
        let at_limit = price >= limit - self.limit_price_tol;
        if !self.touched {
            if !at_limit {
                return;
            }
            self.touched = true;
            self.first_broken = false;
            self.touch_tod = tod;
            self.reset_bucket_acc();
            self.bucket_cancel_hist.clear();
            self.bucket_seal_hist.clear();
            self.bucket_net_flow_prev = None;
            self.bucket_seal_change_prev = None;
            self.bucket_drain_ema = None;
            self.last_bucket = BucketSnapshot::nan();
            self.flow_win = FlowWindow::default();
            self.seal_win.reset();
            self.avg_win.reset();
            self.bucket_count = 0;
            self.bc_ema = None;
            self.risk = RiskMetrics::nan();
            self.high_risk = false;
            self.first_broken = false;
            self.prev_price = Some(price);
            self.prev_high = Some(tick.high);
            self.prev_low = Some(tick.low);
        } else if !at_limit {
            // 首次炸板：锁存并立即停止采样。若跨过分钟边界，先把已经结束的
            // 上一分钟 bar 结算（其数据全部来自首段），再释放订单簿。
            if let Some(cur) = self.bar_idx {
                if bar_index(tod) > cur {
                    self.finalize_bar(ctx, cur);
                }
            }
            self.first_broken = true;
            self.release_book();
            return;
        }

        let amt = if tick.turnover.is_finite() {
            tick.turnover * 1e4
        } else {
            0.0
        };
        let seal = if at_limit
            && tick.bid_price[0] >= limit - self.limit_price_tol
            && tick.bid_volume[0] > 0
        {
            tick.bid_price[0] * tick.bid_volume[0] as f64
        } else {
            0.0
        };
        let vwap = if tick.volume > 0 {
            let v = amt / tick.volume as f64;
            if v.is_finite() { v } else { f64::NAN }
        } else {
            f64::NAN
        };
        let avg_bid1 = if seal > self.eps && self.limit_buy_count > 0 {
            seal / self.limit_buy_count as f64
        } else {
            f64::NAN
        };
        let (mut high3s, mut low3s) = match (self.prev_price, self.prev_high, self.prev_low) {
            (Some(prev_price), Some(prev_high), Some(prev_low)) => {
                let mut h = price.max(prev_price);
                let mut l = price.min(prev_price);
                if tick.high > prev_high {
                    h = h.max(tick.high);
                }
                if tick.low < prev_low {
                    l = l.min(tick.low);
                }
                (h, l)
            }
            _ => (tick.high, tick.low),
        };
        if vwap.is_finite() {
            high3s = high3s.max(vwap);
            low3s = low3s.min(vwap);
        }
        let intra_pos = if vwap.is_finite() && high3s - low3s > self.eps {
            (vwap - low3s) / (high3s - low3s)
        } else {
            f64::NAN
        };

        // 先滚动分钟 bar（用上一快照的状态结算旧 bar），再把当前 3 秒桶计入新 bar。
        let mut idx = bar_index(tod);
        if self.bar_idx.is_none() {
            if let Some(last) = self.bar_last_finalized {
                if idx <= last {
                    idx = last + 1;
                }
            }
        }
        let mut gap = false;
        if let Some(cur) = self.bar_idx {
            if idx > cur {
                gap = idx > cur + 1;
                self.finalize_bar(ctx, cur);
            }
        } else if let Some(last) = self.bar_last_finalized {
            gap = idx > last + 1;
        }
        if self.bar_idx.is_none() {
            self.begin_bar(idx, seal, gap);
        }

        let bucket = self.close_bucket(amt, seal);
        self.last_bucket = bucket;
        self.last_bucket_amt = amt;
        self.last_ts = tick.data_time;
        self.last_tod = tod;
        self.last_price = price;
        self.last_seal = seal;
        self.last_vwap = vwap;
        self.last_avg_bid1 = avg_bid1;
        self.last_intra_pos = intra_pos;
        self.prev_price = Some(price);
        self.prev_high = Some(tick.high);
        self.prev_low = Some(tick.low);

        self.evaluate_risk(tod, seal, avg_bid1);
        self.add_to_bar(amt, tick.volume, &bucket, seal);

        if self.bar_idx == Some(idx) && tod >= bar_boundary_secs(idx) {
            self.finalize_bar(ctx, idx);
        }

        if self.high_risk {
            self.emit_3s(ctx, tick.data_time);
        }
    }

    fn on_entrust(&mut self, e: &Entrust, _ctx: &mut SignalContext) {
        self.maybe_reset_day(e.data_time);
        // 首次触板前不维护订单簿；首次炸板后已锁存并停止采样。
        if !self.touched || self.first_broken {
            return;
        }
        let tod = tod_secs(e.data_time);
        if tod > self.end_secs {
            return;
        }
        if e.is_sse_cancel() {
            let price = if e.is_buy() {
                self.buy_orders.get(&e.order_ori_no).map(|x| x.0)
            } else {
                self.sell_orders.get(&e.order_ori_no).map(|x| x.0)
            }
            .or_else(|| (e.price.is_finite() && e.price > 0.0).then_some(e.price));
            if e.is_buy() {
                self.remove_buy_order(e.order_ori_no, e.volume);
            } else {
                self.remove_sell_order(e.order_ori_no);
            }
            if self.touched && self.in_session(tod) && e.volume > 0 {
                if let Some(p) = price {
                    let amt = p * e.volume as f64;
                    if amt.is_finite() && amt > 0.0 {
                        self.add_cancel(amt, e.is_buy());
                    }
                }
            }
            return;
        }

        match e.order_kind {
            EntrustKind::Add => {
                if e.order_ori_no > 0 && e.price.is_finite() && e.price > 0.0 && e.volume > 0 {
                    if e.is_buy() {
                        self.add_buy_order(e.order_ori_no, e.price, e.volume);
                    } else {
                        self.add_sell_order(e.order_ori_no, e.price, e.volume);
                    }
                }
            }
            EntrustKind::LimitOrder | EntrustKind::BestPrice => {
                if e.price.is_finite() && e.price > 0.0 && e.volume > 0 {
                    if e.is_buy() {
                        self.add_buy_order(e.order_number, e.price, e.volume);
                    } else {
                        self.add_sell_order(e.order_number, e.price, e.volume);
                    }
                }
            }
            _ => {}
        }
    }

    fn on_transaction(&mut self, t: &Transaction, _ctx: &mut SignalContext) {
        self.maybe_reset_day(t.data_time);
        if !self.touched || self.first_broken {
            return;
        }
        let tod = tod_secs(t.data_time);
        if tod > self.end_secs {
            return;
        }
        if t.is_szse_cancel() {
            let Some((order_id, is_buy)) = t.szse_cancel_order_id() else {
                return;
            };
            let price = if is_buy {
                self.buy_orders.get(&order_id).map(|x| x.0)
            } else {
                self.sell_orders.get(&order_id).map(|x| x.0)
            };
            if is_buy {
                self.remove_buy_order(order_id, t.volume);
            } else {
                self.remove_sell_order(order_id);
            }
            if self.touched && self.in_session(tod) && t.volume > 0 {
                if let Some(p) = price {
                    let amt = p * t.volume as f64;
                    if amt.is_finite() && amt > 0.0 {
                        self.add_cancel(amt, is_buy);
                    }
                }
            }
            return;
        }

        if !matches!(t.trade_kind, TradeKind::Trade) {
            return;
        }
        if t.price <= 0.0 || t.volume <= 0 {
            return;
        }
        // 成交只保留未完成委托，买卖两侧都按成交量扣减，避免订单表按全天事件累积。
        if t.bid_order > 0 {
            self.reduce_buy_order(t.bid_order, t.volume);
        }
        if t.ask_order > 0 {
            self.reduce_sell_order(t.ask_order, t.volume);
        }
        if !self.touched || !self.in_session(tod) {
            return;
        }
        if t.bid_order == 0 || t.ask_order == 0 || t.bid_order == t.ask_order {
            return;
        }
        let amt = t.price * t.volume as f64;
        if !amt.is_finite() {
            return;
        }
        if t.bid_order > t.ask_order {
            self.acc_active_buy += amt;
        } else {
            self.acc_active_sell += amt;
        }
    }

    fn on_stop(&mut self, ctx: &mut SignalContext) {
        if self.finished {
            return;
        }
        self.finished = true;
        if !self.touched || self.first_broken {
            return;
        }
        if let Some(idx) = self.bar_idx {
            if self.bar_n >= 2 {
                self.finalize_bar(ctx, idx);
            }
        }
    }
}

signal::impl_signal_factory!(LimitUpWatchV2);

#[unsafe(no_mangle)]
pub extern "C" fn create_signal_factory(p: *const c_char) -> *mut c_void {
    let json = if p.is_null() {
        "{}"
    } else {
        unsafe { CStr::from_ptr(p) }.to_str().unwrap_or("{}")
    };
    Box::into_raw(Box::new(LimitUpWatchV2::from_json(json))) as *mut c_void
}

#[unsafe(no_mangle)]
pub extern "C" fn factory_create_signal(f: *mut c_void) -> *mut c_void {
    Box::into_raw(Box::new(unsafe { &*(f as *const LimitUpWatchV2) }.create())) as *mut c_void
}

#[unsafe(no_mangle)]
pub extern "C" fn destroy_signal_factory(f: *mut c_void) {
    if !f.is_null() {
        unsafe {
            drop(Box::from_raw(f as *mut LimitUpWatchV2));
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
}#[cfg(test)]
mod tests {
    use super::*;
    use market_data_types::{BsFlag, TradeKind};

    const SYM: &str = "SZ000001";
    const LIMIT: f64 = 11.0;

    fn bns(h: i64, m: i64, s: i64) -> i64 {
        ((h - 8) * 3_600 + m * 60 + s) * NS_PER_SEC
    }

    fn tick(ts: i64, price: f64, bid1: f64, bid_vol: i64, turnover_wan: f64, volume: i64) -> Tick {
        Tick {
            symbol: SYM.to_string(),
            data_time: ts,
            last_price: price,
            pre_close: 10.0,
            open: 10.0,
            high: LIMIT,
            low: 10.0,
            high_limit: LIMIT,
            low_limit: 9.0,
            bid_price: [bid1; 10],
            ask_price: [0.0; 10],
            bid_volume: [bid_vol; 10],
            ask_volume: [0; 10],
            volume,
            acc_volume: 0,
            turnover: turnover_wan,
            acc_turnover: 0.0,
            match_items: 0,
            total_bid_vol: 0,
            total_ask_vol: 0,
        }
    }

    fn buy_entrust(id: u64, price: f64, volume: i64, ts: i64) -> Entrust {
        Entrust {
            symbol: SYM.to_string(),
            data_time: ts,
            order_number: id,
            order_ori_no: 0,
            order_kind: EntrustKind::LimitOrder,
            function_code: b'B',
            price,
            volume,
        }
    }

    fn sz_cancel(id: u64, volume: i64, ts: i64) -> Transaction {
        Transaction {
            symbol: SYM.to_string(),
            data_time: ts,
            index: 0,
            bid_order: id,
            ask_order: 0,
            trade_kind: TradeKind::Cancel,
            bs_flag: BsFlag::Buy,
            price: 0.0,
            volume,
        }
    }

    fn trade(bid_order: u64, ask_order: u64, price: f64, volume: i64, ts: i64) -> Transaction {
        Transaction {
            symbol: SYM.to_string(),
            data_time: ts,
            index: 0,
            bid_order,
            ask_order,
            trade_kind: TradeKind::Trade,
            bs_flag: BsFlag::Buy,
            price,
            volume,
        }
    }

    fn run<F>(f: F) -> Vec<SignalData>
    where
        F: FnOnce(&mut LimitUpWatchV2, &mut SignalContext),
    {
        let mut s = LimitUpWatchV2::default();
        let mut buf = Vec::new();
        {
            let mut ctx = SignalContext::new(SYM, 0, &mut buf);
            s.on_start(&mut ctx);
            f(&mut s, &mut ctx);
            s.on_stop(&mut ctx);
        }
        buf
    }

    #[test]
    fn test_bar_index_and_boundary() {
        assert_eq!(bar_index(9 * 3600 + 30 * 60), 1);
        assert_eq!(bar_index(9 * 3600 + 31 * 60), 1);
        assert_eq!(bar_index(9 * 3600 + 31 * 60 + 1), 2);
        assert_eq!(bar_index(11 * 3600 + 29 * 60 + 59), 120);
        assert_eq!(bar_index(11 * 3600 + 30 * 60), 120);
        assert_eq!(bar_index(13 * 3600), 120);
        assert_eq!(bar_index(13 * 3600 + 1), 121);
        assert_eq!(bar_index(13 * 3600 + 60), 121);
        assert_eq!(bar_index(13 * 3600 + 61), 122);
        assert_eq!(bar_index(14 * 3600 + 57 * 60), 237);
        assert_eq!(bar_boundary_secs(1), 9 * 3600 + 31 * 60);
        assert_eq!(bar_boundary_secs(120), 11 * 3600 + 30 * 60);
        assert_eq!(bar_boundary_secs(121), 13 * 3600 + 60);
        assert_eq!(bar_boundary_secs(237), 14 * 3600 + 57 * 60);
        assert_eq!(secs_since_open(9 * 3600 + 30 * 60), 0);
        assert_eq!(secs_since_open(11 * 3600 + 30 * 60), 7_200);
        assert_eq!(secs_since_open(13 * 3600), 7_200);
        assert_eq!(secs_since_open(14 * 3600 + 57 * 60), 14_220);
    }

    #[test]
    fn test_minute_rows_aligned_and_no_future_leak() {
        let feed = |s: &mut LimitUpWatchV2, ctx: &mut SignalContext, end_ts: i64| {
            let mut t = bns(9, 30, 0);
            while t <= end_ts {
                s.on_tick(&tick(t, LIMIT, LIMIT, 100_000, 1.1, 1_000), ctx);
                t += 3 * NS_PER_SEC;
            }
        };
        let first = run(|s, ctx| feed(s, ctx, bns(9, 32, 0)));
        assert_eq!(first.len(), 2);
        assert_eq!(first[0].ts, bns(9, 31, 0));
        assert_eq!(first[0].ts_event, bns(9, 31, 0));
        assert_eq!(first[1].ts, bns(9, 32, 0));
        assert!((first[0].get("emit_mode").unwrap() - 0.0).abs() < 1e-12);
        assert!((first[0].get("high_risk").unwrap() - 0.0).abs() < 1e-12);
        assert!((first[0].get("value").unwrap() - LIMIT * 100_000.0).abs() < 1e-6);
        assert!((first[0].get("secs_since_touch").unwrap() - 60.0).abs() < 1e-9);
        assert!((first[0].get("secs_to_close").unwrap() - 14_160.0).abs() < 1e-9);
        assert!(first[0].get("amt_1m").unwrap() > 0.0);
        assert!(first[0].get("amt_3s").unwrap().is_nan());
        assert!((first[1].get("secs_since_touch").unwrap() - 120.0).abs() < 1e-9);
        assert!((first[0].get("risk_score").unwrap() - 0.0).abs() < 1e-12);

        // 改变 09:31 之后的行情，不应改变 09:31 这一行。
        let second = run(|s, ctx| {
            feed(s, ctx, bns(9, 31, 0));
            let mut t = bns(9, 31, 3);
            while t <= bns(9, 32, 0) {
                s.on_tick(&tick(t, LIMIT, LIMIT, 5_000, 3.0, 2_000), ctx);
                t += 3 * NS_PER_SEC;
            }
        });
        assert_eq!(second[0].ts, first[0].ts);
        let names = [
            "value", "price_gap_bps", "amt_1m", "cancel_amt_1m", "active_sell_amt_1m",
            "seal_net_change_1m", "drain_to_seal_ratio_1m", "secs_since_touch",
        ];
        for name in names {
            let a = first[0].get(name).unwrap();
            let b = second[0].get(name).unwrap();
            assert!(
                (a.is_nan() && b.is_nan()) || (a - b).abs() < 1e-9,
                "{name}: {a} vs {b}"
            );
        }
    }

    #[test]
    fn test_no_output_without_touch() {
        let out = run(|s, ctx| {
            let mut t = bns(9, 30, 0);
            while t <= bns(9, 34, 0) {
                s.on_tick(&tick(t, 10.5, 10.4, 100_000, 1.0, 1_000), ctx);
                t += 3 * NS_PER_SEC;
            }
        });
        assert!(out.is_empty());
    }

    #[test]
    fn test_avg_bid1_reconstruction() {
        let mut s = LimitUpWatchV2::default();
        let mut buf = Vec::new();
        let mut ctx = SignalContext::new(SYM, 0, &mut buf);
        s.on_start(&mut ctx);
        // 触板前的委托不建表；首次触板后才开始维护订单簿。
        s.on_entrust(&buy_entrust(9, LIMIT, 5_000, bns(9, 29, 59)), &mut ctx);
        assert!(s.buy_orders.is_empty());
        s.on_tick(&tick(bns(9, 30, 0), LIMIT, LIMIT, 100, 0.0, 0), &mut ctx);
        assert!(s.touched);
        s.on_entrust(&buy_entrust(1, LIMIT, 1_000, bns(9, 30, 1)), &mut ctx);
        s.on_entrust(&buy_entrust(2, LIMIT, 2_000, bns(9, 30, 1)), &mut ctx);
        s.on_entrust(&buy_entrust(3, 10.90, 500, bns(9, 30, 1)), &mut ctx);
        s.on_tick(&tick(bns(9, 30, 30), LIMIT, 10.4, 100, 0.0, 0), &mut ctx);
        assert_eq!(s.limit_buy_count, 2);
        assert!((s.limit_buy_amt - 11.0 * 3_000.0).abs() < 1e-6);

        // 撤单：减少剩余量与笔数。
        s.on_transaction(&sz_cancel(1, 1_000, bns(9, 30, 1)), &mut ctx);
        assert_eq!(s.limit_buy_count, 1);
        assert!((s.limit_buy_amt - 22_000.0).abs() < 1e-6);

        // 成交：按成交量扣减剩余量，笔数不变。
        s.on_transaction(&trade(2, 9, LIMIT, 400, bns(9, 30, 2)), &mut ctx);
        assert_eq!(s.limit_buy_count, 1);
        assert!((s.limit_buy_amt - 11.0 * 1_600.0).abs() < 1e-6);
    }

    #[test]
    fn test_order_book_only_after_touch_bounded() {
        let mut s = LimitUpWatchV2::default();
        s.max_live_orders = 10;
        let mut buf = Vec::new();
        let mut ctx = SignalContext::new(SYM, 0, &mut buf);
        s.on_start(&mut ctx);

        // 未触板：全市场普通委托不建表。
        for i in 1..=100 {
            s.on_entrust(&buy_entrust(i, 10.0, 100, bns(9, 29, 0)), &mut ctx);
        }
        assert!(s.buy_orders.is_empty());
        assert!(s.sell_orders.is_empty());

        // 首次触板后开始建表，并受单票上限约束。
        s.on_tick(&tick(bns(9, 30, 0), LIMIT, LIMIT, 100, 0.0, 0), &mut ctx);
        assert!(s.touched);
        for i in 1..=100 {
            s.on_entrust(&buy_entrust(i, 10.0, 100, bns(9, 30, 1)), &mut ctx);
        }
        assert_eq!(s.buy_orders.len(), 10);

        // 撤单后立即从订单表删除，不会按全天事件累积。
        s.on_transaction(&sz_cancel(1, 100, bns(9, 30, 2)), &mut ctx);
        assert_eq!(s.buy_orders.len(), 9);
    }

    #[test]
    fn test_cross_day_resets_touch_state() {
        let mut s = LimitUpWatchV2::default();
        let mut buf = Vec::new();
        let mut ctx = SignalContext::new(SYM, 0, &mut buf);
        s.on_start(&mut ctx);
        s.on_tick(&tick(bns(9, 30, 0), LIMIT, LIMIT, 100, 0.0, 0), &mut ctx);
        assert!(s.touched);
        s.on_entrust(&buy_entrust(1, LIMIT, 1_000, bns(9, 30, 1)), &mut ctx);
        assert_eq!(s.buy_orders.len(), 1);

        // 次日同代码快照：跨日清理订单簿与触板状态，避免前一天状态延续。
        s.on_tick(
            &tick(bns(9, 30, 0) + NS_PER_DAY, 10.5, 10.4, 100, 0.0, 0),
            &mut ctx,
        );
        assert!(!s.touched);
        assert!(s.buy_orders.is_empty());
    }

    #[test]
    fn test_high_risk_entry_and_exit() {
        let mut s = LimitUpWatchV2::default();
        s.touched = true;
        s.touch_tod = 9 * 3600 + 30 * 60;
        s.limit = Some(LIMIT);
        let t0 = 9 * 3600 + 30 * 60;
        s.last_bucket = BucketSnapshot {
            cancel_amt: 600_000.0,
            buy_cancel_amt: 600_000.0,
            big_buy_cancel_amt: 600_000.0,
            active_buy_amt: 0.0,
            active_sell_amt: 0.0,
            sell_cancel_amt: 0.0,
            ..BucketSnapshot::default()
        };
        s.evaluate_risk(t0, 2_000_000.0, 50_000.0);
        assert!(s.high_risk);
        assert!(s.risk.score >= 1.0);

        s.last_bucket = BucketSnapshot::default();
        s.evaluate_risk(t0 + 120, 2_000_000.0, 50_000.0);
        assert!(!s.high_risk);
        assert!((s.risk.score - 0.0).abs() < 1e-12);
    }

    #[test]
    fn test_no_seal_drain_trigger_without_seal() {
        // 未封板（封单为 0）时，大额主动卖不能被当作“封单消耗”触发高危。
        let mut s = LimitUpWatchV2::default();
        s.touched = true;
        s.touch_tod = 9 * 3600 + 30 * 60;
        s.limit = Some(LIMIT);
        s.last_bucket = BucketSnapshot {
            active_sell_amt: 1_000_000.0,
            ..BucketSnapshot::default()
        };
        s.evaluate_risk(9 * 3600 + 30 * 60, 0.0, f64::NAN);
        assert!(!s.high_risk);
        assert_eq!(s.risk.score, 0.0);
    }

    #[test]
    fn test_first_break_stops_and_releases_book() {
        let mut s = LimitUpWatchV2::default();
        let mut buf = Vec::new();
        let mut ctx = SignalContext::new(SYM, 0, &mut buf);
        s.on_start(&mut ctx);
        // 首次触板后建表。
        s.on_tick(&tick(bns(9, 30, 0), LIMIT, LIMIT, 100_000, 0.0, 0), &mut ctx);
        s.on_entrust(&buy_entrust(1, LIMIT, 1_000, bns(9, 30, 1)), &mut ctx);
        assert_eq!(s.buy_orders.len(), 1);

        // 同一分钟内首次跌破涨停价：锁存、释放订单簿、停止采样。
        s.on_tick(&tick(bns(9, 30, 10), 10.9, 10.8, 1_000, 0.0, 0), &mut ctx);
        assert!(s.first_broken);
        assert!(s.touched);
        assert!(s.buy_orders.is_empty());
        assert!(s.sell_orders.is_empty());

        // 炸板后的委托不再入表。
        s.on_entrust(&buy_entrust(2, LIMIT, 1_000, bns(9, 30, 11)), &mut ctx);
        assert!(s.buy_orders.is_empty());

        // 即使随后回封，也不再产生任何输出。
        let mut t = bns(9, 30, 12);
        while t <= bns(9, 34, 0) {
            s.on_tick(&tick(t, LIMIT, LIMIT, 100_000, 1.0, 1_000), &mut ctx);
            t += 3 * NS_PER_SEC;
        }
        s.on_stop(&mut ctx);
        drop(ctx);
        assert!(buf.is_empty());
    }

    #[test]
    fn test_lunch_boundary() {
        let out = run(|s, ctx| {
            let mut t = bns(11, 29, 0);
            while t <= bns(11, 30, 0) {
                s.on_tick(&tick(t, LIMIT, LIMIT, 100_000, 1.1, 1_000), ctx);
                t += 3 * NS_PER_SEC;
            }
            for t in [bns(13, 0, 0), bns(13, 0, 3), bns(13, 1, 0)] {
                s.on_tick(&tick(t, LIMIT, LIMIT, 100_000, 1.1, 1_000), ctx);
            }
        });
        assert_eq!(out.len(), 2);
        assert_eq!(out[0].ts, bns(11, 30, 0));
        assert_eq!(out[1].ts, bns(13, 1, 0));
        assert!(out[0].get("amt_1m").unwrap() > 0.0);
    }

    #[test]
    fn test_no_emit_after_close() {
        let out = run(|s, ctx| {
            let mut t = bns(14, 56, 0);
            while t <= bns(14, 58, 0) {
                s.on_tick(&tick(t, LIMIT, LIMIT, 100_000, 1.1, 1_000), ctx);
                t += 3 * NS_PER_SEC;
            }
        });
        assert!(!out.is_empty());
        assert!(out.iter().all(|d| d.ts <= bns(14, 57, 0)));
    }
}