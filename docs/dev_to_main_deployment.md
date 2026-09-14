# Dev → Main 部署完成报告

**日期**: 2026-09-14 02:30  
**操作**: dev 分支合并到 main 并部署

---

## ✅ 部署完成

### Git 操作
1. ✅ dev 分支提交并推送
2. ✅ main worktree 拉取最新
3. ✅ dev 合并到 main（无冲突）
4. ✅ main 推送到远程

### Main 环境部署
1. ✅ 安装依赖（lightweight-charts）
2. ✅ 构建前端（API_BASE=http://39.101.1.234:8010）
3. ✅ 配置 systemd 服务
4. ✅ 启动 main 环境

---

## 🌐 环境状态

### Main 环境（生产）
- **前端**: http://39.101.1.234:3000
- **后端**: http://39.101.1.234:8010
- **状态**: ✅ Running
- **用途**: 实时监控，收集业务错误

### Dev 环境（开发）
- **前端**: http://39.101.1.234:3001
- **后端**: http://39.101.1.234:8001
- **状态**: ✅ Running
- **用途**: 开发调试，快速修复

---

## 📊 Main 环境功能清单

### 核心功能
- ✅ 实时行情监控
- ✅ 回放功能（含状态持久化）
- ✅ K线图表
- ✅ 连板识别
- ✅ 题材板块追踪
- ✅ 健康检查仪表盘

### 稳定性改进
- ✅ 前端状态持久化（LocalStorage）
- ✅ 后端状态持久化（SQLite）
- ✅ 降级策略透明化
- ✅ 数据源显示
- ✅ 统一回放控制

### 监控能力
- ✅ 健康检查 API：`/system/health`
- ✅ 状态历史：`/system/state/history`
- ✅ 5 组件监控（QuoteControl、BarAggregator、内存、持久化、市场数据）

---

## 🎯 明天运维计划

### 目标
**Main 环境实时运行，收集错误日志，留给 Dev 环境修复**

### 运维清单

#### 上午（09:00 - 12:00）
1. **09:00 - 09:30**: 开盘前检查
   - [ ] 检查 main 服务状态
   - [ ] 检查数据文件完整性
   - [ ] 检查昨日涨停数据加载
   - [ ] 访问健康检查：http://39.101.1.234:8010/system/health

2. **09:30 - 10:30**: 开盘第一小时监控
   - [ ] 观察行情推送是否正常
   - [ ] 检查 K线聚合是否正常
   - [ ] 检查连板识别是否准确
   - [ ] 记录所有错误和异常

3. **10:30 - 12:00**: 持续监控
   - [ ] 每30分钟检查健康状态
   - [ ] 记录用户反馈
   - [ ] 记录性能问题

#### 下午（13:00 - 15:00）
4. **13:00 - 14:00**: 午盘监控
   - [ ] 检查午盘后恢复情况
   - [ ] 检查内存使用
   - [ ] 检查日志大小

5. **14:00 - 15:00**: 收盘前监控
   - [ ] 观察高频交易时段表现
   - [ ] 记录任何延迟或卡顿
   - [ ] 准备收盘检查清单

#### 收盘后（15:00 - 17:00）
6. **15:00 - 16:00**: 收盘后检查
   - [ ] 检查今日数据完整性
   - [ ] 生成每日快照
   - [ ] 检查状态持久化
   - [ ] 查看完整日志

7. **16:00 - 17:00**: 问题汇总
   - [ ] 整理今日错误清单
   - [ ] 优先级排序
   - [ ] 在 Dev 环境复现
   - [ ] 创建 GitHub Issues

---

## 📝 错误记录模板

### 问题记录格式
```markdown
## 问题 #N: [简短描述]

**时间**: 2026-09-14 09:45:23  
**环境**: Main  
**严重程度**: P0 / P1 / P2  

**现象**:
- 用户操作：XXX
- 预期结果：XXX
- 实际结果：XXX

**错误信息**:
```
[错误日志或截图]
```

**影响范围**:
- 影响功能：XXX
- 影响用户数：XXX

**临时解决方案**:
- [ ] 重启服务
- [ ] 手动修复数据
- [ ] 降级功能

**根因分析**:
- 待 Dev 环境复现

**修复计划**:
- 预计修复时间：XXX
- 负责人：XXX
```

---

## 🔍 关键监控点

### 1. 服务健康
```bash
# 每30分钟检查
curl http://39.101.1.234:8010/system/health | jq .overall

# 预期: "healthy" 或 "degraded"
# 如果 "error" → 立即检查详情
```

### 2. 日志监控
```bash
# 后端日志
tail -f /nas/qsg_monitor/logs/backend-main.log

# 前端日志
tail -f /nas/qsg_monitor/logs/frontend-main.log

# 关键词过滤
grep -i "error\|exception\|failed" /nas/qsg_monitor/logs/backend-main.log | tail -50
```

