# 前端"无回放数据"问题排查

## 问题描述
Dev 环境前端显示"无回放数据"，但后端 API 确认数据存在。

## 原因
前端缓存了旧的构建产物或 API 响应。

## 解决方案

### 方案 1：浏览器硬刷新（推荐）
1. 访问 http://39.101.1.234:3001/monitor
2. 按 **Ctrl + Shift + R**（Windows/Linux）或 **Cmd + Shift + R**（Mac）
3. 强制重新加载页面和资源

### 方案 2：清除浏览器缓存
1. 打开浏览器开发者工具（F12）
2. 右键点击刷新按钮 → 选择"清空缓存并硬性重新加载"
3. 或者在设置中清除 `39.101.1.234` 的缓存

### 方案 3：启动回放（后端操作）
```bash
# 如果前端仍显示"无回放数据"，手动启动回放
curl -X POST http://localhost:8001/quote/mode \
  -H "Content-Type: application/json" \
  -d '{"mode": "replay", "date": "20260911", "speed": 0}'
```

### 方案 4：重新构建前端
```bash
cd /home/huajun/ai_projects/Qsg_Monitor/frontend
rm -rf .next
NEXT_PUBLIC_API_BASE="http://39.101.1.234:8001" npm run build
cd /home/huajun/ai_projects/Qsg_Monitor/scripts
./qsg-service.sh restart dev
```

## 验证

### 后端 API 验证
```bash
# 检查可用日期
curl http://localhost:8001/quote/mode | jq '.available_dates'

# 应该返回：
# [
#   "20260911",
#   "20260910",
#   "20260909",
#   "20260908"
# ]
```

### 前端验证
1. 访问 http://39.101.1.234:3001/monitor
2. 页面顶部"行情模式"区域应显示日期下拉框
3. 下拉框中应包含 20260911 等日期
4. 选择日期后点击"回放此日"

## 当前状态（2026-09-13 16:00）

✅ **后端已确认**：
- available_dates: `["20260911", "20260910", "20260909", "20260908"]`
- CSV 文件存在: `/nas/qsg_monitor/csv/live-quote/20260911/tick.csv` (9.0GB)
- Bar 数据已聚合: 25,868 根 bar

✅ **回放已启动**：
- mode: `replay`
- date: `20260911`
- speed: `0` (全速)
- running: `true`

⚠️ **前端可能需要**：
- 浏览器硬刷新（Ctrl + Shift + R）
- 清除缓存

## 相关命令

```bash
# 查看服务状态
cd /home/huajun/ai_projects/Qsg_Monitor/scripts
./qsg-service.sh status

# 重启 dev 环境
./qsg-service.sh restart dev

# 查看后端日志
./qsg-service.sh logs dev backend 50

# 查看前端日志
./qsg-service.sh logs dev frontend 50
```

---

**更新时间**: 2026-09-13 16:00  
**状态**: 后端正常，前端需要刷新缓存
