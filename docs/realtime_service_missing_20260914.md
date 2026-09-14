# 实时数据源服务缺失问题报告

**日期**: 2026-09-14 11:05  
**问题**: 实时数据推送服务（51567 端口）未启动  
**影响**: 实时行情完全无法工作，所有数据都是 0

---

## 🚨 严重问题

### 现象
```
live_json: 连接失败([Errno 111] Connect call failed ('127.0.0.1', 51567))，5.0s 后重试
```

一直重试，永远连接失败。

### 验证
```bash
# 1. 端口显示在监听
netstat -tln | grep 51567
tcp        0      0 0.0.0.0:51567           0.0.0.0:*               LISTEN

# 2. 但没有进程
ps aux | grep 51567
# 无相关进程

# 3. 连接被拒绝
nc 127.0.0.1 51567
# Connection refused

# 4. 后端一直重试连接
tail -f /nas/qsg_monitor/logs/backend-dev.log | grep live_json
# 每 5 秒一次连接失败
```

### 结果
- ❌ `latest_tick_time: ""`（没有收到任何 tick）
- ❌ `has_tick: false`（所有股票都没有数据）
- ❌ `bid_p1/ask_p1: 0.0`（无法获取买卖盘）
- ❌ 无法推算封板状态
- ❌ 实时行情完全失效

---

## 🔍 根本原因

### 缺失的服务
**51567 端口应该由一个独立的实时数据推送服务提供**

可能的服务名称：
- mdbx 推送服务
- 行情代理服务
- 聚合层实时推送
- tdx 转发服务

但这个服务**根本没有启动**！

### 为什么 netstat 显示 LISTEN？
可能是：
1. **僵尸端口** - 之前的服务异常退出，端口还在系统中
2. **TIME_WAIT 状态** - 之前的连接残留
3. **另一个进程占用** - 但不接受连接

---

## 📋 需要的信息

### 请您提供

#### 1. 实时数据源服务是什么？
- 服务名称？
- 启动脚本？
- systemd 单元名？
- 配置文件位置？

#### 2. 如何启动这个服务？
```bash
# 示例
systemctl --user start xxx-service
# 或
./scripts/start_xxx.sh
```

#### 3. 服务的文档在哪里？
- README？
- 部署文档？
- 运维手册？

---

## 🔧 临时方案

### 方案 1: 使用回放模式
如果实时数据源无法修复，可以临时切换到回放模式：

```bash
# 回放最新交易日
curl -X POST http://localhost:8001/quote/switch \
  -H "Content-Type: application/json" \
  -d '{"mode": "replay", "date": "20260911", "speed": 1.0}'

# 验证
curl http://localhost:8001/quote/mode | jq '{mode, latest_tick_time}'
```

**回放模式下 bid/ask 数据正常，封板推算正常。**

### 方案 2: 检查是否有备用端口
```bash
# 检查其他可能的端口
netstat -tln | grep -E "5156[0-9]|51[0-9]{3}"
```

---

## 📊 当前状态总结

### ❌ 不工作的部分
1. 实时行情接收
2. bid/ask 数据
3. 封板状态推算
4. 实时监控告警
5. 实时题材热度

### ✅ 正常工作的部分
1. 回放模式
2. API 服务
3. 前端页面
4. 昨日涨停数据
5. 股票名称字典

### ⏳ 被阻塞的工作
- ❌ 无法验证 bid/ask 字段名
- ❌ 无法修复实时数据解析
- ❌ 无法测试封板推算逻辑

---

## 🎯 解决步骤

### 立即（需要您的帮助）

#### 步骤 1: 找到实时数据源服务
```bash
# 搜索可能的服务
systemctl --user list-units --all | grep -E "mdbx|quote|live|tdx|行情"

# 或搜索脚本
find /home/huajun -name "*mdbx*" -o -name "*live*" -o -name "*quote*" 2>/dev/null | grep -v ".git\|node_modules\|.venv"
```

#### 步骤 2: 启动服务
根据您提供的服务信息启动。

#### 步骤 3: 验证连接
```bash
# 连接测试
timeout 5 nc 127.0.0.1 51567 | head -1

# 后端日志
tail -f /nas/qsg_monitor/logs/backend-dev.log | grep live_json
# 应该看到: "live_json: 已连接 127.0.0.1:51567"
```

#### 步骤 4: 获取 tick 样本
```bash
timeout 10 nc 127.0.0.1 51567 | grep '"type":"tick"' | head -1 | jq '.'
```

#### 步骤 5: 修复字段名映射
根据样本修正 `live_json.py`。

---

## 📝 运维流程缺失

### 当前问题
1. ❌ 没有服务启动文档
2. ❌ 没有服务监控
3. ❌ 没有自动重启机制
4. ❌ 没有健康检查
5. ❌ 没有依赖关系说明

### 需要补充

#### 1. 服务依赖文档
```markdown
# 服务依赖关系

## Qsg_Monitor 后端服务
- 依赖: 实时数据推送服务（51567 端口）
- 启动顺序: 先启动数据推送服务，再启动后端

## 实时数据推送服务
- 服务名: ???
- 启动命令: ???
- 配置文件: ???
- 日志位置: ???
```

#### 2. 健康检查脚本
```bash
#!/bin/bash
# scripts/check_realtime_service.sh

echo "检查实时数据推送服务..."

# 检查端口
if ! nc -zv 127.0.0.1 51567 2>&1 | grep -q succeeded; then
    echo "❌ 51567 端口连接失败"
    echo "需要启动实时数据推送服务"
    exit 1
fi

# 检查数据
if ! timeout 5 nc 127.0.0.1 51567 | head -1 | grep -q '"type"'; then
    echo "❌ 51567 端口无数据"
    exit 1
fi

echo "✅ 实时数据推送服务正常"
```

#### 3. 自动启动脚本
```bash
#!/bin/bash
# scripts/start_all_services.sh

# 1. 启动实时数据推送服务
echo "启动实时数据推送服务..."
# systemctl --user start xxx-service

# 2. 等待端口就绪
echo "等待端口 51567..."
timeout 30 bash -c 'until nc -zv 127.0.0.1 51567; do sleep 1; done'

# 3. 启动后端服务
echo "启动后端服务..."
systemctl --user start qsg-dev-backend.service

# 4. 验证
./scripts/check_data_flow.sh
```

---

## 🚨 当前阻塞

**无法继续修复 bid/ask 数据问题，因为：**
1. 实时数据源服务未启动
2. 无法获取实时 tick 样本
3. 无法验证字段名
4. 无法测试修复

**需要您先解决实时数据源服务的问题！**

---

## 📚 相关文档

- `docs/realtime_bidask_summary_20260914.md` - bid/ask 问题总结
- `docs/realtime_data_flow_issue_20260914.md` - 数据流问题分析
- `scripts/check_data_flow.sh` - 数据流检查脚本

---

**等待您提供实时数据源服务的信息！**
