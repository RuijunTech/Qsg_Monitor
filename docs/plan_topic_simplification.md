# 题材板块精简实施计划

> Issue: #46 | 创建时间: 2026-09-13

## 问题描述

当前 `concept_name` 字段包含多个概念用 `/` 连接（如 "华为海思/国产芯片/芯片概念"），导致：
1. 题材列过宽，不易阅读和筛选
2. 一只股票挂太多概念，难以快速识别**核心题材**
3. 前端列表展示冗余信息过多

## 目标

为每只股票提取 **1-2 个最关联概念**（核心题材），供列表展示和筛选使用，同时保留完整概念列表供详情查看。

## 数据源调研结果

### 现有数据源（TopicWindow）

当前已包含三个数据源：
1. **KPL**（Key Price Level，关键价位题材）
2. **THS Concept**（同花顺概念板块）
3. **THS Industry**（同花顺行业板块）

### tdx_member 调研结论

- `/srv/tushare_db` 中**不存在** `tdx_member` 表
- 通达信板块数据不适合作为题材精简的主数据源（通达信偏行业分类，而非热点题材）
- **决策**：无需引入新数据源，基于现有 TopicWindow 数据进行精简

## 技术方案

### 1. 核心设计：TopicScorer 评分器

设计一个评分函数，为每个概念打分（0-1 分），选取得分最高的 1-2 个作为核心题材。

**评分维度**（权重）：
- **活跃度** (0.3)：该概念下有多少只股票涨停
- **热度** (0.4)：该概念在 KPL/THS Concept/THS Industry 中的权重
- **关键词** (0.3)：概念名称是否包含热点关键词（如"龙头"、"核心"、"首板"等）

**评分公式**：
```
score = 活跃度分(0-1) * 0.3 + 热度分(0-1) * 0.4 + 关键词分(0-1) * 0.3
```

### 2. 数据源权重

不同来源的概念默认热度不同：
- **KPL**：1.0（最热，实时关键价位题材）
- **THS Concept**：0.8（同花顺概念）
- **THS Industry**：0.6（行业分类，热度较低）

### 3. 关键词权重

| 关键词 | 权重 | 示例 |
|--------|------|------|
| 龙头 | 0.3 | "AI龙头"、"芯片龙头" |
| 核心 | 0.2 | "核心资产" |
| 首板 | 0.15 | "首板股" |
| 领涨 | 0.15 | "领涨板块" |
| 标的 | 0.1 | "并购标的" |

多个关键词累加，上限 1.0。

### 4. 实施路径

**路径 A（推荐）**：后端扩展 TopicWindow

- 在 `TopicWindow` 类中新增 `get_primary_topics(ts_code: str) -> List[str]` 方法
- 返回 1-2 个核心题材
- API 响应新增 `primary_topics` 字段（可选），保留 `topics` 字段向后兼容

**路径 B（备选）**：前端过滤

- 后端不改，前端根据简单规则提取（如只取第一个概念）
- 缺点：无法利用活跃度、热度等动态信息

**决策**：采用**路径 A**（后端扩展），理由：
1. 评分逻辑依赖后端数据（活跃度统计、数据源权重）
2. 便于其他客户端复用（如移动端）
3. 前端逻辑简洁

## 实施任务

### Task 1: TopicScorer 评分器（纯函数，TDD）

**文件**：`service/app/market/topic_scorer.py`

**接口**：
```python
def score_topic(
    topic_name: str,
    source: str,  # "kpl" | "ths_concept" | "ths_industry"
    active_count: int,  # 该概念下涨停股数量
    total_limit_count: int,  # 全市场涨停股总数
) -> float:
    """为单个概念打分（0-1）"""
    pass
```

**测试覆盖**：
- 不同数据源权重
- 关键词权重（含多个关键词累加）
- 活跃度计算（边界：0、1、全量）
- 综合评分（各维度组合）

**TDD 流程**：
1. 写测试 `test_topic_scorer.py`（RED）
2. 实现评分函数（GREEN）
3. 重构（IMPROVE）

---

### Task 2: TopicWindow 扩展

**文件**：`service/app/market/topic_window.py`

**新增方法**：
```python
def get_primary_topics(self, ts_code: str, max_count: int = 2) -> List[str]:
    """
    获取股票的核心题材（1-2 个）
    
    Args:
        ts_code: 股票代码
        max_count: 返回题材数量上限（默认 2）
    
    Returns:
        核心题材列表（按得分降序）
    """
    # 1. 获取该股票所有概念
    all_topics = self.get_topics(ts_code)  # 返回 ["华为海思", "国产芯片", "芯片概念"]
    
    # 2. 为每个概念打分
    scored_topics = []
    for topic in all_topics:
        source = self._infer_source(topic)  # 推断概念来源（kpl/ths_concept/ths_industry）
        active_count = self._get_active_count(topic)  # 该概念下涨停股数量
        score = score_topic(topic, source, active_count, self.total_limit_count)
        scored_topics.append((topic, score))
    
    # 3. 排序并返回 top-N
    scored_topics.sort(key=lambda x: x[1], reverse=True)
    return [t[0] for t in scored_topics[:max_count]]
```

**辅助方法**：
```python
def _infer_source(self, topic_name: str) -> str:
    """推断概念来源（基于内部数据结构）"""
    if topic_name in self.kpl_topics:
        return "kpl"
    elif topic_name in self.ths_concept_topics:
        return "ths_concept"
    else:
        return "ths_industry"

def _get_active_count(self, topic_name: str) -> int:
    """获取该概念下涨停股数量"""
    # 遍历 prev_limit_up，统计包含该 topic 的股票数
    count = 0
    for code in self.prev_limit_up:
        if topic_name in self.get_topics(code):
            count += 1
    return count
```

