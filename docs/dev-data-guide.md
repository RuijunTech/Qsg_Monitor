# 开发与实盘数据使用规范

> 本文档规定 Qsg_Monitor 在不同运行模式下的行情数据获取方式、切换流程和验证标准。
> 所有开发测试必须遵循本规范，确保开发环境行为与实盘一致。

---

## 一、数据来源全景

```
/srv/quote/quote_server（工作日 09:00–16:00 运行）
          │
          ├─► MDBX 落库  /srv/quote/data/<YYYYMMDD>/mdbx.dat   ← 持久化，盘后仍可读
          │     key: RecvIdx(u64)  value: StockTickData(260B) / StepData(96B) / IndexData(80B)
          │
          └─► JSON 流   127.0.0.1:51567                         ← 实时，连接后只收新数据
                JSON Lines，每行一条，tick/order/index 三类
                ⚠ order 行有两个 type 键，必须正则取第一个

已知限制：
  - MDBX 单日上限约 60G（实测），达上限后 quote_server 停止写库和 JSON 推送
  - JSON 流只推送连接后的新数据，断线不补历史
  - 集合竞价（9:15–9:25）tick 有价格/挂单但无成交（acc_volume 不增加）
  - 所有时段判断必须用 tick.time（交易所时间戳），禁止用本地系统时间
```

---

## 二、三种运行模式

| 模式 | 适用场景 | 数据来源 | 启动方式 |
|---|---|---|---|
| **CSV 回放** | 开发/单元测试/CI | NAS 历史 CSV 文件 | `QUOTE_REPLAY_CSV=...` |
| **MDBX 回放** | 收盘后验证/全量回测 | MDBX 落库（稀疏复制后读）| `QUOTE_REPLAY_CSV=...`（导出后） |
| **实时模式** | 实盘/交易时段验证 | JSON 流 51567 | 不设 `QUOTE_REPLAY_CSV` |

---

## 三、CSV 回放模式（开发标准模式）

### 数据存放位置

```
/nas/qsg_monitor/csv/live-quote/
├── 20260909/
│   ├── tick.csv           # 全量 tick（可选，体积大）
│   └── tick_100k.csv      # 采样 10 万行（开发用）
├── 20260910/
│   ├── limit_tick.csv     # 仅涨停标的 tick（推荐，体积小）
│   └── limit_order.csv    # 仅涨停标的 order（推荐）
└── ...
```

### 数据准备流程

```bash
# 步骤1：稀疏复制 MDBX（绕过锁文件权限问题，秒级完成）
DATE=20260910
mkdir -p /tmp/qcopy/$DATE
cp --sparse=always /srv/quote/data/$DATE/mdbx.dat /tmp/qcopy/$DATE/mdbx.dat

# 步骤2a：导出全量 tick（磁盘充足时）
mkdir -p /nas/qsg_monitor/csv/live-quote/$DATE
/srv/quote/bin/quote_export /tmp/qcopy/$DATE --only tick \
    --out /nas/qsg_monitor/csv/live-quote/$DATE/

# 步骤2b：只导出涨停标的 tick+order（推荐，体积小）
cd /home/huajun/ai_projects/Qsg_Monitor
python3 tools/export_limit_ticks.py \
    --dbdir /tmp/qcopy/$DATE \
    --out /nas/qsg_monitor/csv/live-quote/$DATE/ \
    --prev-date $(date -d "$DATE - 1 day" +%Y%m%d)  # 用前日数据判断连板

# 步骤3：清理临时复制（可选，节省 /tmp 空间）
rm /tmp/qcopy/$DATE/mdbx.dat
```

### 启动服务（CSV 回放）

```bash
# service/.env.dev
QUOTE_REPLAY_CSV=/nas/qsg_monitor/csv/live-quote/20260910/limit_tick.csv
QUOTE_PREV_DATE=20260909   # 用于连板判定
QUOTE_REPLAY_DELAY=0       # 0=全速回放，0.01=模拟实时节奏

bash scripts/start-dev.sh  # 后端 :8001，前端 :3001
```

### CLI 验证（CSV 回放）

