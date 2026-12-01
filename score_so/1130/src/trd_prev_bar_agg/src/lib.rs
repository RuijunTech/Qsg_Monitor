//! §4.2 逐笔成交聚合（窗口 prev_bar）— 原生 hlib 逐事件流式实现。
//!
//! 每个（交易日, 证券）一个 Signal 实例，按时间顺序消费 3 秒快照（tick）与逐笔成交
//! （transaction）。逐笔事件推进状态：
//!
//! - 由快照 `high_limit` 记录当日涨停价（平台按昨收×板块涨跌幅派生）；
//! - 维护最近两张有效快照时刻（`snap_prev = ms[-2]`）与滚动成交缓冲（按 `snap_prev` 裁剪）；
//! - 首个 `Price == 涨停价` 的成交为触板事件，令 `t0` 为严格大于触板时刻的最小 3 秒整点；
//! - 首个越过 `t0` 的事件（且已见 `ts >= t0` 的快照）后收敛，以窗口 `[ms[-2], t0)`
//!   内成交求和/占比输出 10 个字段。
//!
//! 输出为事件时钟坐标（`ts_event = t0`）；**仅在触板时 emit**，未触板当日不输出（不补零），
//! 回封/多次触板不重复 emit（`t0` 取首触）。
//!
//! 内存约定（O(1)/票，不随当日成交笔数增长）：
//! - 窗口 `[snap_prev, t0)` 宽度只有一张快照（≈3 秒），因此只需**两个 3 秒聚合桶**：
//!   `prev` = `[snap_prev, snap_last)`、`cur` = `[snap_last, t0)`；每来一张新快照
//!   `prev <- cur`、`cur <- 空`，成交直接累加进 `cur`（不保留逐笔）；
//! - 涨停价迟到时不再回放全部历史成交（原实现把 `limit_fixed` 未知期间的所有成交
//!   存进 `early`，若某票的 tick 始终不带 `high_limit` 就会攒下全天成交 —— 实测
//!   收盘全市场因此占到 1.1 GB）；改为只记「当日最高成交价 + 首见时刻」，
//!   涨停价到达时若等于最高价即可补定 t0（涨停价必为当日最高价）。
//!
//! 计算语义：`order_sensitive=true`（窗口边界由快照时间顺序与首触事件确定）、
//! `stateful_per_event=true`（快照时刻串、成交缓冲与首触/待定状态是后续事件正确计算的必要输入）、
//! `end_of_day_batchable=false`（按事件时钟流式收敛输出）。

use std::ffi::{c_char, c_void, CStr};

use market_data_types::{price_to_fixed, BsFlag, SignalData, Tick, Transaction};
use signal::{impl_signal_factory, Signal, SignalContext, SignalFactory};

const NS_PER_MS: i64 = 1_000_000;
const NS_PER_SEC: i64 = 1_000_000_000;
const BAR_NS: i64 = 3 * NS_PER_SEC;
const DAY_NS: i64 = 86_400 * NS_PER_SEC;
const CN_OFFSET_NS: i64 = 8 * 3600 * NS_PER_SEC;
const OPEN_DAY_MS: i64 = 33_900_000; // 09:25:00，剔除盘前测试行情

/// 盘中滚动 emit 节拍（10 秒，事件驱动分桶：跨桶后的第一个事件触发）。
const EMIT_NS: i64 = 10 * NS_PER_SEC;

/// 当日毫秒（北京时间），用于时段过滤。
#[inline]
fn day_ms(ts: i64) -> i64 {
    (ts + CN_OFFSET_NS).rem_euclid(DAY_NS) / NS_PER_MS
}

/// 严格大于事件时刻的最小 3 秒整点（右侧对齐）；epoch 起点为 3 秒整点，绝对网格与日内网格一致。
#[inline]
fn right_align_3s(ts: i64) -> i64 {
    (ts / BAR_NS + 1) * BAR_NS
}

/// 主动方向（仅 Buy/Sell 计入分方向量，其余仅计入总量）。
#[derive(Clone, Copy, PartialEq, Eq)]
enum Side {
    Buy,
    Sell,
    Other,
}

/// 一个 3 秒桶内的成交聚合（总量 + 主动买卖分方向）。
#[derive(Clone, Copy, Default)]
struct Agg {
    amt: f64,
    vol: i64,
    buy_amt: f64,
    buy_vol: i64,
    sell_amt: f64,
    sell_vol: i64,
}

impl Agg {
    #[inline]
    fn add(&mut self, px: f64, vol: i64, side: Side) {
        let amt = px * vol as f64;
        self.amt += amt;
        self.vol += vol;
        match side {
            Side::Buy => {
                self.buy_amt += amt;
                self.buy_vol += vol;
            }
            Side::Sell => {
                self.sell_amt += amt;
                self.sell_vol += vol;
            }
            Side::Other => {}
        }
    }

    #[inline]
    fn merge(&mut self, o: &Agg) {
        self.amt += o.amt;
        self.vol += o.vol;
        self.buy_amt += o.buy_amt;
        self.buy_vol += o.buy_vol;
        self.sell_amt += o.sell_amt;
        self.sell_vol += o.sell_vol;
    }
}

