# 静态快照运维手册

**版本**: v1.0  
**日期**: 2026-09-13

---

## 📋 快照系统说明

### 功能
每日生成盘前静态快照，包含：
- 前一交易日收盘价
- 涨停价、跌停价
- 题材、概念（待实现）

### 数据路径
```
/nas/qsg_monitor/snapshots/{date}/
  ├── pre_open.json    # 盘前快照
  └── metadata.json    # 元数据
```

---

## 🔧 日常运维

### 1. 生成每日快照

#### 手动生成
```bash
cd /home/huajun/ai_projects/Qsg_Monitor

# 生成指定日期的快照
python -m scripts.generate_daily_snapshot --date 20260911

# 强制覆盖已存在的快照
python -m scripts.generate_daily_snapshot --date 20260911 --force
```

#### 自动化（Cron）
```bash
# 编辑 crontab
crontab -e

# 每日 08:00 自动生成快照（交易日前）
0 8 * * * cd /home/huajun/ai_projects/Qsg_Monitor && /usr/bin/python3 -m scripts.generate_daily_snapshot --date $(date +\%Y\%m\%d) >> /nas/qsg_monitor/logs/snapshot-gen.log 2>&1
```

### 2. 验证快照完整性

```bash
# 验证指定日期的快照
python -m scripts.generate_daily_snapshot --date 20260911 --verify

# 输出示例：
# 📋 快照验证结果（20260911）
# 
# 文件存在: ✅
# 文件大小: 19.9 KB
# 股票数量: 62
# 
# 检查项目:
#   ✅ file_size: 文件大小: 19.9 KB
#   ✅ json_valid: JSON 格式正确
#   ✅ required_fields: 必需字段完整
#   ✅ stock_count: 股票数量: 62
#   ✅ stock_fields: 股票字段完整
# 
# 总体结果: ✅ 通过
```

### 3. 测试 API

```bash
# 获取静态快照
curl "http://localhost:8001/market/snapshot-static?date=20260911" | jq '.'

# 检查返回数据
curl -s "http://localhost:8001/market/snapshot-static?date=20260911" | jq '{date, type, total, sample: .stocks[0]}'
```

---

## 🚨 常见问题

### Q1: 快照生成失败 - "前一交易日的 tick 文件不存在"

**原因**：前一交易日的数据文件缺失

**解决**：
```bash
# 检查可用日期
ls -la /nas/qsg_monitor/csv/live-quote/

# 如果 20260910 不存在，跳过或使用更早的日期
python -m scripts.generate_daily_snapshot --date 20260909
```

### Q2: API 返回 404 - "日期的快照不存在"

**原因**：快照文件未生成

**解决**：
```bash
# 生成快照
python -m scripts.generate_daily_snapshot --date 20260911

# 验证生成成功
python -m scripts.generate_daily_snapshot --date 20260911 --verify
```

### Q3: 快照数据不完整（股票数量很少）

**原因**：源数据文件不完整

**检查**：
```bash
# 检查源文件大小
ls -lh /nas/qsg_monitor/csv/live-quote/20260910/

# 完整数据文件应该 > 50MB
# 如果只有几 KB，说明数据不全
```

**解决**：
- 重新下载完整的 tick 数据
- 或使用其他日期的数据

### Q4: 服务器重启后快照丢失

**原因**：快照存储在 `/nas` 挂载点

**检查**：
```bash
# 检查 NAS 是否挂载
df -h | grep nas

# 如果未挂载，重新挂载
mount /nas/qsg_monitor
```

### Q5: JSON 解析失败

**原因**：快照文件损坏

**解决**：
```bash
# 检查文件内容
head -50 /nas/qsg_monitor/snapshots/20260911/pre_open.json

# 重新生成
python -m scripts.generate_daily_snapshot --date 20260911 --force

# 验证
python -m scripts.generate_daily_snapshot --date 20260911 --verify
```

---

## 🔄 服务器重启流程

### 1. 重启前检查

```bash
# 检查快照目录是否正常
ls -la /nas/qsg_monitor/snapshots/

# 备份重要快照（可选）
tar -czf snapshots-backup-$(date +%Y%m%d).tar.gz /nas/qsg_monitor/snapshots/
```

### 2. 重启后验证

```bash
# 1. 检查 NAS 挂载
df -h | grep nas

# 2. 检查快照文件
ls -la /nas/qsg_monitor/snapshots/

# 3. 测试 API
curl "http://localhost:8001/market/snapshot-static?date=20260911"

# 4. 如果 API 不可用，重启服务
cd /home/huajun/ai_projects/Qsg_Monitor/scripts
./qsg-service.sh restart dev
```

---

## 📊 监控指标

### 关键指标

| 指标 | 正常值 | 告警阈值 |
|------|--------|----------|
| 快照文件大小 | > 10 KB | < 1 KB |
| 股票数量 | 50+ | < 10 |
| 生成时间 | < 5 秒 | > 30 秒 |
| API 响应时间 | < 100ms | > 1s |

