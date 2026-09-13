# Qsg_Monitor 运维手册

## 服务管理工具

统一使用 `qsg-service.sh` 脚本管理所有服务。

### 位置
```bash
/home/huajun/ai_projects/Qsg_Monitor/scripts/qsg-service.sh
```

### 快速命令

```bash
# 查看所有服务状态
./qsg-service.sh status

# 启动环境
./qsg-service.sh start main   # 生产环境
./qsg-service.sh start dev    # 开发环境

# 停止环境
./qsg-service.sh stop main
./qsg-service.sh stop dev

# 重启环境
./qsg-service.sh restart main
./qsg-service.sh restart dev

# 查看日志
./qsg-service.sh logs main backend 100   # 最后100行
./qsg-service.sh logs dev frontend 50    # 最后50行

# 配置新环境
./qsg-service.sh setup dev   # 首次需要运行
```

---

## 环境配置

### Main 环境（生产）
- **Worktree**: `/home/huajun/ai_projects/Qsg_Monitor-main`
- **分支**: `main`
- **后端**: 端口 8010
- **前端**: 端口 3000
- **访问**:
  - 后端 API: http://39.101.1.234:8010
  - 前端页面: http://39.101.1.234:3000
- **Systemd 服务**:
  - `qsg-main-backend.service`
  - `qsg-main-frontend.service`

### Dev 环境（开发/测试）
- **Worktree**: `/home/huajun/ai_projects/Qsg_Monitor`
- **分支**: `dev`
- **后端**: 端口 8001
- **前端**: 端口 3001
- **访问**:
  - 后端 API: http://39.101.1.234:8001
  - 前端页面: http://39.101.1.234:3001
- **Systemd 服务**:
  - `qsg-dev-backend.service`
  - `qsg-dev-frontend.service`

---

## 日志位置

所有日志统一存放在 `/nas/qsg_monitor/logs/`

```
/nas/qsg_monitor/logs/
├── backend-main.log      # Main 后端日志
├── frontend-main.log     # Main 前端日志
├── backend-dev.log       # Dev 后端日志
└── frontend-dev.log      # Dev 前端日志
```

**查看实时日志**:
```bash
tail -f /nas/qsg_monitor/logs/backend-main.log
tail -f /nas/qsg_monitor/logs/frontend-dev.log
```

---

## 部署流程

### Dev 环境开发
```bash
cd /home/huajun/ai_projects/Qsg_Monitor
git checkout dev
# ... 开发代码 ...
git add -A
git commit -m "feat: 新功能"
git push origin dev

# 重启 dev 环境测试
./scripts/qsg-service.sh restart dev
```

### Main 环境发布
```bash
# 方式1: 使用 redeploy-main.sh（推荐）
cd /home/huajun/ai_projects/Qsg_Monitor-main
./scripts/redeploy-main.sh

# 方式2: 手动合并
cd /home/huajun/ai_projects/Qsg_Monitor-main
git merge origin/dev --no-edit
cd frontend && NEXT_PUBLIC_API_BASE="http://39.101.1.234:8010" npm run build
cd /home/huajun/ai_projects/Qsg_Monitor/scripts
./qsg-service.sh restart main
```

---

## 常见问题

### 前端构建失败
```bash
# 清理并重新构建
cd /home/huajun/ai_projects/Qsg_Monitor/frontend
rm -rf .next
npm install
NEXT_PUBLIC_API_BASE="http://39.101.1.234:8001" npm run build
```

### 后端依赖问题
```bash
# 重新安装依赖
cd /home/huajun/ai_projects/Qsg_Monitor/service
source .venv/bin/activate
pip install -r requirements.txt
```

### 端口被占用
```bash
# 检查端口占用
netstat -tlnp | grep -E ":(8001|8010|3000|3001)"

# 杀死占用进程
kill <PID>
```

### 服务无法启动
```bash
# 检查 systemd 服务状态
systemctl --user status qsg-dev-backend
systemctl --user status qsg-dev-frontend

# 查看详细日志
journalctl --user -u qsg-dev-backend -n 50 --no-pager

# 重新加载配置
systemctl --user daemon-reload
```

---

## Bar 聚合相关

### 手动聚合历史数据
```bash
cd /home/huajun/ai_projects/Qsg_Monitor/service
source .venv/bin/activate

# DuckDB 直接处理（推荐用于大文件）
python -m app.market.aggregate_bars --date 20260911 --direct

# 流式聚合（统一架构）
python -m app.market.streaming_aggregate --date 20260911
```

### 查询 Bar 数据
```bash
# API 测试
curl "http://localhost:8010/market/bars?code=000070&trade_date=20260911&start_time=09:30:00&end_time=09:35:00" | jq '.'
```

---

## 监控与告警

### 服务健康检查
```bash
# 后端健康检查
curl http://localhost:8010/health
curl http://localhost:8001/health

# 前端可访问性
curl -I http://localhost:3000
curl -I http://localhost:3001
```

### 资源监控
```bash
# 内存使用
free -h

# 磁盘使用
df -h /nas/qsg_monitor

# 进程监控
ps aux | grep -E "(uvicorn|npm start)"
```

---

## 备份策略

### 日志备份
```bash
# 每月备份并压缩日志
cd /nas/qsg_monitor/logs
tar -czf backup-$(date +%Y%m).tar.gz *.log
mv backup-*.tar.gz /nas/qsg_monitor/backups/
```

### 数据库备份
```bash
# DuckDB 备份
cp /nas/qsg_monitor/data/bars.duckdb /nas/qsg_monitor/backups/bars-$(date +%Y%m%d).duckdb
```

---

## 安全注意事项

1. ⚠️ **不要在公网暴露开发环境** (dev 端口 8001/3001)
2. ⚠️ **定期更新依赖** (`npm audit fix`, `pip list --outdated`)
3. ⚠️ **监控磁盘空间** (日志和 CSV 文件会快速增长)
4. ⚠️ **定期备份数据库** (bars.duckdb 和 tushare.db)

---

## 更新记录

- **2026-09-13**: 创建统一服务管理工具 `qsg-service.sh`
- **2026-09-13**: 配置 dev 环境 systemd 服务
- **2026-09-13**: 修复 #34 Bar 聚合内存溢出问题
- **2026-09-13**: 新增流式 Bar 聚合架构

---

**编写**: Agent Kiro  
**最后更新**: 2026-09-13