### 3. 内存使用
```bash
# 检查内存
curl http://39.101.1.234:8010/system/health | jq '.checks[] | select(.component=="memory")'

# 如果 > 2GB → 警告
# 如果 > 4GB → 告警
```

### 4. 数据完整性
```bash
# 检查今日快照数量
curl http://39.101.1.234:8010/market/snapshot | jq '.stocks | length'

# 预期: > 4000（全市场）
# 如果 < 100 → 数据源问题
```

### 5. K线聚合
```bash
# 检查 bar 聚合器状态
curl http://39.101.1.234:8010/system/health | jq '.checks[] | select(.component=="bar_aggregator")'

# 关注: dropped_count（丢弃数）
# 如果 > 100 → 队列过载
```

---

## 🚨 应急响应

### 场景 1: 服务崩溃
```bash
# 重启 main 环境
cd /home/huajun/ai_projects/Qsg_Monitor/scripts
./qsg-service.sh restart main

# 检查启动日志
./qsg-service.sh logs main | tail -100
```

### 场景 2: 内存泄漏
```bash
# 查看内存使用
curl http://39.101.1.234:8010/system/health | jq '.checks[] | select(.component=="memory")'

# 如果超过 4GB，重启服务
./qsg-service.sh restart main
```

### 场景 3: 数据异常
```bash
# 检查数据源
curl http://39.101.1.234:8010/quote/mode | jq .

# 如果降级，检查日志
grep "降级" /nas/qsg_monitor/logs/backend-main.log | tail -20
```

### 场景 4: 前端无响应
```bash
# 检查前端服务
systemctl --user status qsg-main-frontend.service

# 重启前端
systemctl --user restart qsg-main-frontend.service
```

---

## 📊 每日报告模板

### 日报格式
```markdown
# Main 环境运行日报 - 2026-09-14

## 运行时间
- 开始: 09:00
- 结束: 15:00
- 总运行时长: 6小时

## 健康状态
- 整体状态: ✅ Healthy / ⚠️ Degraded / ❌ Error
- 服务可用性: 99.x%
- 重启次数: X 次

## 错误统计
- P0（严重）: X 个
- P1（重要）: X 个
- P2（一般）: X 个

## 性能指标
- 内存使用峰值: XXX MB
- Bar 丢弃数: XXX
- 快照数量: XXX

## 发现问题
1. [P0] XXX
2. [P1] XXX
3. [P2] XXX

## 已创建 Issues
- #XX: XXX
- #XX: XXX

## 改进建议
- XXX
- XXX
```

---

## 📚 相关文档

### 技术文档
- `docs/operations_manual.md` - 运维手册
- `docs/system_stability_diagnosis.md` - 稳定性诊断
- `docs/p0_fix_completed.md` - P0 修复报告
- `docs/p1_fix_completed.md` - P1 修复报告

### 部署文档
- `docs/deployment_verification_20260913.md` - 部署验证
- `docs/api_base_config_fix.md` - API 配置修复

### 问题排查
- `docs/troubleshooting_no_replay_data.md` - 回放数据排查
- `docs/open_issues_summary.md` - Open Issues 清单

---

## ✅ 检查清单

### 部署前检查
- [x] dev 分支功能完整
- [x] dev 环境测试通过
- [x] 文档完善
- [x] Git 合并无冲突

### 部署操作
- [x] dev → main 合并
- [x] main 环境构建
- [x] systemd 服务配置
- [x] main 环境启动

### 部署后验证
- [ ] 前端访问正常（http://39.101.1.234:3000）
- [ ] 后端 API 正常（http://39.101.1.234:8010/system/health）
- [ ] 回放功能正常
- [ ] K线图表正常
- [ ] 健康检查正常

---

## 🎯 后续计划

### 今晚（可选）
- [ ] 浏览器验证 main 环境
- [ ] 创建运维检查脚本
- [ ] 准备明天的监控工具

### 明天（运维日）
- [ ] 全天监控 main 环境
- [ ] 记录所有错误
- [ ] 在 dev 环境复现
- [ ] 创建 GitHub Issues
- [ ] 晚上修复 P0/P1 问题

### 后天（修复日）
- [ ] 在 dev 环境修复问题
- [ ] 测试验证
- [ ] 合并到 main
- [ ] 重新部署

---

## 🎉 总结

### 今日成果
- ✅ P0+P1 系统稳定性修复完成
- ✅ dev → main 合并部署完成
- ✅ 双环境运行（main 生产 + dev 开发）
- ✅ 完整的监控和运维方案

### 系统状态
- **Main**: 生产环境，实时监控，收集错误
- **Dev**: 开发环境，快速修复，功能迭代

### 运维目标
**Main 稳定运行 → 发现问题 → Dev 快速修复 → Main 更新部署**

---

**部署完成！明天开始实战运维！** 🚀

**Main 环境地址**:
- 前端: http://39.101.1.234:3000
- 后端: http://39.101.1.234:8010
- 健康检查: http://39.101.1.234:8010/system/health
