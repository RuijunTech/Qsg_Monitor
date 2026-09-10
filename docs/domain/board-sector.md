# 板块与题材数据源

> 本文档定义 Qsg_Monitor 接入的两个板块/题材数据源：
> 通达信概念（Tushare `tdx_index`/`tdx_member`）和开盘啦题材（Tushare `kpl_concept_cons`）。
> 两者互补使用，共同支撑触板股票的板块归属和驱动逻辑识别。

---

## 一、概览对比

| 维度 | 通达信概念（TDX） | 开盘啦题材（KPL）|
|---|---|---|
| Tushare 接口 | `tdx_index` / `tdx_member` | `kpl_concept_cons` |
| 数据规模 | 1,000 个板块，平均每板块 131 只股票 | 每日 46–53 个题材，约 2,000 只股票 |
| 更新频率 | 低频（板块成员相对稳定）| **每日更新**（按当日热点动态调整）|
| 股票↔板块关系 | 一只股票通常属于**多个**板块（重叠度高）| 一只股票通常属于**1–2 个**题材（精准）|
| 板块类型 | 概念板块 / 行业板块 / 风格板块 / 地区板块 | 仅当日热点题材（动态，含详细描述）|
| 适用场景 | 股票行业归属、板块全景分析 | **触板股票题材识别**、驱动逻辑解释 |

**核心差异**：通达信覆盖全面但重叠多，适合静态行业归属；开盘啦只收录当日有热度的题材，精准但仅覆盖约 70% 的触板股。

---

## 二、通达信概念数据源

### 2.1 板块列表（`tdx_index`）

| 字段 | 类型 | 含义 |
|---|---|---|
| `ts_code` | str | 板块代码，格式 `880xxx.TDX` |
| `trade_date` | str | 数据日期 |
| `name` | str | 板块名称，如"光刻机"、"酒店餐饮" |
| `idx_type` | str | 板块类型：`概念板块` / `行业板块` / `风格板块` / `地区板块` |
| `idx_count` | int | 成分股数量（1–1048，均值 131）|
| `total_mv` | float | 总市值（亿元）|
| `float_mv` | float | 流通市值（亿元）|

**板块类型分布**（共 1,000 个）：
- 概念板块：552 个（55%）
- 风格板块：266 个（27%）
- 行业板块：118 个（12%）
- 地区板块：64 个（6%）

### 2.2 成分股（`tdx_member`）

| 字段 | 类型 | 含义 |
|---|---|---|
| `ts_code` | str | 板块代码 |
| `trade_date` | str | 数据日期 |
| `con_code` | str | 成分股代码（ts_code 格式，如 `000523.SZ`）|
| `con_name` | str | 成分股名称 |

### 2.3 查询示例

```python
import httpx

TOKEN = ...

def fetch_tdx_index():
    """获取所有通达信板块列表。"""
    resp = httpx.post("https://api.tushare.pro", json={
        "api_name": "tdx_index", "token": TOKEN,
        "params": {}, "fields": "ts_code,name,idx_type,idx_count,float_mv"
    }, timeout=15)
    data = resp.json()["data"]
    return [dict(zip(data["fields"], row)) for row in data["items"]]


def fetch_tdx_member(ts_code: str):
    """获取指定板块的成分股列表。"""
    resp = httpx.post("https://api.tushare.pro", json={
        "api_name": "tdx_member", "token": TOKEN,
        "params": {"ts_code": ts_code},
        "fields": "ts_code,con_code,con_name,trade_date"
    }, timeout=15)
    data = resp.json()["data"]
    return [dict(zip(data["fields"], row)) for row in data["items"]]
```

### 2.4 多对多关系处理

一只股票可以同时属于多个通达信板块（实测：多数触板股属于 2–5 个板块）。

**推荐使用方式**：
- 按 `idx_type='行业板块'` 确定股票的基础行业归属（相对稳定）
- 按 `idx_type='概念板块'` 识别股票的热点题材（较多重叠）
- 用 `float_mv`（流通市值）衡量板块强弱

**_Avoid_**：
- 不要直接用通达信板块数量来判断"该股属于哪个热点"——一只股票可能属于 10+ 个概念板块，无法快速定位核心驱动
- 不要把 `idx_count`（成分股数量）当作板块质量指标——小成分股板块可能更纯粹

---

## 三、开盘啦题材数据源

### 3.1 成分股（`kpl_concept_cons`）

