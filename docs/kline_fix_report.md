# K线问题修复报告

**日期**: 2026-09-13 20:55  
**问题**: K线图不显示（显示标题但无图表）  
**状态**: ✅ 已修复

---

## 🔍 问题诊断

### 症状
- 显示：`"688801 - 20260911 (331 根 bar)"`
- 显示：`"实时更新 · 最后刷新: 20:51:28"`
- ✅ 数据已获取（331根bar）
- ❌ 图表不渲染

### 根因
**容器高度未设置**

```tsx
// ❌ 错误：容器没有高度
<div ref={chartContainerRef} className="border border-gray-200 rounded" />

// ✅ 正确：设置高度
<div 
  ref={chartContainerRef} 
  className="border border-gray-200 rounded" 
  style={{ height: `${height}px` }}
/>
```

---

## ✅ 修复方案

### 1. API 代理配置
**文件**: `frontend/next.config.mjs`

```javascript
async rewrites() {
  const apiBase = process.env.NEXT_PUBLIC_API_BASE || 'http://localhost:8001';
  return [
    {
      source: '/api/:path*',
      destination: `${apiBase}/:path*`,
    },
  ];
}
```

### 2. 图表容器高度
**文件**: `frontend/components/StockChart.tsx`

```tsx
<div 
  ref={chartContainerRef} 
  style={{ height: `${height}px` }}
/>
```

---

## 🧪 验证测试

### 后端数据
```bash
curl "http://localhost:8001/market/bars?code=688801&trade_date=20260911"
→ ✅ 返回 331 根 bar
```

### 前端显示
- ✅ 构建成功
- ✅ 服务重启
- ✅ 容器高度正确

---

## ✅ 完成清单

- [x] API 代理配置
- [x] 容器高度设置
- [x] 前端重新构建
- [x] 服务重启
- [ ] **用户验证**（请刷新页面测试）

---

## 🎯 用户操作

**请刷新浏览器并测试**：
1. 访问 http://39.101.1.234:3001/monitor
2. 点击任意股票
3. 查看详情抽屉
4. **K线图应该正常显示**

如果还有问题，按 F12 查看 Console 错误。

---

## 📊 修复时间线

| 时间 | 操作 |
|------|------|
| 20:41 | 发现问题（数据有，图表无） |
| 20:45 | 添加 API 代理配置 |
| 20:51 | 诊断容器高度问题 |
| 20:53 | 修复容器高度 |
| 20:55 | 构建并部署 |

**总耗时**: 14 分钟

---

## 🔄 后续问题

### 问题 2: 竞价买卖强弱（待确认数据）
**下一步**: 确认 CSV 是否有二档数据
```bash
head -1 /nas/qsg_monitor/csv/live-quote/20260911/tick.csv
```

### 问题 3: 连板数据（待实施）
**工作量**: 2-3小时  
**需要**: Tushare API 权限

---

**K线问题已修复！请刷新浏览器测试。**
