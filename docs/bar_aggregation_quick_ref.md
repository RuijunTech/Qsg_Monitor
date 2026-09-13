# Bar 聚合快速参考

## 问题回顾

**症状**: 服务器在处理 #34 Bar 聚合时内存耗尽宕机

**根因**: 9GB CSV 文件（2240万行）→ pandas 全量加载 → 需要 40-60GB 内存 → 服务器只有 14GB → OOM 崩溃

---

## 解决方案对比

### 方案 1: DuckDB 直接处理（紧急修复）

**用途**: 历史数据补聚合

```bash
# 零内存占用，速度最快
python -m app.market.aggregate_bars --date 20260911 --direct
```

**特点**:
- ✅ 速度: 1.8秒/123MB
- ✅ 内存: <100MB
- ❌ 只支持批量，不支持实时

---

### 方案 2: 流式聚合（统一架构）

**用途**: 实盘实时 + 回放统一

```bash
# 回放模式
python -m app.market.streaming_aggregate --date 20260911

# 指定速度
python -m app.market.streaming_aggregate --date 20260911 --speed 10.0
```

**特点**:
- ✅ 内存恒定: 10-50MB（只保留当前分钟窗口）
- ✅ 实盘/回放统一: 同一套代码
- ✅ 前端透明: 查询接口相同
- ⚠️ 速度: 31.7秒/123MB（比 DuckDB 慢，但实时可用）

---

## 三段式架构

```
① 数据源（插拔）         ② 聚合逻辑（不变）       ③ 输出（插拔）
    ↓                         ↓                      ↓
CsvTickSource        StreamingBarAggregator    DuckDBBarSink
SharedMemorySource   按分钟滚动聚合             持久化 DB
```

**实盘场景**:
```
共享内存 → 流式聚合 → DuckDB → FastAPI → 前端
```

**回放场景**:
```
CSV → 流式聚合 → DuckDB → FastAPI → 前端
          ↑                          ↑
     (相同逻辑)               (相同接口)
```

---

## 前端集成

**统一查询接口**（实盘/回放无差异）:

```python
GET /market/bars?code=600519&trade_date=20260911&start_time=09:30:00&end_time=10:00:00
```

前端**无需区分**当前是实盘还是回放！

---

## 文件清单

| 文件 | 用途 |
|------|------|
| `streaming_bar_aggregator.py` | 三段式核心架构 |
| `streaming_aggregate.py` | 流式聚合命令行 |
| `aggregate_bars.py` | 批量聚合 + --direct 模式 |
| `bar_storage.py` | DuckDB 存储 + 直接处理 |
| `quote/models.py` | QuoteTick 新增累计字段 |
| `quote/source.py` | 解析累计成交量/额 |

---

## 下一步（待实现）

1. **实盘实时聚合**
   - 实现 `SharedMemoryTickSource`
   - 部署为调度器任务（与 hlib_rs 同 ECS）

2. **历史数据批量处理**
   ```bash
   for date in 20260901 20260902 ...; do
       python -m app.market.streaming_aggregate --date $date
   done
   ```

3. **CSV 归档策略**
   - 评估 CSV 必要性
   - 考虑废弃或归档到 OSS

---

## 性能对比

| 指标 | 旧方案（pandas） | DuckDB 直接 | 流式聚合 |
|------|----------------|------------|----------|
| 123MB CSV | ❌ OOM | 1.8秒 | 31.7秒 |
| 9GB CSV | ❌ 崩溃 | ~140秒 | ~40分钟 |
| 内存峰值 | 40-60GB | <100MB | 10-50MB |
| 实时支持 | ❌ | ❌ | ✅ |

**建议**:
- 历史补聚合 → 用 DuckDB 直接模式（快）
- 实盘/回放 → 用流式聚合（统一架构）

---

生成时间: 2026-09-13