| 字段 | 类型 | 含义 |
|---|---|---|
| `ts_code` | str | 题材代码，格式 `000xxx.KP` |
| `name` | str | 题材名称，如"AI硬件"、"农业种植"、"金属铜" |
| `con_code` | str | 成分股代码（ts_code 格式）|
| `con_name` | str | 成分股名称 |
| `trade_date` | str | 数据日期（每日动态更新）|
| `desc` | str | **股票与题材的关联描述**（1–3句话，解释为何入选，可直接展示给用户）|
| `hot_num` | int | 热度值（越高越热，反映市场关注度）|

### 3.2 数据特征（基于 20260909/20260910 实测）

| 指标 | 数值 |
|---|---|
| 每日题材数 | 46–53 个 |
| 每日覆盖股票数 | ~2,000–2,100 只 |
| 平均每题材成分股数 | 57–65 只 |
| **单股票从属题材数分布** | |
| 1 个题材（最多见）| ~70%（1,448/2,071）|
| 2 个题材 | ~21% |
| 3 个题材 | ~6% |
| ≥4 个题材（少见）| ~3% |

**结论**：约 70% 的股票当日只属于 1 个题材，是通达信概念的有效补充。

### 3.3 热度最高题材（20260910 实测）

| 题材 | 成分股数 | 总热度 |
|---|---|---|
| AI硬件（000025.KP）| 382 只 | 552,539 |
| 电力（000229.KP）| 217 只 | 254,391 |
| 地方国资（000365.KP）| 346 只 | 201,510 |
| 农业种植（000400.KP）| 41 只 | 128,051 |
| 光纤（000257.KP）| 42 只 | 93,410 |

### 3.4 查询示例

```python
def fetch_kpl_topics(trade_date: str) -> list[dict]:
    """获取指定交易日的开盘啦题材成分股。"""
    resp = httpx.post("https://api.tushare.pro", json={
        "api_name": "kpl_concept_cons", "token": TOKEN,
        "params": {"trade_date": trade_date},
        "fields": "ts_code,name,con_code,con_name,desc,hot_num"
    }, timeout=15)
    data = resp.json()["data"]
    return [dict(zip(data["fields"], row)) for row in data["items"]]


def get_stock_topics(con_code: str, trade_date: str) -> list[dict]:
    """
    给定股票代码和日期，返回该股票当日所属题材列表。
    con_code: ts_code 格式，如 '000523.SZ'
    返回按 hot_num 降序排列。
    """
    rows = fetch_kpl_topics(trade_date)
    topics = [r for r in rows if r["con_code"] == con_code]
    return sorted(topics, key=lambda x: x.get("hot_num") or 0, reverse=True)
```

---

## 四、触板股票板块识别推荐策略

结合两个数据源，按以下优先级识别触板股票的板块/题材：

### 第一优先：开盘啦题材（当日数据）

```python
# 1. 查当日题材（精准，有描述）
topics = get_stock_topics(ts_code, today)
if topics:
    # 取热度最高的题材作为主题材
    primary_topic = topics[0]
    display_name  = primary_topic["name"]
    display_desc  = primary_topic["desc"]   # 直接展示给用户
    display_hot   = primary_topic["hot_num"]
```

### 第二优先：event-stocks-3d 新闻关联

```python
# 2. 查历史新闻（见 event-news.md）
news = get_events_for_stock(code, today)
if news:
    # 从 reason 字段获取关联逻辑
    ...
```

### 第三优先：通达信行业板块（静态兜底）

```python
# 3. 查通达信行业板块（idx_type='行业板块'）
# 从预加载的 tdx_member 倒排索引查询
industry = tdx_stock_industry.get(ts_code, "未知行业")
```

### 覆盖率参考（20260910 触板 62 只）

| 数据源 | 覆盖只数 | 覆盖率 |
|---|---|---|
| 开盘啦题材（当日）| 约 32 只 | ~52% |
| event-stocks-3d 新闻（历史）| 32 只 | 52% |
| 两者合并覆盖 | ~45 只 | ~73% |
| 通达信行业板块（兜底）| 接近 100% | ~100% |

---

## 五、_Avoid_

- ❌ 用通达信概念板块直接展示"该股属于哪个板块"——一只股票可能属于 10+ 个概念，无法精准定位
- ❌ 假设开盘啦题材每天覆盖所有股票——每日仅覆盖约 2,000 只，约 30% 的触板股当日无题材关联
- ❌ 把开盘啦 `hot_num` 当作绝对热度比较——不同题材规模差异很大（8–382 只），应在同一题材内比较
- ❌ 不考虑 `desc` 字段——该字段直接解释了股票与题材的关联逻辑，是用户最需要的信息，应优先展示
- ✅ 开盘啦作为当日精准题材标签，通达信作为行业归属兜底，两者互补使用
