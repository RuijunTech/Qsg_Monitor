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
//! 计算语义：`order_sensitive=true`（窗口边界由快照时间顺序与首触事件确定）、
//! `stateful_per_event=true`（快照时刻串、成交缓冲与首触/待定状态是后续事件正确计算的必要输入）、
//! `end_of_day_batchable=false`（按事件时钟流式收敛输出）。

use std::collections::VecDeque;
use std::ffi::{c_char, c_void, CStr};

use market_data_types::{price_to_fixed, BsFlag, SignalData, Tick, Transaction};
use signal::{impl_signal_factory, Signal, SignalContext, SignalFactory};

const NS_PER_MS: i64 = 1_000_000;
const NS_PER_SEC: i64 = 1_000_000_000;
const BAR_NS: i64 = 3 * NS_PER_SEC;
const DAY_NS: i64 = 86_400 * NS_PER_SEC;
const CN_OFFSET_NS: i64 = 8 * 3600 * NS_PER_SEC;
const OPEN_DAY_MS: i64 = 33_900_000; // 09:25:00，剔除盘前测试行情

/// 涨停价未知时暂存成交的上限（正常首张快照早于 09:25 即给出涨停价，此上限仅防御异常行情）。
const EARLY_CAP: usize = 4_096;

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

#[derive(Clone, Copy)]
struct Trade {
    ts: i64,
    px: f64,
    vol: i64,
    side: Side,
}

#[derive(Clone)]
struct TrdPrevBarAgg {
    /// 当日涨停价（分）；0 表示尚未由快照取得。
    limit_fixed: i64,
    /// 涨停价未知时暂存的逐笔成交，待快照到达后按序回放。
    early: VecDeque<(i64, f64, i64, Side)>,
    /// [snap_prev, now) 的逐笔成交（时间升序）。
    buf: VecDeque<Trade>,
    /// 首触已发生、待收敛的窗口右端 t0（不含）。
    pending_t0: Option<i64>,
    /// 最近一张有效快照时刻。
    snap_last: Option<i64>,
    /// 第二近一张有效快照时刻（= ms[-2]，窗口左端）。
    snap_prev: Option<i64>,
    /// 是否已见到 `ts >= t0` 的快照（保证 t0 时刻快照已纳入再收敛）。
    seen_snap_ge_t0: bool,
    /// 已产出结果，不再处理后续事件（仅首次触板）。
    done: bool,
}

impl TrdPrevBarAgg {
    fn new() -> Self {
        Self {
            limit_fixed: 0,
            early: VecDeque::new(),
            buf: VecDeque::new(),
            pending_t0: None,
            snap_last: None,
            snap_prev: None,
            seen_snap_ge_t0: false,
            done: false,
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

    /// 用第二新快照时刻裁剪缓冲（保留 ts >= snap_prev）。
    fn prune(&mut self) {
        if let Some(lo) = self.snap_prev {
            while let Some(&t) = self.buf.front() {
                if t.ts < lo {
                    self.buf.pop_front();
                } else {
                    break;
                }
            }
        }
    }

    /// 更新最近两张快照时刻并裁剪缓冲。仅接收有效的 `ts <= t0` 快照（首触前滚动）。
    fn update_snap(&mut self, ts: i64) {
        self.snap_prev = self.snap_last;
        self.snap_last = Some(ts);
        self.prune();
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

        self.buf.push_back(Trade { ts, px, vol, side });

        if self.pending_t0.is_none() && self.limit_fixed != 0 && price_to_fixed(px) == self.limit_fixed {
            self.pending_t0 = Some(right_align_3s(ts));
        }
    }

    /// 以 [ms[-2], t0) 内成交求和/占比输出 10 个字段。
    fn finalize(&mut self, ctx: &mut SignalContext) {
        let Some(t0) = self.pending_t0.take() else {
            return;
        };
        self.done = true;

        // 窗口左端：t0 前第二张有效快照；退化时用唯一快照或空窗。
        let lo = self.snap_prev.or(self.snap_last).unwrap_or(t0);

        let mut total_amt = 0.0_f64;
        let mut total_vol = 0_i64;
        let mut buy_amt = 0.0_f64;
        let mut buy_vol = 0_i64;
        let mut sell_amt = 0.0_f64;
        let mut sell_vol = 0_i64;

        for &t in self.buf.iter() {
            if t.ts >= lo && t.ts < t0 {
                let amt = t.px * (t.vol as f64);
                total_amt += amt;
                total_vol += t.vol;
                match t.side {
                    Side::Buy => {
                        buy_amt += amt;
                        buy_vol += t.vol;
                    }
                    Side::Sell => {
                        sell_amt += amt;
                        sell_vol += t.vol;
                    }
                    Side::Other => {}
                }
            }
        }

        let turnover_share_buy = if total_amt > 0.0 { buy_amt / total_amt } else { f64::NAN };
        let turnover_share_sell = if total_amt > 0.0 { sell_amt / total_amt } else { f64::NAN };
        let volume_share_buy = if total_vol > 0 { buy_vol as f64 / total_vol as f64 } else { f64::NAN };
        let volume_share_sell = if total_vol > 0 { sell_vol as f64 / total_vol as f64 } else { f64::NAN };

        let mut sd = SignalData::scalar(self.name(), ctx.symbol, t0, total_amt);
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

        // 输出后立即释放缓冲，避免实例长期驻留占内存。
        self.buf.clear();
        self.buf.shrink_to_fit();
        self.early.clear();
        self.early.shrink_to_fit();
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
                let early = std::mem::take(&mut self.early);
                for (ts, px, vol, side) in early {
                    self.accept_trade(ts, px, vol, side, ctx);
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
        if self.limit_fixed == 0 {
            if self.early.len() >= EARLY_CAP {
                self.early.pop_front();
            }
            self.early.push_back((t.data_time, t.price, t.volume, side));
            return;
        }
        self.accept_trade(t.data_time, t.price, t.volume, side, ctx);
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