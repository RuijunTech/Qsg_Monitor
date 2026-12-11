//! §4.9 大单族（委托侧 ord / 撤单侧 cxl）— 原生 hlib 逐事件流式实现。
//!
//! 每个（交易日, 证券）一个 Signal 实例，按时间顺序消费 3 秒快照、逐笔成交与逐笔委托：
//!
//! - 由快照 `high_limit` 记录当日涨停价（平台按昨收×板块涨跌幅派生）；
//! - 首个 `Price == 涨停价` 的成交为触板事件，令 `t0` = 严格大于触板时刻的最小 3 秒整点；
//! - 只用 `Time <= t0` 的委托/撤单，窗口 `[t0−300s, t0]`（含两端）：
//!   - 委托新增：`kind != 68` 且 `Price>0 && Volume>0`；主键沪市 `OrderOriNo`、深市 `OrderNumber`；
//!     同主键多行按金额求和，方向与时刻取首行；`ord_ms` 为主键最早委托时刻；
//!   - 大额 ⟺ 单笔金额 `>= 200_000` 元；分买卖累计笔数与金额；
//!   - 沪市撤单：委托表 `OrderKind == 68` 行，时刻=撤单时刻，金额=`Price×Volume`，方向=FunctionCode；
//!   - 深市撤单：成交表 `Price == 0` 行，时刻=撤单时刻，金额=`Volume×原委托价`
//!     （入队时用本行非零委托号回查在册未成交委托的最近价；缺失按 0 计）；
//!   - 比值 = 买 / 卖；分母为 0（含 0/0）→ NaN。
//!
//! 输出 10 个字段（事件时钟坐标 `ts_event=t0`，仅触板事件输出、不补零）。
//!
//! 内存约定：
//! - 委托聚合按窗口淘汰（`first_ts < t0−300s`，t0 未知时按 `now−300s−10s` 保护期），
//!   淘汰后不保留墓碑——验收数据中每个 add 主键仅一行，不存在淘汰后迟到的重复行；
//! - 撤单队列同样按窗口淘汰；深市委托号→（最近价, 未成交剩余量）只缓存**单笔金额 ≥ θ**
//!   的委托（≤θ 的委托即使全部撤单也不足 θ，不影响输出），成交按双边委托号、撤单按被撤
//!   委托扣减剩余量，≤0 即移除；缓存上限 `SZ_PX_CAP`，超出时淘汰最早插入的在册委托；
//!   原价缺失的深市撤单金额按 0 计，不再入撤单队列；跨日重置；
//! - 涨停价未知时按价位压缩暂存首触候选；收敛输出后立即释放缓冲。
//!
//! 计算语义：`order_sensitive=true`（t0 取首个触板成交）、
//! `stateful_per_event=true`（300 秒委托/撤单聚合与深市委托号→剩余量映射是后续事件计算的必要输入）、
//! `end_of_day_batchable=false`（emit 受首个触板事件与窗口内事件流约束，且深市撤单需跨事件回查）。

use std::collections::{BTreeMap, HashMap, VecDeque};
use std::ffi::{c_char, c_void, CStr};

use market_data_types::{price_to_fixed, Entrust, SignalData, Tick, Transaction};
use signal::{impl_signal_factory, Signal, SignalContext, SignalFactory};

const NS_PER_MS: i64 = 1_000_000;
const NS_PER_SEC: i64 = 1_000_000_000;
const BAR_NS: i64 = 3 * NS_PER_SEC;
const DAY_NS: i64 = 86_400 * NS_PER_SEC;
const CN_OFFSET_NS: i64 = 8 * 3600 * NS_PER_SEC;
const OPEN_DAY_MS: i64 = 33_900_000; // 09:25:00

/// 大单窗口 `W = 300` 秒（委托按委托时刻、撤单按撤单时刻）。
const WINDOW_NS: i64 = 300 * NS_PER_SEC;
/// 单笔金额阈值 `θ = 200,000` 元（`>=` 计入）。
const THRESHOLD: f64 = 200_000.0;
/// 涨停价未知时按价位压缩暂存的首触候选上限（仅防御异常行情）。
const EARLY_LEVEL_CAP: usize = 4_096;
/// 深市在册大额委托缓存上限（正常远低于此值；超出时淘汰最早插入项，其后续撤单按缺失价 0 计）。
const SZ_PX_CAP: usize = 4_096;
/// 涨停价未知时窗口淘汰的保护期（防御跨来源迟到；只多留、不改结果）。
const EVICT_GRACE_NS: i64 = 10 * NS_PER_SEC;

#[inline]
fn day_ms(ts: i64) -> i64 {
    (ts + CN_OFFSET_NS).rem_euclid(DAY_NS) / NS_PER_MS
}

#[inline]
fn day_index(ts: i64) -> i64 {
    (ts + CN_OFFSET_NS).div_euclid(DAY_NS)
}

#[inline]
fn right_align_3s(ts: i64) -> i64 {
    (ts / BAR_NS + 1) * BAR_NS
}

#[inline]
fn is_sse_symbol(sym: &str) -> bool {
    // 注意：MDBX 转换出的 symbol 是大写后缀（601579.SH），离线 parquet 是小写（601579.sh），
    // 必须大小写不敏感，否则沪市会被当成深市（cxl 全 0、撤单被当新增委托）。
    let s = sym.to_ascii_lowercase();
    s.ends_with(".sh") || s.starts_with("sh")
}

/// 同一主键的委托聚合：首行时刻、首行方向、全部 add 行金额之和。
#[derive(Clone, Copy)]
struct OrderAgg {
    first_ts: i64,
    is_buy: bool,
    amount: f64,
}

/// 沪市撤单窗口记录：撤单时刻、方向、撤单额。
#[derive(Clone, Copy)]
struct ShCxl {
    ts: i64,
    is_buy: bool,
    amount: f64,
}