### 监控脚本

```bash
#!/bin/bash
# /home/huajun/scripts/check_snapshot_health.sh

DATE=$(date +%Y%m%d)
SNAPSHOT="/nas/qsg_monitor/snapshots/${DATE}/pre_open.json"

# 检查文件存在
if [ ! -f "$SNAPSHOT" ]; then
    echo "❌ 快照文件不存在: $SNAPSHOT"
    exit 1
fi

# 检查文件大小
SIZE=$(stat -c%s "$SNAPSHOT")
if [ "$SIZE" -lt 1024 ]; then
    echo "❌ 快照文件过小: ${SIZE} bytes"
    exit 1
fi

# 检查股票数量
COUNT=$(jq '.stock_count' "$SNAPSHOT")
if [ "$COUNT" -lt 10 ]; then
    echo "❌ 股票数量过少: $COUNT"
    exit 1
fi

echo "✅ 快照健康检查通过"
echo "   日期: $DATE"
echo "   文件大小: $((SIZE / 1024)) KB"
echo "   股票数量: $COUNT"
```

---

## 📦 数据备份

### 备份策略

```bash
# 每周备份一次快照
0 2 * * 0 tar -czf /backup/snapshots-$(date +\%Y\%m\%d).tar.gz /nas/qsg_monitor/snapshots/ && find /backup -name "snapshots-*.tar.gz" -mtime +30 -delete
```

### 恢复流程

```bash
# 1. 解压备份
tar -xzf /backup/snapshots-20260913.tar.gz -C /tmp/

# 2. 恢复到正确位置
cp -r /tmp/nas/qsg_monitor/snapshots/* /nas/qsg_monitor/snapshots/

# 3. 验证
ls -la /nas/qsg_monitor/snapshots/
```

---

## 🔐 权限管理

### 文件权限

```bash
# 快照目录应该可读可写
chmod 755 /nas/qsg_monitor/snapshots/
chmod 644 /nas/qsg_monitor/snapshots/*/pre_open.json

# 生成脚本可执行
chmod +x scripts/generate_daily_snapshot.py
```

### 用户权限

```bash
# 确保运行用户有权限
chown -R huajun:huajun /nas/qsg_monitor/snapshots/
```

---

## 📈 性能优化

### 大数据量优化

**问题**：当股票数量达到 5000+ 时，文件 > 1MB

**优化**：
1. 启用 gzip 压缩
2. 分页加载
3. 缓存热点数据

```python
# API 分页示例
@router.get("/snapshot-static")
def get_static_snapshot(date: str, page: int = 1, page_size: int = 100):
    # 分页逻辑
    start = (page - 1) * page_size
    end = start + page_size
    stocks = data['stocks'][start:end]
    return {"stocks": stocks, "page": page, "total_pages": ...}
```

---

## 🔍 调试技巧

### 1. 查看生成日志

```bash
# 详细日志
python -m scripts.generate_daily_snapshot --date 20260911 2>&1 | tee snapshot-gen.log

# 查看错误
grep "❌\|ERROR" snapshot-gen.log
```

### 2. 手动检查数据

```bash
# 查看原始 CSV
head -100 /nas/qsg_monitor/csv/live-quote/20260910/limit_tick.csv

# 统计股票数量
awk -F',' '{print $1}' /nas/qsg_monitor/csv/live-quote/20260910/limit_tick.csv | sort -u | wc -l
```

### 3. JSON 格式化

```bash
# 美化输出
cat /nas/qsg_monitor/snapshots/20260911/pre_open.json | jq '.' | less

# 提取特定字段
jq '.stocks[] | select(.code == "000070")' /nas/qsg_monitor/snapshots/20260911/pre_open.json
```

---

## 📞 应急联系

### 问题上报

1. 检查本文档的常见问题
2. 运行健康检查脚本
3. 收集错误日志
4. 提交 GitHub Issue

### 快速恢复

```bash
# 1. 停止服务
./qsg-service.sh stop dev

# 2. 清理缓存
rm -rf /tmp/qsg_monitor_cache/*

# 3. 重新生成快照
python -m scripts.generate_daily_snapshot --date $(date +%Y%m%d) --force

# 4. 启动服务
./qsg-service.sh start dev

# 5. 验证
curl "http://localhost:8001/market/snapshot-static?date=$(date +%Y%m%d)"
```

---

## ✅ 检查清单

### 每日检查
- [ ] 快照已生成
- [ ] 文件大小正常（> 10KB）
- [ ] 股票数量正常（> 50）
- [ ] API 可访问

### 每周检查
- [ ] 快照已备份
- [ ] 旧快照已清理（保留最近 30 天）
- [ ] 磁盘空间充足

### 每月检查
- [ ] 验证所有快照完整性
- [ ] 更新 Cron 任务
- [ ] 回顾错误日志

---

**最后更新**: 2026-09-13  
**维护人员**: huajun
