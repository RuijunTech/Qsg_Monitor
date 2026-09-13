# 当前问题状态与下一步

**日期**: 2026-09-13 20:45  
**状态**: 部分完成，3个问题待解决

---

## ✅ 已完成

1. ✅ 静态快照系统（后端 100%）
2. ✅ 前端集成（日期选择器、回放按钮）
3. ✅ K线 API 代理配置（已添加 rewrites）
4. ✅ 前端重新构建并部署

---

## ❌ 待解决问题

### 问题 1: K线数据看不到 ⚠️

**状态**: 已修复配置，待用户验证

**修复内容**：
- ✅ 添加 `next.config.mjs` 的 rewrites 配置
- ✅ 将 `/api/*` 代理到后端 `http://39.101.1.234:8001/*`
- ✅ 前端重新构建
- ✅ 前端服务重启

**后端测试**：
```bash
curl "http://localhost:8001/market/bars?code=000070&trade_date=20260911"
→ ✅ 返回 331 根 bar
```

**待用户验证**：
1. 访问 http://39.101.1.234:3001/monitor
2. 点击某只股票
3. 查看详情抽屉中的 K 线图
4. 如果还是"暂无K线数据"，打开浏览器 F12 查看 Network 面板

---

### 问题 2: 竞价买卖强弱数据缺失 🔴

**需求**：
- 买一价、买一量 ✅（已有）
- 卖一价、卖一量 ✅（已有）
- **买二价、买二量** ❌（缺失）
- **卖二价、卖二量** ❌（缺失）

**原因**：
1. CSV 数据是否包含二档数据？（待确认）
2. 后端 `QuoteSnapshot` 只定义了一档
3. CSV 解析未提取二档

**解决方案**（2-3小时）：
1. 确认 CSV 文件是否有 `bid_p2, bid_v2, ask_p2, ask_v2` 字段
2. 扩展后端数据结构
3. 更新 CSV 解析
4. 前端显示竞价强弱

**待确认**：
```bash
# 检查 CSV 是否有二档数据
head -1 /nas/qsg_monitor/csv/live-quote/20260911/tick.csv | tr ',' '\n' | grep -E "bid_p2|ask_p2"
```

---

### 问题 3: 连板数据缺失 🔴

**需求**：
- 开盘前显示昨日连板股票
- 来源：Tushare `limit_list_d` 表
- 字段：连板次数、首次涨停时间、封单金额

**原因**：
1. 没有盘前数据加载流程
2. 没有从 Tushare 获取 `limit_list_d` 的脚本
3. `prev_times` 字段数据来源不明

**解决方案**（2-3小时）：
1. 创建 Tushare 数据加载脚本
2. 实现盘前初始化流程
3. 添加缓存机制
4. 回放启动时自动加载

**待实施**：
- `service/scripts/load_prev_limit_data.py`
- `service/app/market/prev_limit.py`
- 回放启动时调用加载函数

---

## 🎯 立即行动

### 1. 验证 K线修复（用户操作，5分钟）
```
1. 访问 http://39.101.1.234:3001/monitor
2. 点击任意股票
3. 查看 K 线图是否显示
4. 如果不显示，F12 查看 Network 面板错误
```

### 2. 确认 CSV 二档数据（立即，1分钟）
```bash
# 检查 CSV 列名
head -1 /nas/qsg_monitor/csv/live-quote/20260911/tick.csv
```

如果有 `bid_p2, bid_v2, ask_p2, ask_v2`：
→ 可以直接扩展后端解析

如果没有：
→ 需要重新采集数据或使用其他数据源

### 3. 确认 Tushare 权限（立即，1分钟）
```python
# 测试 Tushare 访问
import tushare as ts
pro = ts.pro_api()
df = pro.limit_list_d(trade_date='20260910')
print(len(df))
```

---

## 📊 优先级

| 问题 | 优先级 | 工作量 | 阻塞因素 |
|------|--------|--------|----------|
| K线显示 | P0 | 0分钟（已修复） | 待用户验证 |
| 竞价强弱 | P1 | 2-3小时 | 需确认 CSV 数据 |
| 连板数据 | P1 | 2-3小时 | 需 Tushare 权限 |

---

## 🔄 数据健康检查（待修复）

**目标**：添加 `/market/data-health` 端点

**功能**：
```json
{
  "all_passed": true,
  "checks": [
    {"check": "prev_limit_data", "passed": true, "count": 62},
    {"check": "snapshot_data", "passed": true, "count": 5219}
  ]
}
```

**状态**：代码已添加，但有错误（Internal Server Error）

**待修复**：
- 检查 import 语句
- 简化代码避免依赖问题

---

## 📝 文档

完整诊断文档：`docs/issues_diagnosis_and_fix.md`

---

## ✅ 今日总结

**已完成**：
- ✅ 静态快照系统（配置化、自动化）
- ✅ 前端集成（日期选择器、回放按钮）
- ✅ K线 API 代理配置

**待完成**：
- ❌ K线显示验证（待用户测试）
- ❌ 竞价二档数据（需确认 CSV）
- ❌ 连板数据加载（需 Tushare）

**下一步**：
1. 用户验证 K线是否修复
2. 确认 CSV 是否有二档数据
3. 根据数据情况决定实施方案

---

**访问地址**: http://39.101.1.234:3001/monitor

**请先验证 K线问题是否解决，然后我们继续处理其他问题。**