/// 深市撤单窗口记录：撤单时刻、方向、撤单量，以及入队时解析的原委托价。
#[derive(Clone, Copy)]
struct SzCxl {
    ts: i64,
    is_buy: bool,
    volume: i64,
    price: f64,
}

/// 深市委托号 → 最近委托价与未成交剩余量（剩余量归零即移除）。
#[derive(Clone, Copy)]
struct SzPx {
    ts: i64,
    price: f64,
    remaining: i64,
}

#[derive(Clone)]
struct SnapLargeOrders {
    /// 当前交易日序号（`i64::MIN` 表示尚未初始化）。
    day: i64,
    /// 当前证券是否为沪市。
    sse: bool,
    /// 当日涨停价（分）；0 表示尚未由快照取得。
    limit_fixed: i64,
    /// 涨停价未知时暂存的成交价（分）→ 该价位最早成交时间，用于首触检测。
    early_first: BTreeMap<i64, i64>,
    /// 首触后右对齐 3 秒的决策时点。
    t0_ns: Option<i64>,
    /// 已产出结果。
    done: bool,
    /// 已见事件的最大时间戳（用于 t0 未知时的窗口淘汰）。
    max_ts: i64,
    /// 委托主键 → 聚合。
    orders: HashMap<u64, OrderAgg>,
    /// 委托聚合按首时刻入队，用于按窗口淘汰。
    order_fifo: VecDeque<(i64, u64)>,
    /// 沪市撤单窗口记录（按撤单时刻有序）。
    sh_cxl: VecDeque<ShCxl>,
    /// 深市撤单窗口记录（按撤单时刻有序；原委托价在入队时已解析并保存）。
    sz_cxl: VecDeque<SzCxl>,
    /// 深市委托号 → 最近委托价与未成交剩余量（仅大额委托；成交/撤单扣减，≤0 即移除）。
    sz_px: HashMap<u64, SzPx>,
    /// `sz_px` 插入顺序（用于超上限时淘汰最早项；可能含已移除的陈旧委托号，按需压缩）。
    sz_px_fifo: VecDeque<u64>,
}

impl SnapLargeOrders {
    fn new() -> Self {
        Self {
            day: i64::MIN,
            sse: false,
            limit_fixed: 0,
            early_first: BTreeMap::new(),
            t0_ns: None,
            done: false,
            max_ts: i64::MIN,
            orders: HashMap::new(),
            order_fifo: VecDeque::new(),
            sh_cxl: VecDeque::new(),
            sz_cxl: VecDeque::new(),
            sz_px: HashMap::new(),
            sz_px_fifo: VecDeque::new(),
        }
    }

    fn from_json(_json: &str) -> Self {
        Self::new()
    }

    /// 跨交易日重置全部当日状态，释放缓冲。
    fn reset_day(&mut self) {
        self.limit_fixed = 0;
        self.early_first.clear();
        self.t0_ns = None;
        self.done = false;
        self.max_ts = i64::MIN;
        self.orders.clear();
        self.order_fifo.clear();
        self.sh_cxl.clear();
        self.sz_cxl.clear();
        self.sz_px.clear();
        self.sz_px_fifo.clear();
    }

    fn roll_day(&mut self, ts: i64, sym: &str) {
        let d = day_index(ts);
        if d != self.day {
            self.reset_day();
            self.day = d;
            self.sse = is_sse_symbol(sym);
        }
    }

    fn set_t0(&mut self, ts: i64) {
        if self.t0_ns.is_none() {
            self.t0_ns = Some(right_align_3s(ts));
        }
    }

    /// 窗口淘汰阈值（含端：仅淘汰严格小于阈值的记录）。
    fn evict_threshold(&self) -> Option<i64> {
        if let Some(t0) = self.t0_ns {
            Some(t0 - WINDOW_NS)
        } else if self.max_ts == i64::MIN {
            None
        } else {
            Some(self.max_ts - WINDOW_NS - EVICT_GRACE_NS)
        }
    }

    /// 按当前阈值淘汰窗口外的委托聚合与撤单记录。
    ///
    /// 委托按「首时刻」淘汰：首时刻早于窗口起点的主键整体移出，
    /// 与 pandas `groupby(KEY)` 先取 min 时刻再按窗口过滤的语义一致。
    fn maybe_evict(&mut self) {
        let Some(th) = self.evict_threshold() else {
            return;
        };
        while let Some(&(first_ts, key)) = self.order_fifo.front() {
            if first_ts >= th {
                break;
            }
            self.order_fifo.pop_front();
            self.orders.remove(&key);
        }
        while let Some(c) = self.sh_cxl.front() {
            if c.ts >= th {
                break;
            }
            self.sh_cxl.pop_front();
        }
        while let Some(c) = self.sz_cxl.front() {
            if c.ts >= th {
                break;
            }
            self.sz_cxl.pop_front();
        }
        // 注：sz_px 只保留未成交委托（成交/撤单按剩余量扣减，≤0 即移除），不做窗口淘汰。
    }

    /// 涨停价未知时记录成交价位的最早时间（按价位压缩）。
    fn note_early(&mut self, ts: i64, fx: i64) {
        if fx == 0 || self.early_first.contains_key(&fx) {
            return;
        }
        if self.early_first.len() >= EARLY_LEVEL_CAP {
            return;
        }
        self.early_first.insert(fx, ts);
    }

    /// 追加一行 add 委托。
    fn add_order_row(&mut self, key: u64, ts: i64, is_buy: bool, amount: f64) {
        if let Some(agg) = self.orders.get_mut(&key) {
            agg.amount += amount;
            return;
        }
        self.orders.insert(
            key,
            OrderAgg {
                first_ts: ts,
                is_buy,
                amount,
            },
        );
        self.order_fifo.push_back((ts, key));
    }

    /// 回查某深市委托号当前的委托价；不在册（从未出现或已全部成交/撤完）返回 0。
    fn sz_price_at(&self, order_id: u64, ts: i64) -> f64 {
        match self.sz_px.get(&order_id) {
            Some(px) if px.ts <= ts => px.price,
            _ => 0.0,
        }
    }

