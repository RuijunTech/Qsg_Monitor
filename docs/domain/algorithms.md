# 计算方法与指标定义

> 本文档定义各指标的具体计算公式和判定逻辑，是开发实现的直接依据。
> 概念含义见 market-concepts.md 和 board-concepts.md，字段来源见 data-sources.md。

---

## 时段判断

**必须使用 tick 的 `time` 字段，禁止使用本地系统时间。**

```python
def get_session(tick_time: str) -> str:
    """根据 tick 时间戳判断所处交易时段。
    tick_time 格式：'HH:MM:SS.mmm'
    """
    t = tick_time[:8]  # 取 HH:MM:SS
    if   '09:15:00' <= t < '09:20:00': return 'auction_early'    # 集合竞价（可撤单）
    elif '09:20:00' <= t < '09:25:00': return 'auction_lock'     # 集合竞价（不可撤单）
    elif '09:25:00' <= t < '09:30:00': return 'auction_gap'      # 竞价结束等待开盘
    elif '09:30:00' <= t < '11:30:00': return 'continuous_am'    # 早盘连续竞价
    elif '11:30:00' <= t < '13:00:00': return 'break'            # 午间休市
    elif '13:00:00' <= t < '14:57:00': return 'continuous_pm'    # 午后连续竞价
    elif '14:57:00' <= t <= '15:00:00': return 'auction_close'   # 收盘集合竞价
    else: return 'unknown'

# 连续竞价时段（有成交）
def is_continuous(tick_time: str) -> bool:
    return get_session(tick_time) in ('continuous_am', 'continuous_pm')

# 集合竞价时段（无成交）
def is_auction(tick_time: str) -> bool:
    return get_session(tick_time).startswith('auction')
```

---

## 涨跌停价格缓存

**原则：从 tick 读取，当日首次出现时缓存，当日复用。**

```python
# 每只股票的当日涨跌停价缓存
limit_cache: dict[str, tuple[float, float]] = {}  # code -> (upper_limit, lower_limit)

def get_limit_prices(tick) -> tuple[float, float]:
    """获取涨跌停价，优先从缓存读取，首次从 tick 写入缓存。"""
    code = tick.code
    if code not in limit_cache and tick.upper_limit > 0:
        limit_cache[code] = (tick.upper_limit, tick.lower_limit)
    return limit_cache.get(code, (0.0, 0.0))

# 每日开盘前清空缓存
def reset_daily_cache():
    limit_cache.clear()
```

**禁止**：
```python
# ❌ 错误：自行推算涨停价
upper_limit = round(pre_close * 1.1, 2)  # 有进位误差，有除权问题

# ✅ 正确：从 tick 读取
upper_limit = tick.upper_limit
```

---



```
pct_change = (price - pre_close) / pre_close
```

说明：`pre_close` 取 tick 中的 `pre_close` 字段（前日收盘价），不需要额外查询。

### 阈值判断（三条件检测）

```python
PCT_CHANGE_THRESHOLD = 0.08  # 8%

涨幅超8% = pre_close > 0 AND pct_change > PCT_CHANGE_THRESHOLD
```

---

## 状态判定（触板 / 封板 / 炸板 / 首板 / 连板）

```python
# ── 触板 ──────────────────────────────────────────────
def is_touch(price, upper_limit) -> bool:
    return price >= upper_limit

# ── 封板 ──────────────────────────────────────────────
def is_sealed(price, upper_limit, bid_v1) -> bool:
    return price >= upper_limit and bid_v1 > 0

# ── 开盘封板 ───────────────────────────────────────────
def is_open_sealed(tick) -> bool:
    """使用 tick 的 open 字段，不依赖系统时间。"""
    return tick.open >= tick.upper_limit

# ── 炸板（状态机）──────────────────────────────────────
was_sealed: dict[str, bool] = {}  # code -> 上一 tick 是否封板

def detect_zhaban(code, price, upper_limit, bid_v1) -> bool:
    sealed_now = price >= upper_limit and bid_v1 > 0
    zhaban = was_sealed.get(code, False) and not sealed_now
    was_sealed[code] = sealed_now
    return zhaban

# ── 盘中涨停（实时）────────────────────────────────────
def is_intraday_limit(price, upper_limit) -> bool:
    return price >= upper_limit

# ── 收盘涨停（收盘后，Tushare 确认）────────────────────
# Tushare limit_list_d: limit = 'U'
# 等价条件: close == upper_limit

# ── 首板（盘中识别，暂时性）────────────────────────────
def is_first_board_intraday(code: str, price: float, upper_limit: float,
                            prev_limit_up: set[str]) -> bool:
    """
    prev_limit_up: 昨日收盘涨停的 ts_code 集合（来自 Tushare limit_list_d T-1）
    注意：用 to_ts_code(code) 转换为 ts_code 再查询。
    """
    from .codes import to_ts_code
    return price >= upper_limit and to_ts_code(code) not in prev_limit_up

# ── 首板（收盘确认，权威）──────────────────────────────
# Tushare limit_list_d: limit_times == 1 AND limit == 'U'

# ── 连板天数（直接读 Tushare，无需自行计数）────────────
# Tushare limit_list_d: limit_times 字段
# 1=首板, 2=一进二, 3=二进三, N=N-1进N

# ── 盘中板数预判 ────────────────────────────────────────
def board_stage_intraday(code: str, price: float, upper_limit: float,
                         prev_limit_times: dict[str, int]) -> int | None:
    """
    prev_limit_times: 昨日 ts_code -> limit_times 映射
    返回：今日预期板数（昨日板数+1）；若未触板返回 None
    """
    from .codes import to_ts_code
    if price < upper_limit:
        return None
    return prev_limit_times.get(to_ts_code(code), 0) + 1
```

