# 实时行情数据流问题排查与修复

**日期**: 2026-09-14 10:50  
**问题**: 实时行情下没有 bid/ask 数据，无法推算封板状态  
**影响**: 封板检测、封单金额计算等核心功能失效

---

## 🔍 问题现象

### 用户报告
实时行情下没有从 tick 中获得：
- 卖一买一（bid_p1/ask_p1, bid_v1/ask_v1）
- 自动推算封板状态
- 封单金额

**但回放中这些功能正常！**

### 实际验证
```bash
# 检查市场快照
curl http://localhost:8001/market/stocks | jq '.stocks[0] | {bid_p1, bid_v1, ask_p1, ask_v1}'

# 结果：全部为 0
{
  "bid_p1": 0.0,
  "bid_v1": 0,
  "ask_p1": 0.0,
  "ask_v1": 0
}
```

---

## 📊 数据流架构（需要文档化）

### 当前系统架构
```
数据源 → QuoteSource → QuoteControl → market.tick_cache → API
```

### 两种数据源

#### 1. 回放模式（CSV）
```
CSV 文件 → CsvReplayQuoteSource 
         → parse_tick_row() 
         → QuoteTick（完整字段）
```

**文件**: `service/app/quote/source.py`
```python
def parse_tick_row(row: dict[str, str]) -> QuoteTick | None:
    return QuoteTick(
        code=row["code"],
        ...
        bid_p1=float(row.get("bid_p1") or 0),  # ✅ 正确解析
        bid_v1=int(float(row.get("bid_v1") or 0)),
        ask_p1=float(row.get("ask_p1") or 0),
        ask_v1=int(float(row.get("ask_v1") or 0)),
    )
```

#### 2. 实时模式（JSON Socket）
```
nc 127.0.0.1:51567 → LiveJsonQuoteSource 
                   → parse_tick_line() 
                   → QuoteTick（???）
```

**文件**: `service/app/quote/live_json.py`
```python
def parse_tick_line(line: str) -> QuoteTick | None:
    data = json.loads(line)
    return QuoteTick(
        code=data["code"],
        ...
        # ⚠️ 字段名猜测！注释说"待明日开盘验证"
        bid_p1=float(data.get("bidP1") or data.get("bid_p1") or 0),
        bid_v1=int(float(data.get("bidV1") or data.get("bid_v1") or 0)),
        ask_p1=float(data.get("askP1") or data.get("ask_p1") or 0),
        ask_v1=int(float(data.get("askV1") or data.get("ask_v1") or 0)),
    )
```

---

## 🐛 根本原因

### 问题 1: 实时数据源字段名不确定
`live_json.py` 注释写着：
```python
# 买卖一档 —— JSON 字段名待明日开盘用实际 tick 验证
# 候选字段名：bidP1/bidV1/askP1/askV1 或 bid_p1/bid_v1/ask_p1/ask_v1
```

**这是严重的技术债！**

### 问题 2: 缺少运维检查流程
- ❌ 没有明确的数据源验证方法
- ❌ 不知道实时数据从哪里来（51567端口？聚合层？）
- ❌ 无法快速验证字段名
- ❌ 浪费时间猜测和试错

### 问题 3: 实时 vs 回放不一致
- 回放：字段名确定，数据完整 ✅
- 实时：字段名猜测，数据全是 0 ❌

---

## 🔧 立即修复方案

### 步骤 1: 验证实时数据源

**检查 51567 端口是否有数据**:
```bash
# 连接端口并查看原始数据
timeout 5 nc 127.0.0.1 51567 | head -10

# 如果有数据，提取一个 tick 样本
timeout 5 nc 127.0.0.1 51567 | grep '"type":"tick"' | head -1 | jq '.'
```

**预期输出**:
```json
{
  "type": "tick",
  "code": "000001",
  "time": "10:50:00",
  "price": 10.5,
  "preClose": 10.0,
  ...
  "bidP1": 10.49,  // 或 bid_p1?
  "bidV1": 50000,
  "askP1": 10.51,
  "askV1": 30000
}
```

### 步骤 2: 确认字段名
根据实际数据，修正 `live_json.py` 中的字段名映射。

### 步骤 3: 添加数据完整性日志
在 `parse_tick_line` 中添加：
```python
if tick.bid_p1 == 0 and tick.ask_p1 == 0:
    logger.warning("⚠️ tick 缺少 bid/ask 数据: code=%s time=%s", 
                   tick.code, tick.time)
```

---

## 📋 长期改进：数据流检查文档

需要创建 `docs/data_flow_operations.md`，包含：

### 1. 数据源清单
```markdown
## 数据源清单

### 实时行情
- **来源**: 127.0.0.1:51567（mdbx 推送）
- **格式**: JSON Lines（每行一个 JSON 对象）
- **类型**: tick / order / index
- **必需字段**: code, time, price, bidP1, bidV1, askP1, askV1
- **检查命令**: `timeout 5 nc 127.0.0.1 51567 | grep '"type":"tick"' | head -1`

### 回放行情
- **来源**: `/nas/qsg_monitor/quote_export/{date}.csv`
- **格式**: CSV（含表头）
- **必需字段**: code, time, price, bid_p1, bid_v1, ask_p1, ask_v1
- **检查命令**: `head -2 /nas/qsg_monitor/quote_export/20260911.csv`
```

