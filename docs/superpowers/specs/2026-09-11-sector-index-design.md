# 题材指数 + 股票快查缓存 + 龙头评分 设计方案

- 日期：2026-09-11
- 状态：待批准
- 范围：`service/app/sector/`（新增子包）+ `tools/` + SQLite

---

## 一、背景与目标

在已有的三条件识别和新闻关联基础上，新增三个互相依赖的功能模块：

1. **题材指数**：把开盘啦每日题材编成等权指数，用 tick 实时更新，支持题材强弱比较
2. **股票快查缓存**：盘前预计算每只成分股的历史指标，盘中 tick 更新实时字段，O(1) 查询
3. **龙头评分**：集合竞价期间出"预测龙头"，开盘后每 tick 实时更新题材内排名

---

## 二、数据流总览

```
Tushare（盘前，每日09:00前）
  ├─ kpl_concept_cons(近10天)  → 题材窗口 + 成分股集合
  ├─ daily × 5天               → 历史日频指标缓存（~5550行/次 × 5次）
  ├─ daily_basic × 5天         → 换手率/流通市值缓存
  └─ limit_list_d(近5天)       → 连板天数缓存

/srv/quote 51567 tick（盘中，实时）
  └─→ SectorEngine（per-tick）
        ├─ 更新 realtime_cache（O(1) hash 更新）
        ├─ 更新 index_engine（重算对应题材指数）
        └─ 更新 scoring → 推送 SSE
```

---

## 三、功能一：题材指数

### 3.1 题材窗口

- **来源**：近10个交易日的 `kpl_concept_cons`，去重后取所有出现过的题材
- **规模**：约 192 个题材（10天窗口）
- **生命周期**：当日有该题材 → 活跃；当日无 → 指数停更，保留历史值

### 3.2 指数计算（等权昨收归一）

```
指数(题材K, t) = Σ [price(i,t) / pre_close(i)] / N(K,t)

集合竞价期间 price=0：price(i,t) = bid_p1(i,t)
基点：1.000 = 昨收水平
```

### 3.3 数据结构

```python
@dataclass
class SectorIndex:
    ts_code: str       # "000025.KP"
    name: str
    members: list[str] # 当日成分股
    index_value: float # 基点1.000
    pct_chg: float     # (index_value-1)*100
    last_update: str   # 最后 tick 时间
    active_count: int  # 有效成分股数
    is_active: bool    # 当日是否活跃
```

---

## 四、功能二：股票快查缓存

### 4.1 盘前静态缓存

```python
@dataclass
class StockHistCache:
    ts_code: str
    name: str
    float_mv: float           # 流通市值（万元）
    pct_chg: list[float]      # 近5日涨跌幅 [D-1, D-2, D-3, D-4, D-5]
    amount: list[float]       # 近5日成交金额（万元）
    turnover_rate_f: list[float]  # 近5日换手率（流通）
    lu_days: int              # 昨日连板天数（0=未涨停）
    limit_type: str           # 'U'/'D'/'Z'/''
    # 派生快捷字段
    pct_chg_1d: float
    pct_chg_2d: float         # 近2日累计
    pct_chg_3d: float
    pct_chg_5d: float
    amount_avg_5d: float
    turnover_avg_5d: float
    # 开盘啦题材（当日）
    kpl_topics: list[dict]    # [{ts_code, name, hot_num, desc}]
    # 关联新闻（截至昨日，最近3条）
    recent_news: list[dict]   # [{calendar_day, topic_name, star_score, reason}]
```

**拉取策略**：

```python
for trade_date in last_5_trade_dates:
    daily(trade_date=trade_date)        # ~5550行，全市场
    daily_basic(trade_date=trade_date)  # ~5550行
# 共10次请求，盘前一次性完成
```

### 4.2 盘中实时缓存（per-tick）

```python
@dataclass
class StockRealtime:
    ts_code: str
    price: float
    pct_chg_today: float
    amount_today: float      # 万元
    turnover_today: float    # 估算换手率
    bid_p1: float
    bid_v1: int              # 买一量（股）
    ask_p1: float
    ask_v1: int              # 卖一量（股）
    seal_state: str          # 首封/炸板×N/回封/触板未封/未触板
    first_touch_time: str
    first_seal_time: str
    seal_amount: float       # bid_p1 × bid_v1（元）
    high_today: float
    is_touched: bool
    upper_limit: float
    session: str             # auction/continuous/break
```

### 4.3 查询接口（O(1)）

```python
def get_stock(ts_code: str) -> dict:
    return {**hist_cache[ts_code], **realtime_cache[ts_code]}
```