#[derive(Clone)]
struct TrdPrevBarAgg {
    /// 当日涨停价（分）；0 表示尚未由快照取得。
    limit_fixed: i64,
    /// 桶 1：`[snap_prev, snap_last)` 的成交聚合。
    prev: Agg,
    /// 桶 2：`[snap_last, t0)` 的成交聚合（当前桶）。
    cur: Agg,
    /// 当日最高成交价（分）与其首见时刻：涨停价迟到时用它补定首触。
    max_px: i64,
    max_px_ts: i64,
    /// 首触已发生、待收敛的窗口右端 t0（不含）。
    pending_t0: Option<i64>,
    /// 最近一张有效快照时刻。
    snap_last: Option<i64>,
    /// 第二近一张有效快照时刻（= ms[-2]，窗口左端）。
    snap_prev: Option<i64>,
    /// 是否已见到 `ts >= t0` 的快照（保证 t0 时刻快照已纳入再收敛）。
    seen_snap_ge_t0: bool,
    /// 已产出终值（首次触板那次 emit 之后冻结，不再 emit 也不再维护状态）。
    done: bool,
    /// 上次滚动 emit 的 10 秒桶号（`i64::MIN` = 还没 emit 过）。
    last_emit_bk: i64,
}

impl TrdPrevBarAgg {
    fn new() -> Self {
        Self {
            limit_fixed: 0,
            prev: Agg::default(),
            cur: Agg::default(),
            max_px: 0,
            max_px_ts: i64::MIN,
            pending_t0: None,
            snap_last: None,
            snap_prev: None,
            seen_snap_ge_t0: false,
            done: false,
            last_emit_bk: i64::MIN,
        }
    }

    fn from_json(_json: &str) -> Self {
        Self::new()
    }

    #[inline]
    fn side_of(flag: BsFlag) -> Side {
        match flag {
            BsFlag::Buy => Side::Buy,
            BsFlag::Sell => Side::Sell,
            _ => Side::Other,
        }
    }

    /// 更新最近两张快照时刻并轮转桶：`prev <- cur`、`cur <- 空`。
    /// 仅接收有效的 `ts <= t0` 快照（首触前滚动）。
    fn update_snap(&mut self, ts: i64) {
        self.snap_prev = self.snap_last;
        self.snap_last = Some(ts);
        self.prev = self.cur;
        self.cur = Agg::default();
    }

    /// 接收一笔成交：判定是否越过 t0、检测首触、入缓冲。
    fn accept_trade(&mut self, ts: i64, px: f64, vol: i64, side: Side, ctx: &mut SignalContext) {
        if self.done {
            return;
        }
        if let Some(t0) = self.pending_t0 {
            if ts >= t0 {
                // 窗口右端开：t0 及之后的成交不进入窗口；越过 t0 且已见 t0 快照则收敛。
                if ts > t0 && self.seen_snap_ge_t0 {
                    self.finalize(ctx);
                }
                return;
            }
        }

        // 直接累加进当前 3 秒桶（窗口 [snap_prev, t0) = prev + cur）。
        self.cur.add(px, vol, side);

        // 记录当日最高成交价与其首见时刻（涨停价迟到时用于补定首触）。
        let fx = price_to_fixed(px);
        if fx > self.max_px {
            self.max_px = fx;
            self.max_px_ts = ts;
        }

        if self.pending_t0.is_none() && self.limit_fixed != 0 && fx == self.limit_fixed {
            self.pending_t0 = Some(right_align_3s(ts));
        }
    }

    /// 用当前两个 3 秒桶（= `[snap_prev, right)`）算出 10 个字段并 emit。
    ///
    /// `right` = 触板时点 `t0`（首次触板那一次）或滚动 emit 的“现在”。
    fn emit_at(&self, ctx: &mut SignalContext, right: i64) {

        // 窗口 `[snap_prev, t0)` = `prev` ∪ `cur`：
        //   prev = [snap_prev, snap_last)、cur = [snap_last, t0)；
        // 首触前若从未见过快照（`snap_prev`/`snap_last` 均为 None），两个桶都为空 → 全 0。
        let mut w = self.prev;
        w.merge(&self.cur);

        let total_amt = w.amt;
        let total_vol = w.vol;
        let buy_amt = w.buy_amt;
        let buy_vol = w.buy_vol;
        let sell_amt = w.sell_amt;
        let sell_vol = w.sell_vol;

        let turnover_share_buy = if total_amt > 0.0 { buy_amt / total_amt } else { f64::NAN };
        let turnover_share_sell = if total_amt > 0.0 { sell_amt / total_amt } else { f64::NAN };
        let volume_share_buy = if total_vol > 0 { buy_vol as f64 / total_vol as f64 } else { f64::NAN };
        let volume_share_sell = if total_vol > 0 { sell_vol as f64 / total_vol as f64 } else { f64::NAN };

        let mut sd = SignalData::scalar(self.name(), ctx.symbol, right, total_amt);
        sd.values.clear();
        sd.values.push(("trd_turnover_sum_prev_bar".to_string(), total_amt));
        sd.values.push(("trd_volume_sum_prev_bar".to_string(), total_vol as f64));
        sd.values.push(("trd_turnover_sum_prev_bar_buy".to_string(), buy_amt));
        sd.values.push(("trd_turnover_sum_prev_bar_sell".to_string(), sell_amt));
        sd.values.push(("trd_volume_sum_prev_bar_buy".to_string(), buy_vol as f64));
        sd.values.push(("trd_volume_sum_prev_bar_sell".to_string(), sell_vol as f64));
        sd.values.push(("trd_turnover_share_prev_bar_buy".to_string(), turnover_share_buy));
        sd.values.push(("trd_turnover_share_prev_bar_sell".to_string(), turnover_share_sell));
        sd.values.push(("trd_volume_share_prev_bar_buy".to_string(), volume_share_buy));
        sd.values.push(("trd_volume_share_prev_bar_sell".to_string(), volume_share_sell));
        ctx.emit(sd);
    }

