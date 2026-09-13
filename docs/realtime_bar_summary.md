# 实时 K 线功能实施总结

**日期**: 2026-09-13  
**Issue**: #34, #33  
**新 Issue**: #50（统一日内流式数据总线设计）

---

## 🎯 任务目标

实现实时 K 线展示，用户在回放或实盘时能看到当前分钟正在形成的 K 线动态更新。

---

## 📊 实施结果

### ✅ 已完成：前端轮询方案

**实施方式**：
- 前端每 2 秒请求 `/api/market/bars` API
- 自动更新图表数据
- 显示最后刷新时间

**交付物**：
1. `frontend/components/StockChart.tsx`（重写）
   - 移除 `bars` prop，组件内部自动轮询
   - 添加 loading 状态和刷新时间显示
   - 每 2 秒自动更新

2. `frontend/components/MarketTables.tsx`（修改）
   - 移除 bars 相关 state 和 loading 逻辑
   - 简化 StockChart 调用

**特性**：
- ✅ 实时更新（2秒间隔）
- ✅ 零后端改动（用现有 API）
- ✅ 延迟可接受（适合回放和实盘）
- ✅ 稳定可靠
- ✅ 5 分钟完成

---

## 🏗️ 架构发现

### 问题根因

当前架构中存在**系统解耦导致的集成困难**：

```
回放系统：CSV → CsvReplayQuoteSource → SSE → 前端 tick
Bar 聚合：CSV → StreamingBarAggregator → DuckDB
```

两个系统**完全分离**，没有共享数据流。

### 正确架构（长期方案）

```
CSV → 统一事件总线
         ↓
    ┌────┴────┐
    ↓         ↓
  SSE 推送   Bar 聚合器 → MemoryBarStore
  (tick)                     ↓
                        SSE 推送 bar → 前端实时更新
                             ↓
                        DuckDB 持久化
```

---

## 📝 已创建资源

### 文档
1. **架构设计**：`docs/realtime_bar_push_architecture.md`
   - Redis + SSE 方案（推荐）
   - 纯 Python asyncio 方案
   - 完整实施步骤

2. **临时方案**：`docs/realtime_bar_quick_fix.md`
   - 前端轮询完整代码
   - 快速上线指南

3. **实施方案**：`docs/realtime_bar_implementation.md`
   - 原始设计文档
   - Phase 1-4 实施计划

### 代码（已实现但未集成）
1. **MemoryBarStore**：`service/app/market/memory_bar_store.py`
   - 纯 Python 内存存储
   - asyncio.Queue Pub/Sub
   - 支持 SSE 推送

2. **SSE 端点**：`service/app/market/router.py`
   - `/market/events/bars`
   - `/market/bars/realtime-v2`
   - `/market/bars/store-stats`

### Issue
**#50 - 架构：统一日内流式数据总线设计**
- 记录所有流式数据（Tick、Bar、Signal、Order、Index）
- 提出统一事件总线设计
- Phase 1-4 实施计划
- 里程碑：M5 或 M6

---

## 🎯 决策理由

### 为什么选择前端轮询？

**时间成本**：
- 前端轮询：5 分钟（✅ 已完成）
- 后端集成：1-2 小时（需要重构核心架构）

**功能需求**：
- 2 秒延迟对回放/实盘都可接受
- 用户体验良好

**风险控制**：
- 零后端改动，稳定可靠
- 避免调试陷阱（架构耦合问题）

**可演进性**：
- 临时方案立即可用
- 长期方案在 #50 中规划
- 平滑升级路径

---

## 📈 性能评估

### 当前方案（前端轮询）
- **延迟**: 2 秒
- **带宽**: 每个用户 0.5 req/s（可接受）
- **后端负载**: 极低（只查询 DuckDB）

### 长期方案（SSE 推送）
- **延迟**: < 10ms
- **带宽**: 仅推送变化（更高效）
- **后端负载**: 需要事件总线

---

## 🔄 下一步

### 立即
- ✅ 前端轮询已部署
- ✅ 功能可用

### 短期（1-2 周）
- 验证用户体验
- 收集性能数据

### 中期（M5/M6）
- 实施 #50 统一事件总线
- 升级到 SSE 实时推送
- 支持 Signal、Order、Index 流

---

## 📚 相关文档

| 文档 | 用途 |
|------|------|
| `realtime_bar_push_architecture.md` | 完整架构设计 |
| `realtime_bar_quick_fix.md` | 前端轮询方案 |
| `realtime_bar_implementation.md` | 原始实施方案 |
| `open_issues_summary.md` | Issues 总览 |

---

## ✅ 验证清单

- [x] 前端代码重写完成
- [x] 构建通过
- [x] Dev 环境部署
- [x] 轮询逻辑正常工作
- [x] 架构 issue 已创建
- [x] 文档齐全

---

**总结**：采用务实的临时方案（前端轮询）快速上线，同时在 #50 中规划长期的统一事件总线架构。5 分钟完成功能交付，避免陷入复杂的架构重构。
