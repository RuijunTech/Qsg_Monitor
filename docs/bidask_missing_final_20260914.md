# 实时 bid/ask 数据缺失问题最终报告

**日期**: 2026-09-14 11:10  
**问题**: 实时 JSON 转发不包含 bid/ask 字段  
**状态**: ✅ 问题定位完成，方案明确

---

## 🎯 问题根源（已确认）

### 数据流对比

| 数据源 | bid/ask 字段 | 状态 |
|--------|-------------|------|
| **MDBX 数据库** | ✅ 有（10档） | 完整 |
| **CSV 导出** | ✅ 有（10档） | 完整 |
| **JSON 转发（51567）** | ❌ **无** | **缺失** |

### 验证结果

#### 1. C 结构体定义（quote_types.h）
```c
struct StockTickData {
    // ...
    float   BidPrice[10];    // ✅ 有
    int     BidVolume[10];   // ✅ 有
    float   AskPrice[10];    // ✅ 有
    int     AskVolume[10];   // ✅ 有
    // ...
};
```

#### 2. Rust 结构体（records.rs）
```rust
pub struct StockTickData {
    // ...
    pub bid_price: [f32; 10],   // ✅ 有
    pub bid_volume: [i32; 10],  // ✅ 有
    pub ask_price: [f32; 10],   // ✅ 有
    pub ask_volume: [i32; 10],  // ✅ 有
    // ...
}
```

#### 3. CSV 导出字段
```csv
code,time,price,...,bid_p1,bid_p2,...,bid_p10,bid_v1,...,bid_v10,ask_p1,...,ask_p10,ask_v1,...,ask_v10,...
```
✅ **完整的 10 档 bid/ask 数据**

#### 4. JSON 转发字段（实测）
```json
{
  "type": "tick",
  "code": "002986",
  "time": "11:05:33.000",
  "price": 13.19,
  "volume": 2195400,
  "amount": 28526386,
  "matchItems": 6370,
  "preClose": 13.09,
  "open": 13.0,
  "high": 13.24,
  "low": 12.83,
  "upLimit": 14.4,
  "downLimit": 11.78,
  "sendIdx": 1052526656,
  "recvIdx": 8809149
}
```
❌ **完全没有 bid/ask 字段**

---

## 📊 影响分析

### ❌ 受影响的功能
1. **封板状态推算** - 无法判断涨停是否封住
2. **封单金额计算** - 无法计算买卖盘压力
3. **集合竞价分析** - 无法分析挂单强弱（#49）
4. **盘口监控** - 无法实时监控买卖盘变化
5. **开板检测** - 无法判断开板时机

### ✅ 不受影响
1. **价格监控** - price 字段正常
2. **成交量监控** - volume/amount 正常
3. **涨跌停价格** - upLimit/downLimit 正常
4. **基础行情显示** - 开高低收正常

---

## 🔧 解决方案

### 方案 1: 修改 quote_server JSON 序列化 ⭐️ 推荐

#### 需要做的事
1. 找到 `quote_server` 的源码
2. 找到 JSON 序列化代码（可能在 `/srv/quote/src/`）
3. 添加 bid/ask 字段到 JSON 输出
4. 重新编译 `quote_server`
5. 重启服务

#### 优点
- ✅ 实时数据完整
- ✅ 低延迟
- ✅ 架构简单

#### 缺点
- ❌ 需要修改 C/C++ 代码
- ❌ 需要重新编译和部署

#### 实施步骤
```bash
# 1. 找到源码
ls /srv/quote/src/

# 2. 修改 JSON 序列化代码
# 添加 bid/ask 字段到 JSON 输出

# 3. 重新编译
cd /srv/quote/src/
make clean && make

# 4. 停止旧服务
~/live-quote/stop_listening.sh

# 5. 部署新版本
cp /srv/quote/quote_server ~/live-quote/

# 6. 启动新服务
~/live-quote/start_listening.sh

# 7. 验证
timeout 5 bash -c 'exec 3<>/dev/tcp/127.0.0.1/51567 && head -1 <&3' | jq '.bid_p1'
```

---

### 方案 2: 直接读取 MDBX 数据库

