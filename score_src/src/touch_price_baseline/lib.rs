//! §4.1 时点与价格基准（触板前）— 原生 hlib 逐事件流式实现。
//!
//! 每个（交易日, 证券）一个 Signal 实例，按时间顺序消费 3 秒快照（tick）与逐笔成交
//! （transaction）。逐笔事件推进状态：
//!
//! - 由快照 `high_limit` 记录当日涨停价（平台按昨收×板块涨跌幅派生）；
//! - 逐笔成交按 1 秒桶只存桶内 max/min（桶边界与 3 秒整点 t0 对齐，max/min 精确）；
//! - 首个 `Price == 涨停价` 的成交为触板事件，令 `t0` 为严格大于触板时刻的最小 3 秒整点，
//!   `bar3s = [t0-3000ms, t0)`；随后继续缓存 `(touch, t0)` 内成交，直到出现 `Time >= t0`
//!   （或日末）才以 `[t0-3000ms, t0)` 内成交价的 max/min 输出。
//!
//! 输出为事件时钟坐标（`ts_event = t0`），仅触板事件输出、不补零；每个事件输出 4 个字段：
//! `trd_px_max_bar3s`、`trd_px_min_bar3s`、`limit_px_recorded`（= bar3s 最大值，不反算）、
//! `t0_at_t0`（当日毫秒）。
//!
//! 计算语义：`order_sensitive=true`（依赖逐笔事件先后推进 3 秒缓冲与窗口收敛）、
//! `stateful_per_event=true`（缓冲与首触/待定窗口状态是后续事件正确计算的必要输入）、
//! `end_of_day_batchable=false`（按输出时刻流式收敛，而非日末整批）。

use std::collections::VecDeque;
use std::ffi::{c_char, c_void, CStr};

use market_data_types::{price_to_fixed, SignalData, Tick, Transaction};
use signal::{impl_signal_factory, Signal, SignalContext, SignalFactory};

const NS_PER_MS: i64 = 1_000_000;
const NS_PER_SEC: i64 = 1_000_000_000;
const BAR_NS: i64 = 3 * NS_PER_SEC;
const DAY_NS: i64 = 86_400 * NS_PER_SEC;
const CN_OFFSET_NS: i64 = 8 * 3600 * NS_PER_SEC;
const OPEN_DAY_MS: i64 = 33_900_000; // 09:25:00，剔除盘前测试行情

/// 涨停价未知时暂存成交的条数上限（正常盘中仅数秒，防御异常行情）。
const EARLY_CAP: usize = 4_096;

/// 当日毫秒（北京时间），用于时段过滤与 `t0_at_t0` 输出。
#[inline]
fn day_ms(ts: i64) -> i64 {
    (ts + CN_OFFSET_NS).rem_euclid(DAY_NS) / NS_PER_MS
}

/// 严格大于事件时刻的最小 3 秒整点（右侧对齐）；epoch 起点为 3 秒整点，绝对网格与日内网格一致。
#[inline]
fn right_align_3s(ts: i64) -> i64 {
    (ts / BAR_NS + 1) * BAR_NS
}

#[derive(Clone, Copy)]
struct Pending {
    /// 窗口右端（不含），也是输出事件时刻。
    t0_ns: i64,
    /// 窗口左端（含）= t0 - 3s。
    w0_ns: i64,
}

#[derive(Clone)]
struct TouchPriceBaseline {
    /// 当日涨停价（分）；0 表示尚未由快照取得。
    limit_fixed: i64,
    /// 涨停价未知时暂存的逐笔成交，待快照到达后按序回放。
    early: VecDeque<(i64, f64)>,
    /// 最近 3 秒逐笔成交的 1 秒极值桶：(桶起点秒, 桶内最高价, 桶内最低价)。
    buf: VecDeque<(i64, f32, f32)>,
    /// 首触已发生、窗口待收敛。
    pending: Option<Pending>,
    /// 已产出结果或已结束，不再处理后续事件（仅首次触板）。
    done: bool,
}

impl TouchPriceBaseline {
    fn new() -> Self {
        Self {
            limit_fixed: 0,
            early: VecDeque::new(),
            buf: VecDeque::new(),
            pending: None,
            done: false,
        }
    }

    fn from_json(_json: &str) -> Self {
        Self::new()
    }