**数据验证（实际数据）**：
```
000523.SZ（红棉股份）：
  20260907: limit='Z'（炸板）→ limit_times 为 None
  20260908: limit_times=1（首板）→ 20260907 未涨停 ✓
  20260909: limit_times=2（一进二）→ 20260908 首板 ✓

000019.SZ（深粮控股）：
  20260909: limit_times=1（首板）→ 前日未涨停 ✓
```

---

## 封单量相关

### 封单量（绝对值）

```
封单量（手）= bid_v1
封单量（股）= bid_v1 × 100
封单市值   = bid_v1 × 100 × price
```

### 封板比例（相对流通盘）

```
封板比例 = bid_v1 × 100 / 流通股本
```

> ⚠️ **待实现**：流通股本数据来源待确定（Tushare `dc_daily` 的 `float_mv / price` 可以估算）。

---

## 板块相关

### 板块涨停家数

```
板块涨停家数 = COUNT(板块成分股 中 今日 limit == 'U' 的股票数)
```

### 板块平均涨幅

```
板块平均涨幅 = MEAN(板块成分股 的 pct_chg)
```

### 板块强弱评分

> ⚠️ **待定义**：以下为候选方案，尚未最终确定，需要根据实际交易经验校准。

**候选方案 A（加权涨停家数）**：
```
板块强弱 = 涨停家数 × 1.0 + 连板家数 × 2.0 + 龙头连板数 × 3.0
```

**候选方案 B（综合评分）**：
```
板块强弱 = 0.4 × 涨停家数占比 + 0.3 × 平均涨幅归一化 + 0.3 × 龙头连板数归一化
```

**候选方案 C（仅看龙头）**：
```
板块强弱 = 龙头的连板天数 × 日涨幅
```

**决策待定**：需要根据实际交易场景讨论后确定。

### 板块分歧度

> ⚠️ **待定义**：以下为候选方案。

```
板块分歧度 = 1 - (涨停家数 / 板块总家数) × (平均涨幅 / 龙头涨幅)
```

分歧度趋近 1 = 高度分歧（龙头涨停但板块整体不动）  
分歧度趋近 0 = 高度一致（板块普涨）

---

## 赚钱效应指数

> ⚠️ **待定义**：以下为候选方案，尚未最终确定。

**候选方案 A（晋级率加权）**：
```
赚钱效应 = MEAN(各连板层级的晋级率，按连板天数加权)
```

**候选方案 B（连板指数）**：
```
连板指数 = SUM(当日各连板股的连板天数) / 全市场股票总数 × 1000
```

**候选方案 C（简单计数）**：
```
赚钱效应分 = 今日涨停家数 × 1 + 今日连板家数 × 2 - 今日炸板家数 × 1
```

---

## 炸板率

```
炸板率 = 炸板家数 / (封板家数 + 炸板家数) × 100%

其中：
  封板家数 = 收盘时 limit == 'U' 的家数
  炸板家数 = 盘中触过涨停但收盘未封板的家数（可用 Tushare open_times > 0 估算）
```

---

## 晋级率

```
晋级率(N板) = 次日成功封板的 N 板股数 / 当日 N 板股总数 × 100%
```

统计口径：
- 分子：昨日 `limit_times = N` 且今日 `limit_times = N+1`
- 分母：昨日 `limit_times = N` 且 `limit = 'U'`

---

## 综合打分（首板/连板）

> ⚠️ **待定义**：综合打分的权重和维度是本项目的核心产品能力，需要根据
> 实际交易回测结果确定。以下为结构性占位，具体数值待讨论。

```
综合打分(0-100) =
    W1 × 连板天数得分        # 越多越高，但高位有风险折扣
  + W2 × 封板力度得分        # 封单量/流通盘比例
  + W3 × 封板时间得分        # 越早封板得分越高
  + W4 × 板块强弱得分        # 所属板块的强弱评分
  + W5 × 市值得分            # 适中市值得分高（50-100亿区间）
  - W6 × 炸板次数惩罚        # 炸板次数越多扣分越多
  - W7 × 风险提示惩罚        # 庄股/爆头风险标记（待实现）
```

**权重待定**：W1~W7 的具体值需要通过历史数据回测校准。

---

## 风险提示识别

> ⚠️ **占位，首版不实现**。识别方法和数据依赖尚未确定。

### 庄股风险
- 识别逻辑：待定（候选：席位集中度分析、日内大单比例等）
- 数据需求：Level2 逐笔数据

### 爆头/狙击风险
- 识别逻辑：待定（候选：封板瞬间大单卖出识别）
- 数据需求：Level2 逐笔数据 + 实时 tick