**测试覆盖**：
- 单一概念股票（返回该概念）
- 多概念股票（返回得分最高的 1-2 个）
- 数据源优先级（KPL > THS Concept > THS Industry）
- 关键词权重（"龙头"、"核心" 等）

---

### Task 3: API 响应增强

**文件**：`service/app/routers/market.py`

**修改接口**：`GET /market/stocks`

**当前响应**（StockItem）：
```python
{
    "ts_code": "600519.SH",
    "name": "贵州茅台",
    "topics": "白酒/食品饮料/核心资产",  # 原始完整概念
    # ...
}
```

**新增字段**：
```python
{
    "ts_code": "600519.SH",
    "name": "贵州茅台",
    "topics": "白酒/食品饮料/核心资产",  # 保留原字段（向后兼容）
    "primary_topics": "白酒/核心资产",  # 新增：核心题材（1-2 个）
    # ...
}
```

**实现**：
```python
# app/routers/market.py
from app.market.topic_window import topic_window

@router.get("/stocks", response_model=StocksResponse)
async def list_stocks():
    stocks = []
    for code in market_state.prev_limit_up:
        # 原有逻辑
        topics = topic_window.get_topics(code)  # "华为海思/国产芯片/芯片概念"
        
        # 新增：核心题材
        primary_topics_list = topic_window.get_primary_topics(code, max_count=2)
        primary_topics = "/".join(primary_topics_list)  # "华为海思/国产芯片"
        
        stocks.append(StockItem(
            ts_code=code,
            name=...,
            topics=topics,  # 保留原字段
            primary_topics=primary_topics,  # 新增字段
            # ...
        ))
    return StocksResponse(stocks=stocks)
```

**Schema 扩展**：
```python
# app/schemas/market.py
class StockItem(BaseModel):
    ts_code: str
    name: str
    topics: str  # 完整概念（向后兼容）
    primary_topics: str | None = None  # 核心题材（新增，可选）
    # ...
```

**测试覆盖**：
- `primary_topics` 字段存在且格式正确
- 向后兼容（老客户端不受影响）
- 空概念股票处理（返回 `None` 或空字符串）

---

### Task 4: 前端显示优化

**文件**：`frontend/components/MarketTables.tsx`

**修改点**：
1. **列表列（概念题材）**：显示 `primary_topics`（如果有），否则 fallback 到 `topics`
2. **详情抽屉（概念题材）**：显示完整 `topics`

**实现**：
```tsx
// 列表列定义
{
  id: "topics",
  header: "概念题材",
  accessorFn: (row) => row.primary_topics || row.topics,  // 优先显示核心题材
  cell: ({ getValue }) => (
    <div className="max-w-[180px] truncate text-[11px]">
      {getValue()}
    </div>
  ),
}

// 详情抽屉
<DetailRow label="概念题材" value={stock.topics} />  {/* 完整概念 */}
<DetailRow label="核心题材" value={stock.primary_topics} />  {/* 核心题材（可选显示） */}
```

**测试覆盖**：
- 前端能正常渲染 `primary_topics`
- 后端未返回 `primary_topics` 时 fallback 到 `topics`
- 详情抽屉同时显示核心和完整概念

---

### Task 5: 文档与验收

**文档更新**：
1. `docs/api.md`：更新 `/market/stocks` 接口文档（新增 `primary_topics` 字段说明）
2. `CHANGELOG.md`：记录本次功能变更

**验收标准**：
1. ✅ 后端测试覆盖率 >= 80%（topic_scorer + topic_window）
2. ✅ API 返回 `primary_topics` 字段（1-2 个核心题材）
3. ✅ 前端列表显示精简后的题材（列宽明显缩短）
4. ✅ 前端详情显示完整题材（向后兼容）
5. ✅ 老客户端不受影响（`topics` 字段未变）

**回归测试**：
- 涨停股数量变化时，核心题材是否动态调整
- 多概念股票（>5 个）的题材精简效果
- 单一概念股票的题材显示（不应为空）

## 实施时间线

| 任务 | 预计工时 | 依赖 |
|------|----------|------|
| Task 1: TopicScorer | 2h | 无 |
| Task 2: TopicWindow 扩展 | 3h | Task 1 |
| Task 3: API 增强 | 1h | Task 2 |
| Task 4: 前端优化 | 1h | Task 3 |
| Task 5: 文档与验收 | 1h | Task 4 |
| **总计** | **8h** | |

## 风险与缓解

| 风险 | 影响 | 缓解措施 |
|------|------|----------|
| 评分算法不准确 | 核心题材选择不合理 | 留可调参数（权重、阈值），支持后续优化 |
| 数据源推断失败 | 无法正确评分 | 添加 fallback 逻辑（未知来源默认权重 0.5） |
| 向后兼容性问题 | 老客户端报错 | `primary_topics` 为可选字段（`| None`） |
| 性能影响 | 每次请求都要计算评分 | 考虑缓存（`@lru_cache` 或 Redis） |

## 后续优化方向

1. **用户自定义权重**：允许用户在设置页调整关键词权重
2. **历史热度统计**：基于近 N 日涨停股数量计算概念热度
3. **机器学习优化**：基于用户点击/筛选行为训练题材相关性模型
4. **题材标签化**：支持多选题材筛选（如"AI + 芯片"）

## 参考资料

- Issue #46: https://github.com/huajun1983/Qsg_Monitor/issues/46
- TopicWindow 实现：`service/app/market/topic_window.py`
- 当前 API 文档：`docs/api.md`