---

## 五、功能三：龙头评分

### 5.1 评分维度（初版，权重可调）

| 维度 | 字段 | 类型 | 初始权重 |
|---|---|---|---|
| D1 当日涨跌幅 | pct_chg_today | 实时 | 1.0 |
| D2 当日成交金额 | amount_today | 实时 | 1.0 |
| D3 当日换手率 | turnover_today | 实时 | 0.5 |
| D4 封单金额 | seal_amount | 实时 | 1.5 |
| D5 首次触板时间 | first_touch_time | 实时 | 2.0 |
| D6 封板状态 | seal_state | 实时 | 2.0 |
| D7 连板天数 | lu_days | 静态 | 1.5 |
| D8 昨日涨跌幅 | pct_chg_1d | 静态 | 0.5 |
| D9 近3日累计 | pct_chg_3d | 静态 | 0.5 |
| D10 近5日累计 | pct_chg_5d | 静态 | 0.5 |
| D11 近5日成交趋势 | amount斜率 | 静态 | 0.5 |
| D12 流通市值（反向）| float_mv | 静态 | 0.5 |

所有维度在**题材内部**归一化到 [0,1]，加权求和。

### 5.2 集合竞价预测（9:15–9:25）

```python
def auction_score(rt: dict, hist: dict) -> float:
    bid_p1 = rt["bid_p1"]
    pre_close = rt.get("pre_close", 1)
    bid_v1 = rt["bid_v1"]
    ask_v1 = rt["ask_v1"]

    pred_pct = (bid_p1 / pre_close - 1) * 100 if pre_close > 0 else 0
    total = bid_v1 + ask_v1
    buy_ratio = bid_v1 / total if total > 0 else 0.5
    is_limit = bid_p1 >= rt.get("upper_limit", 1e9)

    score = pred_pct * buy_ratio * (1 + 0.5 * hist["lu_days"])
    if is_limit:
        score *= 2.0  # 竞价封板加成
    return score
```

### 5.3 评分结果

```python
@dataclass
class SectorRanking:
    ts_code: str       # 题材代码
    con_code: str      # 股票代码
    name: str
    score: float
    rank: int          # 1=龙头
    score_detail: dict # 各维度得分，供调试/用户调权
    is_auction: bool   # True=竞价预测
    updated_at: str
```

---

## 六、模块结构

```
service/app/sector/
├── __init__.py
├── models.py          # 数据类定义
├── topic_window.py    # 近10天题材窗口管理
├── hist_cache.py      # 盘前静态缓存（Tushare拉取）
├── realtime.py        # 盘中实时字段更新（per-tick）
├── index_engine.py    # 题材指数计算
├── scoring.py         # 龙头评分（竞价+实时）
├── router.py          # FastAPI路由
└── store.py           # SQLite持久化

/nas/qsg_monitor/sector.db：
  sector_index_history    -- 每分钟指数快照
  sector_ranking_snapshot -- 关键时刻龙头排名（9:20/9:25/9:30/10:00/...）
```

---

## 七、API

```
GET  /sector/topics              # 当日活跃题材列表（指数值/涨跌幅/成分股数）
GET  /sector/topics/{ts_code}    # 单题材：指数走势 + 成分股 + 龙头排名
GET  /sector/stock/{ts_code}     # 单股票：题材 + 新闻 + 历史指标 + 实时
SSE  /sector/stream              # 实时：指数更新 + 排名变化
```

---

## 八、每日初始化流程

```
09:00前：
  1. git pull + import_event_stocks.py
  2. kpl_concept_cons(近10天) → 题材窗口
  3. kpl_concept_cons(今日)   → 活跃标记 + 当日成分股
  4. daily × 5天              → hist_cache
  5. daily_basic × 5天        → 换手率/市值
  6. limit_list_d(昨日)       → 连板数据
  7. events.db                → 关联新闻
  8. 全部写内存dict + SQLite

09:15：
  9. 连接51567，开始 per-tick 处理
```

---

## 九、待确认（4个问题）

**Q1 评分时机**：每 tick 重算整题材排名（最高频，但400只成分股每tick都算），还是**每秒汇总**一次（更稳定）？

**Q2 SSE推送频率**：指数推送——每 tick / 每5秒 / 每分钟？

**Q3 用户权重**：D1~D12 的权重——系统全局一套（简单），还是每个用户可以独立调整（需要权重存储和用户绑定）？

**Q4 前端走势图**：需要展示题材指数的盘中走势折线图吗？需要则存1分钟K线（已在 sector_index_history 表设计）。