    /// 逐笔成交推进：维护 3 秒缓冲、检测首触、在跨过 t0 时收敛输出。
    fn process(&mut self, ts: i64, price: f64, ctx: &mut SignalContext) {
        if self.done {
            return;
        }
        if let Some(p) = self.pending {
            if ts >= p.t0_ns {
                self.finalize(ctx);
                return;
            }
            // 待定窗口只需保留 [w0, t0) 内的成交。
            let w0 = p.w0_ns.div_euclid(NS_PER_SEC);
            while let Some(b) = self.buf.front() {
                if b.0 < w0 {
                    self.buf.pop_front();
                } else {
                    break;
                }
            }
        } else {
            // 首触前保留最近 3 秒（w0 > touch-3s，足以覆盖未来窗口左端）。
            let cutoff = (ts - BAR_NS).div_euclid(NS_PER_SEC);
            while let Some(b) = self.buf.front() {
                if b.0 < cutoff {
                    self.buf.pop_front();
                } else {
                    break;
                }
            }
        }

        let sec = ts.div_euclid(NS_PER_SEC);
        let px = price as f32;
        match self.buf.back_mut() {
            Some(b) if b.0 == sec => {
                if px > b.1 {
                    b.1 = px;
                }
                if px < b.2 {
                    b.2 = px;
                }
            }
            _ => self.buf.push_back((sec, px, px)),
        }

        if self.pending.is_none() && self.limit_fixed != 0 && price_to_fixed(price) == self.limit_fixed {
            let t0_ns = right_align_3s(ts);
            self.pending = Some(Pending { t0_ns, w0_ns: t0_ns - BAR_NS });
        }
    }

    /// 以 [w0, t0) 内成交价 max/min 输出；limit_px_recorded 取 bar3s 最大值（不反算）。
    fn finalize(&mut self, ctx: &mut SignalContext) {
        let Some(p) = self.pending.take() else {
            return;
        };
        self.done = true;

        let lo = p.w0_ns.div_euclid(NS_PER_SEC);
        let hi = p.t0_ns.div_euclid(NS_PER_SEC);
        let mut px_max = f64::NEG_INFINITY;
        let mut px_min = f64::INFINITY;
        let mut any = false;
        for &(sec, mx, mn) in self.buf.iter() {
            if sec >= lo && sec < hi {
                any = true;
                if (mx as f64) > px_max {
                    px_max = mx as f64;
                }
                if (mn as f64) < px_min {
                    px_min = mn as f64;
                }
            }
        }
        if !any {
            return;
        }

        let t0_ms = day_ms(p.t0_ns) as f64;
        let mut sd = SignalData::scalar(self.name(), ctx.symbol, p.t0_ns, px_max);
        sd.values.clear();
        sd.values.push(("trd_px_max_bar3s".to_string(), px_max));
        sd.values.push(("trd_px_min_bar3s".to_string(), px_min));
        sd.values.push(("limit_px_recorded".to_string(), px_max));
        sd.values.push(("t0_at_t0".to_string(), t0_ms));
        ctx.emit(sd);

        // 输出后立即释放缓冲。
        self.buf.clear();
        self.buf.shrink_to_fit();
        self.early.clear();
        self.early.shrink_to_fit();
    }
}

impl Signal for TouchPriceBaseline {
    fn name(&self) -> &str {
        "touch_price_baseline"
    }

    fn on_tick(&mut self, tick: &Tick, ctx: &mut SignalContext) {
        if self.done || self.limit_fixed != 0 {
            return;
        }
        if tick.high_limit > 0.0 {
            self.limit_fixed = price_to_fixed(tick.high_limit);
            if self.limit_fixed != 0 {
                let early = std::mem::take(&mut self.early);
                for (ts, px) in early {
                    self.process(ts, px, ctx);
                }
            }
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
        if self.limit_fixed == 0 {
            if self.early.len() >= EARLY_CAP {
                self.early.pop_front();
            }
            self.early.push_back((t.data_time, t.price));
            return;
        }
        self.process(t.data_time, t.price, ctx);
    }

    fn on_stop(&mut self, ctx: &mut SignalContext) {
        // 仅在已发生首触（涨停）时收敛输出；未触板当日不 emit。
        if !self.done && self.pending.is_some() {
            self.finalize(ctx);
        }
    }
}

impl_signal_factory!(TouchPriceBaseline);

#[unsafe(no_mangle)]
pub extern "C" fn create_signal_factory(p: *const c_char) -> *mut c_void {
    let json = if p.is_null() {
        "{}"
    } else {
        unsafe { CStr::from_ptr(p) }.to_str().unwrap_or("{}")
    };
    Box::into_raw(Box::new(TouchPriceBaseline::from_json(json))) as *mut c_void
}

#[unsafe(no_mangle)]
pub extern "C" fn factory_create_signal(f: *mut c_void) -> *mut c_void {
    Box::into_raw(Box::new(unsafe { &*(f as *const TouchPriceBaseline) }.create())) as *mut c_void
}

#[unsafe(no_mangle)]
pub extern "C" fn destroy_signal_factory(f: *mut c_void) {
    if !f.is_null() {
        unsafe { drop(Box::from_raw(f as *mut TouchPriceBaseline)); }
    }
}

#[unsafe(no_mangle)]
pub extern "C" fn destroy_signal(s: *mut c_void) {
    if !s.is_null() {
        unsafe { drop(Box::from_raw(s as *mut Box<dyn Signal>)); }
    }
}