# 新闻事件数据源

> 本文档定义 Qsg_Monitor 接入的新闻事件数据源 `event-stocks-3d`，包括字段含义、
> 更新机制、与行情数据的关联方式。
>
> 数据由外部服务 se01 每小时生成，通过 Gitee 仓库分发，本项目只读消费。

---

## 一、数据来源概览

| 项目 | 说明 |
|---|---|
| **Gitee 仓库** | https://gitee.com/hotdata_cj/event-stocks-3d |
| **本地克隆路径** | `/home/huajun/ai_projects/event-stocks-3d/` |
| **NAS 备份路径** | `/nas/event-stocks-cj/` |
| **更新频率** | se01 服务每小时更新一次，工作日盘中更频繁 |
| **更新方式** | `git pull`（仓库本身即数据载体）|
| **主要使用文件** | `02_event_stocks_recent_3d.csv`（最近 3 天事件×个股） |

---

## 二、文件说明

| 文件 | 内容 | 用途 |
|---|---|---|
| `02_event_stocks_recent_3d.csv` | 最近 3 天事件×个股关联，每小时滚动更新 | **主要使用**，与今日触板股关联 |
| `02_event_stocks_since_aug_上半.csv` | 全历史前半：2026-06-25 ～ 2026-08-17 | 历史回溯 |
| `02_event_stocks_since_aug_下半.csv` | 全历史后半：2026-08-18 ～ 2026-09-07 | 历史回溯 |
| `水位.json` | 最新导出元数据（导出时间、行数、日期范围） | 检查数据是否更新 |
| `水位_全历史.json` | 全历史导出元数据 | 备查 |

---

## 三、`02_event_stocks_recent_3d.csv` 字段定义（22 列）

> 文件编码：**UTF-8 BOM**（`\ufeff` 开头），pandas 用 `encoding="utf-8-sig"` 读取。
> 数据结构：一行 = 一个事件 × 一只关联股票（同一事件可有多行，每行对应一只股票）。

| # | 字段名 | 类型 | 含义 |
|---|---|---|---|
| 1 | `calendar_day` | date | 事件日历日期（YYYY-MM-DD），事件发生/更新的交易日 |
| 2 | `main_id` | int | 事件唯一 ID，同一事件的多只股票共享同一 `main_id` |
| 3 | `topic_name` | str | 事件标题，如"精智达签15.76亿存储测试大单" |
| 4 | `heat` | int | 热度分（3–10），反映事件对市场的潜在影响程度，越高越重要 |
| 5 | `if_chance` | int | **机会标记**：`1`=该事件被判定为交易机会，`0`=背景信息 |
| 6 | `topic_update` | datetime | 事件内容最后更新时间 |
| 7 | `paipai_update` | datetime | 排排网关联更新时间 |
| 8 | `event_page` | url | 事件详情页（内网地址，外网不可达）|
| 9 | `code` | str | 关联股票代码，带交易所后缀（如 `300604.SZ`，与 Tushare ts_code 格式一致）|
| 10 | `name` | str | 股票名称 |
| 11 | `star_raw` | str | 星级原始标注（如 `★★★★★`），反映关联紧密度 |
| 12 | `star_score` | float | 星级数值（0.5–5.0），`star_score >= 4` 为核心直接关联 |
| 13 | `assoc_note` | str | 星级说明文字（固定模板）|
| 14 | `direct_core` | str | **核心关联标记**：`Y`=核心直接关联（`star_score >= 4`），`N`=一般关联 |
| 15 | `layer` | str | 产业链层级定位，如"核心设备"、"上游原材料"、"AI基础设施" |
| 16 | `role_tag` | str | 产业链角色：`上游` / `中游` / `下游` / `配套` |
| 17 | `industry1` | str | 申万一级行业，如"电子"、"有色金属" |
| 18 | `industry2` | str | 申万二级行业，如"半导体"、"贵金属" |
| 19 | `market_value` | str | 市值区间，如 `>1000亿元`、`100-500亿元`（部分为 `-`）|
| 20 | `reason` | str | 关联逻辑说明（1–3句话，解释股票与事件的关系）|
| 21 | `stock_calendar` | date | 股票纳入事件关联的日历日期（通常与 `calendar_day` 相同）|
| 22 | `source_links` | str | 新闻来源链接，多条用 `\|` 分隔 |

---

## 四、关键字段业务含义