#### 架构
```
MDBX 数据库 → Rust FFI 读取 → Python Service → API
```

#### 需要做的事
1. 创建 Rust 库：实时读取 MDBX
2. Python 调用 Rust FFI
3. 定期刷新快照（100ms 一次）

#### 优点
- ✅ 完整的 bid/ask 数据
- ✅ 不需要修改 quote_server

#### 缺点
- ❌ 延迟较高（100ms）
- ❌ 需要开发新组件
- ❌ 架构复杂

---

### 方案 3: 仅使用回放模式 ✅ 临时方案

#### 当前状态
```bash
# 回放模式下 bid/ask 完整
curl -X POST http://localhost:8001/quote/switch \
  -d '{"mode": "replay", "date": "20260911", "speed": 1.0}'

# 验证
curl http://localhost:8001/market/stocks | jq '.stocks[0] | {bid_p1, ask_p1}'
# ✅ 有数据
```

#### 优点
- ✅ 立即可用
- ✅ bid/ask 数据完整
- ✅ 可以测试所有功能

#### 缺点
- ❌ 不是实时数据
- ❌ 只能回放历史

---

## 🎯 推荐方案

### 短期（今天）
**使用方案 3（回放模式）**
- 可以立即验证和测试封板推算逻辑
- 完整的 bid/ask 数据
- 确保业务逻辑正确

### 中期（本周）
**实施方案 1（修改 quote_server）**
- 最彻底的解决方案
- 实时数据 + 完整字段
- 架构最简单

### 实施步骤
```bash
# 1. 今天：切换到回放模式测试
curl -X POST http://localhost:8001/quote/switch \
  -d '{"mode": "replay", "date": "20260911", "speed": 1.0}'

# 2. 验证封板推算逻辑
./scripts/check_data_flow.sh
# 应该看到 bid/ask 数据正常

# 3. 本周：找到 quote_server 源码
ls /srv/quote/src/

# 4. 修改 JSON 序列化，添加 bid/ask
# 需要您提供源码位置

# 5. 重新编译和部署
# 待确认编译环境
```

---

## 📝 需要的信息

### 请您提供

#### 1. quote_server 源码位置
```bash
# 可能的位置
/srv/quote/src/
~/live-quote/rust-src/
```

#### 2. JSON 序列化代码
- 在哪个文件？
- 是 C++ 还是 Rust？
- 如何添加字段到 JSON 输出？

#### 3. 编译环境
- 编译器版本？
- 依赖库？
- 编译命令？

---

## 📊 当前可用的数据

### ✅ 可以立即使用
```bash
# CSV 导出（完整 bid/ask）
head -2 /nas/qsg_monitor/csv/live-quote/20260911/tick.csv | cut -c1-200

# 回放模式（完整 bid/ask）
curl http://localhost:8001/market/stocks | jq '.stocks[0]'
```

### ❌ 实时 JSON 缺失
```bash
# 实时 JSON（无 bid/ask）
timeout 5 bash -c 'exec 3<>/dev/tcp/127.0.0.1/51567 && head -1 <&3'
# 只有 price/volume/amount 等基础字段
```

---

## 🚀 后续行动

### 立即
- [x] 切换到回放模式
- [ ] 验证封板推算逻辑
- [ ] 测试所有依赖 bid/ask 的功能

### 本周
- [ ] 获取 quote_server 源码访问权限
- [ ] 找到 JSON 序列化代码
- [ ] 修改添加 bid/ask 字段
- [ ] 重新编译和部署

### 长期
- [ ] 监控 bid/ask 数据质量
- [ ] 添加 bid/ask 完整性检查到健康检查
- [ ] 文档化实时数据字段规范

---

## 📚 相关文档

- `~/live-quote/README.md` - 行情服务文档
- `~/live-quote/docs/LOCAL_JSON_FEED.md` - JSON 接口说明
- `~/live-quote/archive/20260909/quote_types(1).h` - C 结构体定义
- `~/live-quote/rust-src/src/records.rs` - Rust 结构体定义

---

**下一步：请确认方案选择，并提供 quote_server 源码位置！**