    /// 触板：emit 终值并冻结（此后不再 emit、不再维护状态）。
    fn finalize(&mut self, ctx: &mut SignalContext) {
        let Some(t0) = self.pending_t0.take() else {
            return;
        };
        self.done = true;
        self.emit_at(ctx, t0);
    }

    /// 盘中滚动 emit：每个 10 秒桶最多一次；触板后（`done`）或已进入触板路径时不 emit。
    fn maybe_emit_rolling(&mut self, ctx: &mut SignalContext, ts: i64) {
        if self.done {
            return;
        }
        let bk = ts.div_euclid(EMIT_NS);
        if self.last_emit_bk == bk {
            return;
        }
        self.last_emit_bk = bk;
        self.emit_at(ctx, ts);
    }
}

impl Signal for TrdPrevBarAgg {
    fn name(&self) -> &str {
        "trd_prev_bar_agg"
    }

    fn on_tick(&mut self, tick: &Tick, ctx: &mut SignalContext) {
        if self.done {
            return;
        }

        // 记录涨停价并回放暂存成交（首个有效 high_limit）。
        if self.limit_fixed == 0 && tick.high_limit > 0.0 {
            let lim = price_to_fixed(tick.high_limit);
            if lim != 0 {
                self.limit_fixed = lim;
                // 涨停价迟到：当日最高价若等于涨停价，说明首触发生在 max_px_ts。
                if self.pending_t0.is_none() && self.max_px == lim && self.max_px_ts != i64::MIN {
                    self.pending_t0 = Some(right_align_3s(self.max_px_ts));
                }
            }
        }

        // 快照有效性：Price>0 且不早于 09:25。
        if tick.last_price <= 0.0 || day_ms(tick.data_time) < OPEN_DAY_MS {
            return;
        }

        if let Some(t0) = self.pending_t0 {
            if tick.data_time > t0 {
                // 冻结：t0 之后快照不改变窗口左端；标记已越过，待下一笔 > t0 成交收敛。
                self.seen_snap_ge_t0 = true;
                return;
            }
            if tick.data_time >= t0 {
                self.seen_snap_ge_t0 = true; // 恰在 t0 的快照：纳入并标记
            }
            self.update_snap(tick.data_time);
        } else {
            self.update_snap(tick.data_time);
        }
        self.maybe_emit_rolling(ctx, tick.data_time);
    }

    fn on_transaction(&mut self, t: &Transaction, ctx: &mut SignalContext) {
        if self.done {
            return;
        }
        if t.is_szse_cancel() || t.price <= 0.0 {
            return;
        }
        if day_ms(t.data_time) < OPEN_DAY_MS {
            return;
        }
        let side = Self::side_of(t.bs_flag);
        // 涨停价未知时也照常入桶（桶只依赖快照时刻，不依赖 t0），
        // 因此不需要任何逐笔缓存；首触补测由 `max_px` 承担。
        self.accept_trade(t.data_time, t.price, t.volume, side, ctx);
        self.maybe_emit_rolling(ctx, t.data_time);
    }

    fn on_stop(&mut self, ctx: &mut SignalContext) {
        // 仅对已首触但尚未收敛者兜底；无首触不做任何输出。
        if !self.done && self.pending_t0.is_some() {
            self.finalize(ctx);
        }
    }
}

impl_signal_factory!(TrdPrevBarAgg);

#[unsafe(no_mangle)]
pub extern "C" fn create_signal_factory(p: *const c_char) -> *mut c_void {
    let json = if p.is_null() {
        "{}"
    } else {
        unsafe { CStr::from_ptr(p) }.to_str().unwrap_or("{}")
    };
    Box::into_raw(Box::new(TrdPrevBarAgg::from_json(json))) as *mut c_void
}

#[unsafe(no_mangle)]
pub extern "C" fn factory_create_signal(f: *mut c_void) -> *mut c_void {
    Box::into_raw(Box::new(unsafe { &*(f as *const TrdPrevBarAgg) }.create())) as *mut c_void
}

#[unsafe(no_mangle)]
pub extern "C" fn destroy_signal_factory(f: *mut c_void) {
    if !f.is_null() {
        unsafe {
            drop(Box::from_raw(f as *mut TrdPrevBarAgg));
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