### `if_chance`（机会标记）
- `1`：事件被判定为**短期交易机会**，对打板策略最有参考价值
- `0`：背景信息或宏观事件，股票关联度存在但不构成直接交易信号
- 实测分布（3天样本）：`0` 占 95.6%，`1` 占 4.4%

### `star_score`（关联星级）
- `>= 4`（★★★★ 及以上）：`direct_core = Y`，核心直接关联，最优先展示
- `3.0–3.5`（★★★）：较强关联，次优先
- `< 3.0`：一般关联或配套标的，谨慎参考

### `heat`（热度）
- 范围 3–10，反映事件的市场影响力
- `>= 7`：重要事件，大概率引发板块联动
- `5–6`：中等热度，需结合其他因素判断
- `<= 4`：低热度，参考价值有限

### `direct_core + star_score` 组合过滤（推荐过滤条件）
```python
# 核心关联 + 机会标记：最强信号
df[(df["direct_core"] == "Y") & (df["if_chance"] == "1")]

# 高星级关联（含机会和背景）
df[df["star_score"] >= 4.0]

# 机会标记 + 中等以上关联
df[(df["if_chance"] == "1") & (df["star_score"] >= 3.0)]
```

---

## 五、代码格式说明

`code` 字段格式与 Tushare `ts_code` **完全一致**（带交易所后缀，如 `300604.SZ`）。

与实时行情 tick 的 6 位纯代码互转：
```python
# ts_code → 6位纯代码（查 tick 数据时使用）
def ts_to_code(ts_code: str) -> str:
    return ts_code.split(".")[0]   # "300604.SZ" → "300604"

# 6位纯代码 → ts_code（查事件数据时使用）
from app.quote.codes import to_ts_code  # 已实现
```

---

## 六、更新机制与数据检查

### 每日更新流程

```bash
# 1. 拉取最新数据
cd /home/huajun/ai_projects/event-stocks-3d
git pull

# 2. 检查是否有更新（读 水位.json）
python3 -c "
import json
w = json.load(open('水位.json', encoding='utf-8'))
print('最新导出时间:', w['exported_at'])
print('日期范围:', w['calendar_start'], '~', w['calendar_end'])
print('事件数:', w['n_topics'], '  行数:', w['n_rows'])
"

# 3. 备份到 NAS（按日期命名）
DATE=$(python3 -c "import json; print(json.load(open('水位.json'))['calendar_end'].replace('-',''))")
cp 02_event_stocks_recent_3d.csv /nas/event-stocks-cj/02_event_stocks_recent_3d_${DATE}.csv
cp 水位.json /nas/event-stocks-cj/水位_${DATE}.json
echo "已备份到 /nas/event-stocks-cj/"
```

### 数据更新判断

用 `水位.json` 的 `exported_at` 或 `ingest_sync_cursor` 字段与上次备份时间比较：

```python
import json
from datetime import datetime

def check_updated(water_path: str, last_backup: str) -> bool:
    """判断数据是否比上次备份更新。last_backup 格式：'2026-09-07 18:00:00'"""
    w = json.load(open(water_path, encoding="utf-8"))
    exported = datetime.strptime(w["exported_at"], "%Y-%m-%d %H:%M:%S")
    last = datetime.strptime(last_backup, "%Y-%m-%d %H:%M:%S")
    return exported > last
```

### NAS 备份命名规范

```
/nas/event-stocks-cj/
├── 02_event_stocks_recent_3d_20260907.csv   ← 按 calendar_end 日期命名
├── 02_event_stocks_recent_3d_20260910.csv
├── 水位_20260907.json
└── 水位_20260910.json
```

---

## 七、与触板股票关联的使用方式

核心逻辑：将今日触板/涨停股票的 `ts_code` 与 `02_event_stocks_recent_3d.csv` 的 `code` 关联，为用户展示"该股票背后有什么新闻事件"。

```python
import pandas as pd
from app.quote.codes import to_ts_code

def get_events_for_stock(code: str, df: pd.DataFrame) -> pd.DataFrame:
    """
    根据 6 位纯代码查询最近 3 天的关联事件。
    返回按 star_score 降序、if_chance 降序排列的事件列表。
    code: 6 位纯代码，如 '300604'
    df: 已加载的 02_event_stocks_recent_3d.csv
    """
    ts = to_ts_code(code)          # '300604' → '300604.SZ'
    matched = df[df["code"] == ts].copy()
    return matched.sort_values(
        ["if_chance", "star_score", "heat"],
        ascending=[False, False, False]
    )[["calendar_day", "topic_name", "heat", "if_chance",
       "star_score", "direct_core", "layer", "reason"]]


def get_stocks_for_event(main_id: str, df: pd.DataFrame) -> pd.DataFrame:
    """根据事件 ID 查询所有关联股票（按星级降序）。"""
    matched = df[df["main_id"] == main_id].copy()
    return matched.sort_values("star_score", ascending=False)
```