```bash
cd /home/huajun/ai_projects/Qsg_Monitor/service

# 快速验证（10秒采样后退出，打印分类结果）
.venv/bin/python ../tools/market_check.py \
    --date 20260909 \
    --csv /nas/qsg_monitor/csv/live-quote/20260910/limit_tick.csv \
    --once

# 持续滚动监控（5秒刷新）
.venv/bin/python ../tools/market_check.py \
    --date 20260909 \
    --csv /nas/qsg_monitor/csv/live-quote/20260910/limit_tick.csv
```

---

## 四、MDBX 直读模式（Rust，收盘后验证）

适用于：收盘后需要读取完整落库数据（不经 CSV 中转），或接入 qsg-aggregation 的 Rust 信号计算。

### 权限绕过（稀疏复制）

```bash
# MDBX 打开需要写锁文件（mdbx.lck），/srv/quote 对普通用户不可写
# 解决：稀疏复制 mdbx.dat 到本地可写目录，新建自己的 mdbx.lck
DATE=20260910
mkdir -p /tmp/qcopy/$DATE
cp --sparse=always /srv/quote/data/$DATE/mdbx.dat /tmp/qcopy/$DATE/mdbx.dat
# 验证
/srv/quote/bin/quote_query /tmp/qcopy/$DATE
```

### Rust 读取接口（quotedb crate）

源码：`/srv/quote/src/rust.tar.gz` → 解压后 `/tmp/rust-src/`

```rust
use quotedb::{QuoteDb, Category};
use quotedb::records::StockTickData;

let db = QuoteDb::open(dir)?;              // 只读打开（需可写目录）
let count = db.count(Category::Tick)?;
let latest = db.latest(Category::Tick, 10)?;
let range = db.read_range(Category::Tick, from, n)?;  // from=RecvIdx, n=0读到末尾

// 解码
for (recv_idx, bytes) in &latest {
    if let Some(tick) = StockTickData::decode(bytes) {
        println!("{} {} {}", tick.code, tick.price, tick.upper_limit);
    }
}
```

关键字段（StockTickData, 260B）：
- `code`: 6 位纯代码
- `price`, `upper_limit`, `lower_limit`, `pre_close`, `open`
- `bid_price[0]`/`bid_volume[0]`：买一价/量（单位：股）
- `ask_price[0]`/`ask_volume[0]`：卖一价/量（单位：股）
- `recv_idx`：MDBX key，当日按类别递增

### 增量消费（持久化游标）

```rust
// 记录已处理到的 recv_idx，重启后从 +1 继续
let next = last_recv_idx + 1;
let new_ticks = db.read_range(Category::Tick, next, 0)?;
```

---

## 五、实时模式（交易时段）

### 前提条件

- 交易日 09:00–16:00，`quote_server` 运行中（`systemctl status quote`）
- JSON 流 `127.0.0.1:51567` 可连通
- ⚠ MDBX 日内达到 ~60G 上限后，JSON 流也会停止推送（已知限制）

### 启动服务（实时模式）

```bash
# service/.env.dev —— 注释掉 QUOTE_REPLAY_CSV 即进入实时模式
# QUOTE_REPLAY_CSV=...   ← 注释掉
QUOTE_PREV_DATE=20260910  # 昨日交易日，用于连板判定，每日更新

bash scripts/start-dev.sh
```

### CLI 实时验证

```bash
cd /home/huajun/ai_projects/Qsg_Monitor/service

# 实时滚动监控（5秒刷新，Ctrl+C 退出）
.venv/bin/python ../tools/market_check.py --date 20260910

# 快速采样（10秒后打印一次退出）
.venv/bin/python ../tools/market_check.py --date 20260910 --once
```

### 连通性验证

```bash
# 确认 JSON 流有数据（非集合竞价时段应有 tick）
timeout 10 python3 /srv/quote/examples/local_json_feed.py --count 20

# 确认今日 MDBX 有数据
cp --sparse=always /srv/quote/data/$(date +%Y%m%d)/mdbx.dat /tmp/qcheck/mdbx.dat
/srv/quote/bin/quote_query /tmp/qcheck
```