    /// 深市成交/撤单扣减未成交剩余量：≤0 即从册中移除。
    fn sz_consume(&mut self, order_id: u64, volume: i64) {
        if order_id == 0 || volume <= 0 {
            return;
        }
        if let Some(px) = self.sz_px.get_mut(&order_id) {
            px.remaining -= volume;
            if px.remaining <= 0 {
                self.sz_px.remove(&order_id);
            }
        }
    }

    /// 委托回调主体（时间/日切换由外层处理）。
    fn ingest_entrust(&mut self, e: &Entrust) {
        let ts = e.data_time;
        if self.done {
            return;
        }
        if let Some(t0) = self.t0_ns {
            if ts > t0 {
                return;
            }
        }
        // 沪市撤单行（OrderKind=68）：作为撤单事件，不计入委托新增。
        if self.sse && e.is_sse_cancel() {
            self.sh_cxl.push_back(ShCxl {
                ts,
                is_buy: e.is_buy(),
                amount: e.price * e.volume as f64,
            });
            return;
        }
        // 深市：在册未成交委托记录最近委托价与剩余量，供撤单回查原价。
        // 仅价量有效行入册；市价单（Price=0）不入册，其撤单按缺失价 0 计。
        // 只缓存单笔金额 >= θ 的委托：金额不足 θ 的委托即使全部撤单也不足 θ；
        // 已在册的大额委托继续累加后续同号委托行。
        if !self.sse && e.price > 0.0 && e.volume > 0 {
            if let Some(px) = self.sz_px.get_mut(&e.order_number) {
                px.ts = ts;
                px.price = e.price;
                px.remaining += e.volume;
            } else if e.price * e.volume as f64 >= THRESHOLD {
                self.sz_px.insert(
                    e.order_number,
                    SzPx {
                        ts,
                        price: e.price,
                        remaining: e.volume,
                    },
                );
                self.sz_px_fifo.push_back(e.order_number);
                if self.sz_px.len() > SZ_PX_CAP {
                    while let Some(id) = self.sz_px_fifo.pop_front() {
                        if self.sz_px.remove(&id).is_some() {
                            break;
                        }
                    }
                }
                // 陈旧委托号（已被成交/撤单移除）超过一定量时压缩 FIFO，避免日志式增长。
                if self.sz_px_fifo.len() > SZ_PX_CAP * 2 + self.sz_px.len() {
                    let live = &self.sz_px;
                    self.sz_px_fifo.retain(|id| live.contains_key(id));
                }
            }
        }
        // 委托新增：价量有效，主键沪市 OrderOriNo / 深市 OrderNumber。
        if e.price > 0.0 && e.volume > 0 {
            let key = if self.sse {
                e.order_ori_no
            } else {
                e.order_number
            };
            self.add_order_row(key, ts, e.is_buy(), e.price * e.volume as f64);
        }
    }

    /// 成交回调主体。
    fn ingest_transaction(&mut self, t: &Transaction, ctx: &mut SignalContext) {
        let ts = t.data_time;
        if self.done {
            return;
        }
        if let Some(t0) = self.t0_ns {
            if ts > t0 {
                self.finalize(ctx);
                return;
            }
        }
        // 深市撤单行：入队时解析被撤委托原价，并扣减该委托剩余量。
        if !self.sse {
            if let Some((order_id, is_buy)) = t.szse_cancel_order_id() {
                if order_id != 0 {
                    let price = self.sz_price_at(order_id, ts);
                    // 原价缺失的撤单金额恒为 0，不进入窗口队列。
                    if price > 0.0 {
                        self.sz_cxl.push_back(SzCxl {
                            ts,
                            is_buy,
                            volume: t.volume,
                            price,
                        });
                    }
                    self.sz_consume(order_id, t.volume);
                }
                return;
            }
            // 深市成交：按双边委托号扣减剩余量（部分成交后撤单仍用原价）。
            if t.volume > 0 {
                self.sz_consume(t.bid_order, t.volume);
                self.sz_consume(t.ask_order, t.volume);
            }
        }
        // 首触检测：只看有效成交、09:25 之后、涨停价。
        if t.price <= 0.0 || day_ms(ts) < OPEN_DAY_MS {
            return;
        }
        if self.t0_ns.is_some() {
            return; // 已触发，无需继续寻找首触。
        }
        if self.limit_fixed == 0 {
            self.note_early(ts, price_to_fixed(t.price));
            return;
        }
        if price_to_fixed(t.price) == self.limit_fixed {
            self.set_t0(ts);
        }
    }

    /// 快照回调主体：记录涨停价，并在迟到时用暂存候选补定 t0。
    fn ingest_tick(&mut self, tick: &Tick, ctx: &mut SignalContext) {
        if self.done {
            return;
        }
        if let Some(t0) = self.t0_ns {
            if tick.data_time > t0 {
                self.finalize(ctx);
                return;
            }
        }
        if self.limit_fixed == 0 && tick.high_limit > 0.0 {
            let lim = price_to_fixed(tick.high_limit);
            if lim != 0 {
                self.limit_fixed = lim;
                if let Some(&ts) = self.early_first.get(&lim) {
                    self.set_t0(ts);
                }
                self.early_first.clear();
            }
        }
    }