### 2. 快速检查脚本
```bash
#!/bin/bash
# scripts/check_data_flow.sh

echo "=== 数据流检查 ==="

# 1. 检查行情模式
echo "1. 行情模式："
curl -s http://localhost:8001/quote/mode | jq '{mode, latest_tick_time}'

# 2. 检查实时端口
echo "2. 实时端口（51567）："
timeout 2 nc -zv 127.0.0.1 51567 2>&1 | grep -q "succeeded" && echo "✅ 连接成功" || echo "❌ 连接失败"

# 3. 检查 bid/ask 数据
echo "3. bid/ask 数据："
curl -s http://localhost:8001/market/stocks | jq '.stocks[0] | {code, bid_p1, bid_v1, ask_p1, ask_v1}'

# 4. 检查样本 tick
echo "4. 样本 tick（5秒）："
timeout 5 nc 127.0.0.1 51567 | grep '"type":"tick"' | head -1 | jq '{code, time, bidP1, bidV1, askP1, askV1}'
```

### 3. 故障排查流程
```markdown
## 故障排查流程

### 问题：实时行情下 bid/ask 全是 0

#### 步骤 1: 检查数据源
```bash
./scripts/check_data_flow.sh
```

#### 步骤 2: 验证端口数据
- 如果端口无数据 → 检查 mdbx 推送服务
- 如果端口有数据但无 bid/ask → 检查字段名映射

#### 步骤 3: 验证字段名
```bash
# 提取实际字段名
timeout 5 nc 127.0.0.1 51567 | grep '"type":"tick"' | head -1 | jq 'keys'
```

#### 步骤 4: 修正代码
根据实际字段名，修改 `service/app/quote/live_json.py`
```

### 4. 开发规范
```markdown
## 开发规范

### 数据字段映射规范

1. **禁止字段名猜测**
   - ❌ 不允许：`data.get("bidP1") or data.get("bid_p1")`
   - ✅ 必须：先验证实际字段名，然后硬编码

2. **必须有数据样本**
   - 代码中必须注释真实的数据样本
   - 示例：
     ```python
     # 实际 tick 样本（2026-09-11 09:30:00）:
     # {"type":"tick","code":"000001","bidP1":10.5,"bidV1":5000,...}
     ```

3. **必须有验证日志**
   - 解析失败时明确记录
   - 缺少关键字段时告警

4. **回放和实时必须一致**
   - 使用相同的字段名
   - 使用相同的处理逻辑
   - 差异必须在文档中说明
```

---

## 🎯 行动计划

### 立即（今天）
- [ ] 运行 `./scripts/check_data_flow.sh` 检查数据流
- [ ] 提取实时 tick 样本，确认字段名
- [ ] 修正 `live_json.py` 的字段映射
- [ ] 验证修复后 bid/ask 数据正确

### 短期（本周）
- [ ] 创建 `docs/data_flow_operations.md`
- [ ] 创建 `scripts/check_data_flow.sh`
- [ ] 添加启动时的 bid/ask 数据检查
- [ ] 添加实时监控：bid/ask 全是 0 时告警

### 中期（下周）
- [ ] 统一回放和实时的字段名（都用下划线 or 都用驼峰）
- [ ] 添加数据完整性指标到健康检查
- [ ] 文档化所有数据源和字段映射

---

## 📝 经验教训

### 1. 技术债必须及时还
```python
# ❌ 这种注释就是技术债警报
# 买卖一档 —— JSON 字段名待明日开盘用实际 tick 验证
```

**正确做法**:
- 开盘第一时间验证
- 验证后立即删除注释
- 添加实际数据样本

### 2. 不要猜测，要验证
```python
# ❌ 猜测多个可能的字段名
bid_p1=float(data.get("bidP1") or data.get("bid_p1") or 0)

# ✅ 验证后硬编码
bid_p1=float(data["bidP1"])  # 实测字段名，见样本注释
```

### 3. 文档比代码更重要
- 代码会变，文档不会
- 运维流程必须文档化
- 故障排查必须标准化

---

## ✅ 下一步

**您的要求**:
> 需要加入开发/运维流程中，明确数据获取方式，下次能跳过不必要的猜测

**我将创建**:
1. `docs/data_flow_operations.md` - 数据流运维文档
2. `scripts/check_data_flow.sh` - 快速检查脚本
3. 修复 `live_json.py` - 正确的字段映射

**请您确认**:
1. 实时数据确实来自 127.0.0.1:51567？
2. 还是有其他数据源（聚合层）？
3. 字段名验证后，是否需要我立即修复？

---

**等待您的确认后继续修复！**