---

## 六、模式切换流程

### 开发 → 实时

```bash
# 1. 编辑 service/.env.dev
#    注释 QUOTE_REPLAY_CSV
#    更新 QUOTE_PREV_DATE 为昨日交易日

# 2. 重启后端
kill $(pgrep -f "uvicorn.*8001"); cd service
set -a; source .env.dev; set +a
nohup .venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8001 \
    >> /nas/qsg_monitor/logs/backend-dev.log 2>&1 &

# 3. 验证
curl http://localhost:8001/health
python3 ../tools/market_check.py --date $QUOTE_PREV_DATE --once
```

### 实时 → 开发（收盘后准备次日数据）

```bash
DATE=$(date +%Y%m%d)
PREV=$(date -d "yesterday" +%Y%m%d)

# 1. 导出涨停标的数据
mkdir -p /tmp/qcopy/$DATE
cp --sparse=always /srv/quote/data/$DATE/mdbx.dat /tmp/qcopy/$DATE/mdbx.dat
python3 tools/export_limit_ticks.py \
    --dbdir /tmp/qcopy/$DATE \
    --out /nas/qsg_monitor/csv/live-quote/$DATE/ \
    --prev-date $PREV

# 2. 更新 .env.dev
sed -i "s|QUOTE_REPLAY_CSV=.*|QUOTE_REPLAY_CSV=/nas/qsg_monitor/csv/live-quote/$DATE/limit_tick.csv|" service/.env.dev
sed -i "s|QUOTE_PREV_DATE=.*|QUOTE_PREV_DATE=$PREV|" service/.env.dev
```

---

## 七、验证标准

每次切换模式或更新数据后，运行以下验证：

### 1. 数据完整性

```bash
# 检查 CSV 行数和关键字段
head -1 /nas/qsg_monitor/csv/live-quote/$DATE/limit_tick.csv  # 表头正确
wc -l /nas/qsg_monitor/csv/live-quote/$DATE/limit_tick.csv    # 行数合理（>0）
```

### 2. 分类正确性（CLI 核查）

```bash
cd service
.venv/bin/python ../tools/market_check.py --date $PREV \
    --csv /nas/qsg_monitor/csv/live-quote/$DATE/limit_tick.csv --once
```

核查要点：
- [ ] 涨停标的数量合理（主板正常市况 30–100 只）
- [ ] 连板股的"昨连板"字段与 Tushare `limit_list_d` 一致
- [ ] 一进二、二进三分类与连板分类无矛盾（连板包含一进二）
- [ ] 首板股的"昨连板"为 `-`（表示昨日未涨停）

### 3. SSE 推送验证

```bash
# 登录取 token
TOKEN=$(curl -s -X POST http://localhost:8001/auth/login \
  -H "Content-Type: application/json" \
  -d '{"username":"demo","password":"demo"}' | python3 -c "import sys,json;print(json.load(sys.stdin)['access_token'])")

# 接收 SSE 5 秒，确认有 quote_alert 事件
timeout 5 curl -s -N "http://localhost:8001/sse/stream?token=$TOKEN" | grep quote_alert | head -5
```

---

## 八、已知问题与处理

| 问题 | 原因 | 处理方式 |
|---|---|---|
| `mdbx_env_open: Permission denied` | MDBX 锁文件需要写权限 | `cp --sparse=always` 到本地目录 |
| JSON 流连上但无数据 | MDBX 达 60G 上限，推送停止 | 用 CSV 回放或等次日 |
| `quote_export` 中途中断 | 文件太大 | 改用 `export_limit_ticks.py` 只导涨停标的 |
| `quote_export` CSV 每 5 万行有重复表头 | 工具设计 | `parse_tick_row` 已处理（price=='price' 跳过） |
| `bid_v1` 单位 | 原始单位是**股**（非手）| 直接使用，不要除以 100 |
| 涨停价不能自算 | 分红/进位导致偏差 | 从 tick.upper_limit 读，每日首 tick 缓存 |
| 时段判断 | 系统时钟≠交易所时钟 | 只用 tick.time 字段 |