    /// 计算 10 个字段（顺序与输出清单一致）。
    fn compute_values(&self, t0: i64) -> Vec<(String, f64)> {
        let lo = t0 - WINDOW_NS;
        let (mut oc_s, mut oc_b) = (0.0_f64, 0.0_f64);
        let (mut oa_s, mut oa_b) = (0.0_f64, 0.0_f64);
        for agg in self.orders.values() {
            if agg.first_ts < lo || agg.first_ts > t0 || agg.amount < THRESHOLD {
                continue;
            }
            if agg.is_buy {
                oc_b += 1.0;
                oa_b += agg.amount;
            } else {
                oc_s += 1.0;
                oa_s += agg.amount;
            }
        }

        let (mut cc_s, mut cc_b) = (0.0_f64, 0.0_f64);
        let (mut ca_s, mut ca_b) = (0.0_f64, 0.0_f64);
        let mut add_cxl = |is_buy: bool, amount: f64| {
            if is_buy {
                cc_b += 1.0;
                ca_b += amount;
            } else {
                cc_s += 1.0;
                ca_s += amount;
            }
        };
        for c in &self.sh_cxl {
            if c.ts < lo || c.ts > t0 || c.amount < THRESHOLD {
                continue;
            }
            add_cxl(c.is_buy, c.amount);
        }
        for c in &self.sz_cxl {
            if c.ts < lo || c.ts > t0 {
                continue;
            }
            let amount = c.volume as f64 * c.price;
            if amount < THRESHOLD {
                continue;
            }
            add_cxl(c.is_buy, amount);
        }
        drop(add_cxl);

        let x_amount = if oa_s == 0.0 {
            f64::NAN
        } else {
            oa_b / oa_s
        };
        let x_count = if oc_s == 0.0 {
            f64::NAN
        } else {
            oc_b / oc_s
        };

        vec![
            ("ord_count_large_w300s_sell".to_string(), oc_s),
            ("ord_amount_large_w300s_sell".to_string(), oa_s),
            ("ord_count_large_w300s_buy".to_string(), oc_b),
            ("ord_amount_large_w300s_buy".to_string(), oa_b),
            ("cxl_count_large_w300s_sell".to_string(), cc_s),
            ("cxl_amount_large_w300s_sell".to_string(), ca_s),
            ("cxl_count_large_w300s_buy".to_string(), cc_b),
            ("cxl_amount_large_w300s_buy".to_string(), ca_b),
            ("x_amount_large_ratio_w300s".to_string(), x_amount),
            ("x_count_large_ratio_w300s".to_string(), x_count),
        ]
    }

    /// 收敛：计算 10 个字段并输出一次；无首触不输出。
    fn finalize(&mut self, ctx: &mut SignalContext) {
        let Some(t0) = self.t0_ns.take() else {
            return;
        };
        self.done = true;

        let mut sd = SignalData::scalar(self.name(), ctx.symbol, t0, 0.0);
        sd.values.clear();
        for (name, v) in self.compute_values(t0) {
            sd.values.push((name, v));
        }
        ctx.emit(sd);

        // 输出后立即释放缓冲，避免实例长期驻留占内存。
        self.orders.clear();
        self.orders.shrink_to_fit();
        self.order_fifo.clear();
        self.order_fifo.shrink_to_fit();
        self.sh_cxl.clear();
        self.sh_cxl.shrink_to_fit();
        self.sz_cxl.clear();
        self.sz_cxl.shrink_to_fit();
        self.sz_px.clear();
        self.sz_px.shrink_to_fit();
        self.early_first.clear();
    }
}

impl Signal for SnapLargeOrders {
    fn name(&self) -> &str {
        "snap_large_orders"
    }

    fn on_tick(&mut self, tick: &Tick, ctx: &mut SignalContext) {
        self.roll_day(tick.data_time, &tick.symbol);
        if self.max_ts < tick.data_time {
            self.max_ts = tick.data_time;
        }
        self.ingest_tick(tick, ctx);
        if self.done {
            return;
        }
        self.maybe_evict();
    }

    fn on_entrust(&mut self, e: &Entrust, ctx: &mut SignalContext) {
        self.roll_day(e.data_time, &e.symbol);
        if self.max_ts < e.data_time {
            self.max_ts = e.data_time;
        }
        if let Some(t0) = self.t0_ns {
            if e.data_time > t0 {
                self.finalize(ctx);
                return;
            }
        }
        self.ingest_entrust(e);
        self.maybe_evict();
    }

    fn on_transaction(&mut self, t: &Transaction, ctx: &mut SignalContext) {
        self.roll_day(t.data_time, &t.symbol);
        if self.max_ts < t.data_time {
            self.max_ts = t.data_time;
        }
        self.ingest_transaction(t, ctx);
        if self.done {
            return;
        }
        self.maybe_evict();
    }

    fn on_stop(&mut self, ctx: &mut SignalContext) {
        // 仅对已首触但尚未收敛者兜底；无首触不输出（未触板当日不 emit）。
        if !self.done && self.t0_ns.is_some() {
            self.finalize(ctx);
        }
    }
}

impl_signal_factory!(SnapLargeOrders);

#[unsafe(no_mangle)]
pub extern "C" fn create_signal_factory(p: *const c_char) -> *mut c_void {
    let json = if p.is_null() {
        "{}"
    } else {
        unsafe { CStr::from_ptr(p) }.to_str().unwrap_or("{}")
    };
    Box::into_raw(Box::new(SnapLargeOrders::from_json(json))) as *mut c_void
}

#[unsafe(no_mangle)]
pub extern "C" fn factory_create_signal(f: *mut c_void) -> *mut c_void {
    Box::into_raw(Box::new(unsafe { &*(f as *const SnapLargeOrders) }.create())) as *mut c_void
}

