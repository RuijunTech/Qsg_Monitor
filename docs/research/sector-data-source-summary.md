# 题材板块数据源调研总结

## 快速结论

### ✅ 调研完成

1. **tdx_member 表存在**，但**不推荐使用**
   - 仅 19 个活跃板块（全部是地区板块：黑龙江、新疆、北京、上海等）
   - 缺乏题材概念，不适合日内监控

2. **ths_member 表数据丰富**，**强烈推荐**
   - 2,508 个活跃板块（行业 + 概念 + 地区 + 指数）
   - 覆盖 14,529 只股票
   - 板块名称精准（如"毫米波雷达"、"新能源"、"太空旅行"）

3. **kpl_concept_cons（当前使用）**，**继续保留**
   - 46 个热点概念
   - 聚焦市场热点（AI硬件、华为问界、脑机接口等）
   - 适合日内题材监控

---

## 推荐方案：KPL + THS 双轨

### 数据源对比

| 数据源 | 板块数 | 股票数 | 特点 | 推荐度 |
|--------|--------|--------|------|--------|
| **tdx_member** | 19 | 3,012 | 仅地区板块 | ❌ 不推荐 |
| **ths_member** | 2,508 | 14,529 | 行业+概念+地区 | ✅ 强烈推荐 |
| **kpl_concept_cons** | 46 | 2,135 | 热点题材 | ✅ 继续使用 |

### 实施建议

**主线（KPL）**：
- 保持当前 `kpl_concept_cons`
- 用于日内热点题材监控
- 快速响应市场热点

**辅线（THS）**：
- 引入 `ths_member` + `ths_index`
- 提供全局板块视角
- 支持行业轮动分析

**板块优先级**：
1. KPL 热点题材（权重 1.0）
2. THS 概念板块（权重 0.8）
3. THS 行业板块（权重 0.6）
4. THS 地区板块（权重 0.3）

---

## 技术要点

### THS 板块类型（type 字段）

```
I  = Industry    (行业板块，如"食品饮料")
N  = coNcept     (概念板块，如"毫米波雷达")
R  = Region      (地区板块，如"新疆")
S  = Special     (特殊板块，如"昨日成交前十") - 可排除
ST = indeX       (指数板块) - 可排除
TH = THematic    (同花顺自定义) - 可排除
```

### 数据加载策略

```python
# 优先加载概念和行业板块
WHERE i.type IN ('N', 'I')  -- 排除地区、指数、特殊板块
AND m.end_date IS NULL       -- 只加载活跃成分
AND i.end_date IS NULL       -- 只加载活跃板块
```

### 性能优化

- **按需加载**：先加载板块索引，成分股延迟查询
- **限制数量**：初期限制 500 个板块，避免信息过载
- **缓存策略**：Redis 缓存热门板块数据

---

## 下一步行动

### Phase 1: 验证（1-2 天）
- [ ] 在测试环境加载 THS 数据
- [ ] 对比 THS vs KPL 板块差异
- [ ] 评估内存和性能影响

### Phase 2: 开发（3-5 天）
- [ ] 扩展 `TopicWindow` 支持多数据源
- [ ] 实现板块优先级排序
- [ ] 添加 `/sector/ths` 只读路由

### Phase 3: 上线（1-2 天）
- [ ] 前端增加数据源切换开关
- [ ] 收集用户反馈
- [ ] 调整筛选策略

---

## 风险提示

1. **数据量增加**：THS 41万+关系，需优化内存使用
2. **信息过载**：板块数量从 46 增至 2508，需要更强的筛选能力
3. **数据一致性**：THS 区间历史模型，需要每日同步

---

## 附录：关键查询

### 查询 THS 概念板块（前 20 个）

```sql
SELECT i.ts_code, i.name, COUNT(m.con_code) as member_count
FROM ths_index i
JOIN ths_member m ON i.ts_code = m.ts_code
WHERE i.type = 'N' 
  AND i.end_date IS NULL 
  AND m.end_date IS NULL
GROUP BY i.ts_code, i.name
ORDER BY member_count DESC
LIMIT 20;
```

### 查询股票所属板块

```sql
SELECT 
    i.name AS board_name,
    i.type AS board_type
FROM ths_member m
JOIN ths_index i ON m.ts_code = i.ts_code
WHERE m.con_code = '600519.SH'  -- 贵州茅台
  AND m.end_date IS NULL
  AND i.end_date IS NULL
  AND i.type IN ('N', 'I')      -- 只看概念和行业
ORDER BY i.type, i.name;
```

---

**完整报告**: `docs/research/sector-data-source-comparison.md`
**数据库路径**: `/nas/tushare_db/tushare.db`
**相关 Issue**: #46