### 展示优先级建议

触板股出现时，按以下优先级展示关联事件：

1. `if_chance=1` AND `direct_core=Y`（机会标记 + 核心直接）→ **高亮显示**
2. `if_chance=1` AND `star_score >= 3`（机会标记 + 强关联）→ 普通显示
3. `direct_core=Y`（仅核心关联，无机会标记）→ 参考显示
4. 其他关联 → 折叠/不显示

---

## 八、_Avoid_

- ❌ 用 `calendar_day` 判断"今日事件"——事件可能是昨日/前日发生但今日仍有效，应用最近 3 天全部数据
- ❌ 只看 `if_chance=1` 忽略 `direct_core`——机会标记和直接关联是两个独立维度，需组合判断
- ❌ 假设 `star_score >= 4` 就一定有交易价值——还需结合 `heat`（热度）和当日行情确认
- ❌ 把 `code` 字段直接与 tick 的 6 位代码比较——需通过 `to_ts_code()` 转换或 `ts_to_code()` 反转
- ❌ 不检查 `水位.json` 直接使用 CSV——CSV 可能未更新，应先确认 `exported_at` 是否为最新

---

## 九、重复新闻处理策略

### 两种重复情况

**情况 A：同一事件多版本（`main_id` 不同，`topic_name` 高度相似）**

同一新闻在不同日期被数据源重新分析，产生新的 `main_id`，关联股票和评分可能变化。  
这是数据源的更新机制，**不是转载**，是同一事件的多次独立分析。

**情况 B：文字相近但内容有差异（相似但独立）**

如"财政部向五家险企注资700亿"vs"财政部向大行险企注资约3600亿"——金额/主体不同，视为独立事件。

### 处理规则（已在 SQLite 导入脚本中实现）

| 相似度范围 | 处理方式 |
|---|---|
| ≥ 0.80 | **聚合**：合并为一组，主版本取最早 `calendar_day`（同日取最小 `main_id`） |
| 0.65–0.80 | **打标签**：独立保留，`similar_group_id` 记录疑似相关组 |
| < 0.65 | **独立**：不处理 |

**为什么最早版本是主版本**：最早发布的新闻最接近市场第一反应，交易窗口在当天，后续版本多为更新分析或转载，交易价值已降低。

### SQLite 去重字段说明

| 字段 | 含义 | 示例 |
|---|---|---|
| `primary_main_id` | 所属聚类的主版本 `main_id`；自身为主版本时 = `main_id` | 31309 → 31287 |
| `is_followup` | 1 = 次版本中主版本没有的股票（新增关联）；0 = 其他 | 次版本独有股票标 1 |
| `similar_group_id` | 疑似相关组 ID（格式 `min_id-max_id`）；NULL = 无相似 | `31287-31374` |

### 推荐查询方式

```python
import sqlite3
con = sqlite3.connect("/nas/event-stocks-cj/events.db")

# 1. 只取主版本（去除次版本重复）
df = pd.read_sql(
    "SELECT * FROM event_stocks WHERE main_id = primary_main_id",
    con
)

# 2. 给定股票，查最近3天所有关联事件（含次版本新增）
def get_events(code: str):
    return pd.read_sql(
        """SELECT * FROM event_stocks
           WHERE code = ?
           ORDER BY if_chance DESC, star_score DESC, heat DESC""",
        con, params=(code,)
    )

# 3. 今日机会事件（主版本，高关联度）
def get_opportunities(calendar_day: str):
    return pd.read_sql(
        """SELECT * FROM event_stocks
           WHERE calendar_day = ?
             AND main_id = primary_main_id
             AND if_chance = 1
             AND star_score >= 3.0
           ORDER BY heat DESC, star_score DESC""",
        con, params=(calendar_day,)
    )
```

---

## 十、每日运维命令

```bash
# 检查是否有更新（不导入）
cd /home/huajun/ai_projects/Qsg_Monitor/service
.venv/bin/python ../tools/import_event_stocks.py --check

# 拉取并导入（日常操作）
.venv/bin/python ../tools/import_event_stocks.py

# 跳过 git pull，只导入本地最新 CSV
.venv/bin/python ../tools/import_event_stocks.py --no-pull
```