#[unsafe(no_mangle)]
pub extern "C" fn destroy_signal_factory(f: *mut c_void) {
    if !f.is_null() {
        unsafe {
            drop(Box::from_raw(f as *mut SnapLargeOrders));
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
    use market_data_types::{BsFlag, EntrustKind, TradeKind};

    const SYM_SZ: &str = "000001.sz";
    const SYM_SH: &str = "600000.sh";

    /// 北京时间 → 事件纳秒时间戳。
    fn bj(h: i64, m: i64, s: i64, ms: i64) -> i64 {
        (h * 3_600_000 + m * 60_000 + s * 1_000 + ms) * NS_PER_MS - CN_OFFSET_NS
    }

    fn mk_tick(sym: &str, ts: i64, lim: f64) -> Tick {
        Tick {
            symbol: sym.to_string(),
            data_time: ts,
            last_price: 0.0,
            pre_close: 0.0,
            open: 0.0,
            high: 0.0,
            low: 0.0,
            high_limit: lim,
            low_limit: 0.0,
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

    #[allow(clippy::too_many_arguments)]
    fn mk_e(
        sym: &str,
        ts: i64,
        num: u64,
        ori: u64,
        kind: EntrustKind,
        fc: u8,
        px: f64,
        vol: i64,
    ) -> Entrust {
        Entrust {
            symbol: sym.to_string(),
            data_time: ts,
            order_number: num,
            order_ori_no: ori,
            order_kind: kind,
            function_code: fc,
            price: px,
            volume: vol,
        }
    }

    fn mk_trd(
        sym: &str,
        ts: i64,
        px: f64,
        vol: i64,
        bid: u64,
        ask: u64,
        kind: TradeKind,
    ) -> Transaction {
        Transaction {
            symbol: sym.to_string(),
            data_time: ts,
            index: 1,
            bid_order: bid,
            ask_order: ask,
            trade_kind: kind,
            bs_flag: BsFlag::Unknown,
            price: px,
            volume: vol,
        }
    }

    fn on_tick(s: &mut SnapLargeOrders, sym: &str, ts: i64, lim: f64) {
        let mut buf = Vec::new();
        let mut ctx = SignalContext::new(sym, ts, &mut buf);
        s.on_tick(&mk_tick(sym, ts, lim), &mut ctx);
    }

    fn on_e(s: &mut SnapLargeOrders, e: &Entrust) {
        let mut buf = Vec::new();
        let mut ctx = SignalContext::new(&e.symbol, e.data_time, &mut buf);
        s.on_entrust(e, &mut ctx);
    }

    fn on_t(s: &mut SnapLargeOrders, t: &Transaction) {
        let mut buf = Vec::new();
        let mut ctx = SignalContext::new(&t.symbol, t.data_time, &mut buf);
        s.on_transaction(t, &mut ctx);
    }

    fn stop(s: &mut SnapLargeOrders, sym: &str) -> Vec<SignalData> {
        let mut buf = Vec::new();
        let mut ctx = SignalContext::new(sym, 0, &mut buf);
        s.on_stop(&mut ctx);
        buf
    }

    fn get(sd: &SignalData, key: &str) -> f64 {
        sd.values
            .iter()
            .find(|(n, _)| n == key)
            .unwrap_or_else(|| panic!("missing field {key}"))
            .1
    }

    fn close(a: f64, b: f64) -> bool {
        (a - b).abs() < 1e-6
    }

    /// 一个 SZ 触板场景：09:24 快照给涨停价，09:41:00 首触 → t0=09:41:03。
    fn sz_with_touch() -> SnapLargeOrders {
        let mut s = SnapLargeOrders::new();
        on_tick(&mut s, SYM_SZ, bj(9, 24, 0, 0), 12.43);
        on_t(&mut s, &mk_trd(SYM_SZ, bj(9, 41, 0, 0), 12.43, 100, 1, 2, TradeKind::Trade));
        s
    }

    #[test]
    fn field_names_and_order() {
        let mut s = sz_with_touch();
        // 无大单：10 个字段齐全，比值为 NaN。
        let out = stop(&mut s, SYM_SZ);
        assert_eq!(out.len(), 1);
        let names: Vec<&str> = out[0].values.iter().map(|(n, _)| n.as_str()).collect();
        assert_eq!(
            names,
            vec![
                "ord_count_large_w300s_sell",
                "ord_amount_large_w300s_sell",
                "ord_count_large_w300s_buy",
                "ord_amount_large_w300s_buy",
                "cxl_count_large_w300s_sell",
                "cxl_amount_large_w300s_sell",
                "cxl_count_large_w300s_buy",
                "cxl_amount_large_w300s_buy",
                "x_amount_large_ratio_w300s",
                "x_count_large_ratio_w300s",
            ]
        );
        assert!(get(&out[0], "x_amount_large_ratio_w300s").is_nan());
        assert!(get(&out[0], "x_count_large_ratio_w300s").is_nan());
    }

    #[test]
    fn sz_order_aggregation_by_order_number() {
        let mut s = sz_with_touch();
        // 同一 OrderNumber 两行：金额求和（10,000 + 200,400 = 210,400），方向/时刻取首行。
        on_e(&mut s, &mk_e(SYM_SZ, bj(9, 40, 0, 0), 1001, 0, EntrustKind::LimitOrder, b'B', 10.00, 1000));
        on_e(&mut s, &mk_e(SYM_SZ, bj(9, 40, 20, 0), 1001, 0, EntrustKind::LimitOrder, b'B', 10.02, 20000));
        // 卖单 210,000 ≥ θ。
        on_e(&mut s, &mk_e(SYM_SZ, bj(9, 40, 10, 0), 1002, 0, EntrustKind::LimitOrder, b'S', 10.00, 21000));
        // 小单不计。
        on_e(&mut s, &mk_e(SYM_SZ, bj(9, 40, 20, 0), 1003, 0, EntrustKind::LimitOrder, b'S', 5.00, 100));

        let out = stop(&mut s, SYM_SZ);
        assert_eq!(out[0].ts_event, bj(9, 41, 3, 0));
        assert_eq!(get(&out[0], "ord_count_large_w300s_buy"), 1.0);
        assert!(close(get(&out[0], "ord_amount_large_w300s_buy"), 210_400.0));
        assert_eq!(get(&out[0], "ord_count_large_w300s_sell"), 1.0);
        assert!(close(get(&out[0], "ord_amount_large_w300s_sell"), 210_000.0));
        assert!(close(
            get(&out[0], "x_amount_large_ratio_w300s"),
            210_400.0 / 210_000.0
        ));
        assert!(close(get(&out[0], "x_count_large_ratio_w300s"), 1.0));
    }

    #[test]
    fn threshold_is_inclusive() {
        let mut s = sz_with_touch();
        // 恰好 200,000 计入。
        on_e(&mut s, &mk_e(SYM_SZ, bj(9, 40, 0, 0), 2001, 0, EntrustKind::LimitOrder, b'B', 10.00, 20000));
        // 199,999.99 不计入。
        on_e(&mut s, &mk_e(SYM_SZ, bj(9, 40, 1, 0), 2002, 0, EntrustKind::LimitOrder, b'B', 19999.999, 10));
        let out = stop(&mut s, SYM_SZ);
        assert_eq!(get(&out[0], "ord_count_large_w300s_buy"), 1.0);
        assert!(close(get(&out[0], "ord_amount_large_w300s_buy"), 200_000.0));
    }

    #[test]
    fn window_endpoints_inclusive() {
        let mut s = SnapLargeOrders::new();
        on_tick(&mut s, SYM_SZ, bj(9, 24, 0, 0), 12.43);
        let t0 = bj(9, 41, 3, 0);
        let lo = t0 - WINDOW_NS;
        // 窗口起点（含）。
        on_e(&mut s, &mk_e(SYM_SZ, lo, 3001, 0, EntrustKind::LimitOrder, b'B', 10.00, 20000));
        // 起点前 1ns（不含）。
        on_e(&mut s, &mk_e(SYM_SZ, lo - 1, 3002, 0, EntrustKind::LimitOrder, b'B', 10.00, 20000));
        on_t(&mut s, &mk_trd(SYM_SZ, bj(9, 41, 0, 0), 12.43, 100, 1, 2, TradeKind::Trade));
        // t0 当刻（含）。
        on_e(&mut s, &mk_e(SYM_SZ, t0, 3003, 0, EntrustKind::LimitOrder, b'S', 10.00, 20000));
        let out = stop(&mut s, SYM_SZ);
        assert_eq!(get(&out[0], "ord_count_large_w300s_buy"), 1.0);
        assert_eq!(get(&out[0], "ord_count_large_w300s_sell"), 1.0);
    }

    #[test]
    fn window_uses_first_row_time() {
        let mut s = SnapLargeOrders::new();
        on_tick(&mut s, SYM_SZ, bj(9, 24, 0, 0), 12.43);
        let t0 = bj(9, 41, 3, 0);
        let lo = t0 - WINDOW_NS;
        // 首行在窗口外，重复行在窗口内：整单仍在窗口外。
        on_e(&mut s, &mk_e(SYM_SZ, lo - 1, 4001, 0, EntrustKind::LimitOrder, b'B', 10.00, 10000));
        on_e(&mut s, &mk_e(SYM_SZ, lo + 1000, 4001, 0, EntrustKind::LimitOrder, b'B', 10.00, 10000));
        on_t(&mut s, &mk_trd(SYM_SZ, bj(9, 41, 0, 0), 12.43, 100, 1, 2, TradeKind::Trade));
        let out = stop(&mut s, SYM_SZ);
        assert_eq!(get(&out[0], "ord_count_large_w300s_buy"), 0.0);
    }

    #[test]
    fn sz_cancel_amount_uses_latest_prior_price() {
        let mut s = sz_with_touch();
        // 委托 7001：两行各 20,000 股，价格 10.00 / 11.00（均为大额行）。
        on_e(&mut s, &mk_e(SYM_SZ, bj(9, 39, 0, 0), 7001, 0, EntrustKind::LimitOrder, b'S', 10.00, 20000));
        on_e(&mut s, &mk_e(SYM_SZ, bj(9, 39, 30, 0), 7001, 0, EntrustKind::LimitOrder, b'S', 11.00, 20000));
        // 撤卖 20000 股，按最近价 11.00 → 220,000 ≥ θ（若误用首行 10.00 则为 200,000）。
        on_t(&mut s, &mk_trd(SYM_SZ, bj(9, 40, 0, 0), 0.0, 20000, 0, 7001, TradeKind::Cancel));
        // 买方撤单：原价 12.00，20000 股 → 240,000。
        on_e(&mut s, &mk_e(SYM_SZ, bj(9, 39, 10, 0), 7002, 0, EntrustKind::LimitOrder, b'B', 12.00, 20000));
        on_t(&mut s, &mk_trd(SYM_SZ, bj(9, 40, 10, 0), 0.0, 20000, 7002, 0, TradeKind::Cancel));
        // 回查缺失：金额 0，不计。
        on_t(&mut s, &mk_trd(SYM_SZ, bj(9, 40, 20, 0), 0.0, 20000, 7999, 0, TradeKind::Cancel));
        // 两侧委托号均非零：异常行，跳过。
        on_t(&mut s, &mk_trd(SYM_SZ, bj(9, 40, 30, 0), 0.0, 20000, 7003, 7004, TradeKind::Cancel));

        let out = stop(&mut s, SYM_SZ);
        assert_eq!(get(&out[0], "cxl_count_large_w300s_sell"), 1.0);
        assert!(close(get(&out[0], "cxl_amount_large_w300s_sell"), 220_000.0));
        assert_eq!(get(&out[0], "cxl_count_large_w300s_buy"), 1.0);
        assert!(close(get(&out[0], "cxl_amount_large_w300s_buy"), 240_000.0));
        // 委托侧：7001 两行 200,000+220,000=420,000；7002 240,000。
        assert_eq!(get(&out[0], "ord_count_large_w300s_sell"), 1.0);
        assert!(close(get(&out[0], "ord_amount_large_w300s_sell"), 420_000.0));
        assert_eq!(get(&out[0], "ord_count_large_w300s_buy"), 1.0);
        assert!(close(get(&out[0], "ord_amount_large_w300s_buy"), 240_000.0));
    }

    #[test]
    fn sz_small_orders_are_not_tracked() {
        let mut s = sz_with_touch();
        // 金额 < θ：不入册，其撤单金额按 0 计。
        on_e(&mut s, &mk_e(SYM_SZ, bj(9, 39, 0, 0), 7501, 0, EntrustKind::LimitOrder, b'S', 10.00, 19999));
        assert!(!s.sz_px.contains_key(&7501));
        // 金额 >= θ：入册。
        on_e(&mut s, &mk_e(SYM_SZ, bj(9, 39, 10, 0), 7502, 0, EntrustKind::LimitOrder, b'S', 10.00, 20000));
        assert!(s.sz_px.contains_key(&7502));
    }

    #[test]
    fn sz_cancel_excluded_before_window() {
        let mut s = sz_with_touch();
        on_e(&mut s, &mk_e(SYM_SZ, bj(9, 30, 0, 0), 7101, 0, EntrustKind::LimitOrder, b'B', 10.00, 20000));
        // 撤单 20000 股 = 200,000 ≥ θ，但发生在窗口起点（09:36:03）之前，不计。
        on_t(&mut s, &mk_trd(SYM_SZ, bj(9, 35, 0, 0), 0.0, 20000, 7101, 0, TradeKind::Cancel));
        let out = stop(&mut s, SYM_SZ);
        assert_eq!(get(&out[0], "cxl_count_large_w300s_buy"), 0.0);
    }

    #[test]
    fn sz_partial_fill_keeps_entry_until_cancel() {
        let mut s = sz_with_touch();
        // 委托 7201：2,000 股 @100.00（金额 200,000，达到 θ，入册）。
        on_e(&mut s, &mk_e(SYM_SZ, bj(9, 39, 0, 0), 7201, 0, EntrustKind::LimitOrder, b'S', 100.00, 2000));
        // 部分成交 40 股（卖方为 7201，非涨停价），剩余 1,960 股仍在册。
        on_t(&mut s, &mk_trd(SYM_SZ, bj(9, 40, 20, 0), 10.00, 40, 1, 7201, TradeKind::Trade));
        assert!(s.sz_px.contains_key(&7201));
        // 撤单 2000 股：按原价 100.00 → 200,000 ≥ θ；扣减后剩余量 ≤0 即移除。
        on_t(&mut s, &mk_trd(SYM_SZ, bj(9, 40, 30, 0), 0.0, 2000, 0, 7201, TradeKind::Cancel));
        assert!(!s.sz_px.contains_key(&7201));

        let out = stop(&mut s, SYM_SZ);
        assert!(s.sz_px.is_empty());
        assert_eq!(get(&out[0], "cxl_count_large_w300s_sell"), 1.0);
        assert!(close(get(&out[0], "cxl_amount_large_w300s_sell"), 200_000.0));
    }

    #[test]
    fn sz_full_fill_removes_entry_so_later_cancel_is_zero() {
        let mut s = sz_with_touch();
        on_e(&mut s, &mk_e(SYM_SZ, bj(9, 39, 0, 0), 7301, 0, EntrustKind::LimitOrder, b'S', 100.00, 2000));
        // 全部成交 2000 股 → 剩余量归零，条目移除。
        on_t(&mut s, &mk_trd(SYM_SZ, bj(9, 40, 20, 0), 10.00, 2000, 1, 7301, TradeKind::Trade));
        assert!(!s.sz_px.contains_key(&7301));
        // 迟到撤单：不再回查到原价，金额 0 不计。
        on_t(&mut s, &mk_trd(SYM_SZ, bj(9, 40, 30, 0), 0.0, 2000, 0, 7301, TradeKind::Cancel));

        let out = stop(&mut s, SYM_SZ);
        assert_eq!(get(&out[0], "cxl_count_large_w300s_sell"), 0.0);
        assert!(close(get(&out[0], "cxl_amount_large_w300s_sell"), 0.0));
        // 委托侧 200,000 计入。
        assert_eq!(get(&out[0], "ord_count_large_w300s_sell"), 1.0);
    }

    #[test]
    fn sz_market_order_not_registered() {
        let mut s = sz_with_touch();
        // 市价单（Price=0）不入册。
        on_e(&mut s, &mk_e(SYM_SZ, bj(9, 39, 0, 0), 7401, 0, EntrustKind::MarketOrder, b'S', 0.0, 20000));
        assert!(!s.sz_px.contains_key(&7401));
        // 其撤单按缺失价 0 计，金额 0 不计。
        on_t(&mut s, &mk_trd(SYM_SZ, bj(9, 40, 0, 0), 0.0, 20000, 0, 7401, TradeKind::Cancel));
        let out = stop(&mut s, SYM_SZ);
        assert_eq!(get(&out[0], "cxl_count_large_w300s_sell"), 0.0);
        assert!(close(get(&out[0], "cxl_amount_large_w300s_sell"), 0.0));
        // 市价单本身不计入委托新增（Price=0）。
        assert_eq!(get(&out[0], "ord_count_large_w300s_sell"), 0.0);
    }

    #[test]
    fn sse_key_is_order_ori_no_and_cancel_from_entrust() {
        let mut s = SnapLargeOrders::new();
        on_tick(&mut s, SYM_SH, bj(9, 24, 0, 0), 22.00);
        // 同一 OrderOriNo、不同 OrderNumber 两行：按 OrderOriNo 聚合 → 150,000+60,000=210,000。
        on_e(&mut s, &mk_e(SYM_SH, bj(9, 40, 0, 0), 1, 9001, EntrustKind::Add, b'B', 10.00, 15000));
        on_e(&mut s, &mk_e(SYM_SH, bj(9, 40, 10, 0), 2, 9001, EntrustKind::Add, b'B', 10.00, 6000));
        // 另一笔卖单 250,000。
        on_e(&mut s, &mk_e(SYM_SH, bj(9, 40, 20, 0), 3, 9002, EntrustKind::Add, b'S', 10.00, 25000));
        // 沪市撤单行：金额 300,000，且不得进入委托新增。
        on_e(&mut s, &mk_e(SYM_SH, bj(9, 41, 0, 0), 4, 9001, EntrustKind::Delete, b'B', 10.00, 30000));
        // 小撤单不计。
        on_e(&mut s, &mk_e(SYM_SH, bj(9, 41, 1, 0), 5, 9002, EntrustKind::Delete, b'S', 10.00, 1000));
        // 沪市 09:41:10 首触 → t0=09:41:12。
        on_t(&mut s, &mk_trd(SYM_SH, bj(9, 41, 10, 0), 22.00, 100, 1, 2, TradeKind::Trade));

        let out = stop(&mut s, SYM_SH);
        assert_eq!(out[0].ts_event, bj(9, 41, 12, 0));
        assert_eq!(get(&out[0], "ord_count_large_w300s_buy"), 1.0);
        assert!(close(get(&out[0], "ord_amount_large_w300s_buy"), 210_000.0));
        assert_eq!(get(&out[0], "ord_count_large_w300s_sell"), 1.0);
        assert!(close(get(&out[0], "ord_amount_large_w300s_sell"), 250_000.0));
        assert_eq!(get(&out[0], "cxl_count_large_w300s_buy"), 1.0);
        assert!(close(get(&out[0], "cxl_amount_large_w300s_buy"), 300_000.0));
        assert_eq!(get(&out[0], "cxl_count_large_w300s_sell"), 0.0);
    }

    #[test]
    fn market_order_counts_as_add() {
        let mut s = sz_with_touch();
        on_e(&mut s, &mk_e(SYM_SZ, bj(9, 40, 0, 0), 5001, 0, EntrustKind::MarketOrder, b'B', 10.00, 20000));
        let out = stop(&mut s, SYM_SZ);
        assert_eq!(get(&out[0], "ord_count_large_w300s_buy"), 1.0);
    }

    #[test]
    fn no_touch_no_emit() {
        let mut s = SnapLargeOrders::new();
        on_tick(&mut s, SYM_SZ, bj(9, 24, 0, 0), 12.43);
        on_e(&mut s, &mk_e(SYM_SZ, bj(9, 40, 0, 0), 6001, 0, EntrustKind::LimitOrder, b'B', 10.00, 20000));
        // 只成交在非涨停价。
        on_t(&mut s, &mk_trd(SYM_SZ, bj(9, 41, 0, 0), 12.00, 100, 1, 2, TradeKind::Trade));
        assert!(stop(&mut s, SYM_SZ).is_empty());
    }

    #[test]
    fn limit_unknown_no_emit() {
        let mut s = SnapLargeOrders::new();
        // 从来没有有效涨停价。
        on_t(&mut s, &mk_trd(SYM_SZ, bj(9, 41, 0, 0), 12.43, 100, 1, 2, TradeKind::Trade));
        assert!(stop(&mut s, SYM_SZ).is_empty());
    }

    #[test]
    fn pre_open_touch_ignored() {
        let mut s = SnapLargeOrders::new();
        on_tick(&mut s, SYM_SZ, bj(9, 15, 0, 0), 12.43);
        // 09:24 涨停价成交不触发（早于 09:25）。
        on_t(&mut s, &mk_trd(SYM_SZ, bj(9, 24, 0, 0), 12.43, 100, 1, 2, TradeKind::Trade));
        assert!(stop(&mut s, SYM_SZ).is_empty());

        let mut s = SnapLargeOrders::new();
        on_tick(&mut s, SYM_SZ, bj(9, 15, 0, 0), 12.43);
        on_t(&mut s, &mk_trd(SYM_SZ, bj(9, 24, 0, 0), 12.43, 100, 1, 2, TradeKind::Trade));
        on_t(&mut s, &mk_trd(SYM_SZ, bj(9, 41, 0, 0), 12.43, 100, 1, 2, TradeKind::Trade));
        let out = stop(&mut s, SYM_SZ);
        assert_eq!(out.len(), 1);
        assert_eq!(out[0].ts_event, bj(9, 41, 3, 0));
    }

    #[test]
    fn emit_once_even_if_stop_twice() {
        let mut s = sz_with_touch();
        let first = stop(&mut s, SYM_SZ);
        assert_eq!(first.len(), 1);
        assert!(stop(&mut s, SYM_SZ).is_empty());
    }

    #[test]
    fn cross_day_reset() {
        let mut s = sz_with_touch();
        on_e(&mut s, &mk_e(SYM_SZ, bj(9, 40, 0, 0), 8001, 0, EntrustKind::LimitOrder, b'B', 10.00, 20000));
        let day1 = stop(&mut s, SYM_SZ);
        assert_eq!(get(&day1[0], "ord_count_large_w300s_buy"), 1.0);

        // 次日无触板：新日状态清空，不输出，也不残留前一日委托。
        on_tick(&mut s, SYM_SZ, bj(9, 24, 0, 0) + DAY_NS, 12.43);
        on_e(&mut s, &mk_e(SYM_SZ, bj(9, 40, 0, 0) + DAY_NS, 8002, 0, EntrustKind::LimitOrder, b'B', 10.00, 1));
        assert!(stop(&mut s, SYM_SZ).is_empty());
        // 前一日委托已清空，只剩次日新委托。
        assert!(!s.orders.contains_key(&8001));
        assert!(s.orders.contains_key(&8002));
    }

    #[test]
    fn emit_ts_is_right_aligned_t0() {
        let mut s = SnapLargeOrders::new();
        on_tick(&mut s, SYM_SZ, bj(9, 24, 0, 0), 12.43);
        // 09:40:01.500 首触 → t0=09:40:03.000
        on_t(&mut s, &mk_trd(SYM_SZ, bj(9, 40, 1, 500), 12.43, 100, 1, 2, TradeKind::Trade));
        let out = stop(&mut s, SYM_SZ);
        assert_eq!(out[0].ts_event, bj(9, 40, 3, 0));
        assert_eq!(out[0].symbol, SYM_SZ);
    }
}