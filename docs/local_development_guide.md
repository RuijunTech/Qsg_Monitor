# Qsg_Monitor 本地开发和使用说明

**日期**: 2026-09-13  
**目标**: 本地开发环境配置和数据获取规范

---

## 📋 核心规范

### ⚠️ Tushare 数据获取规范（2026-10-27 更新）

**盘前基准数据由服务自己远程拉取，不再依赖本地 tushare_db API。**

启动时（`app/main.py`）与回放切日时（`app/market/context.py`）直接调 Tushare HTTP
取得：昨日涨跌停 `limit_list_d`、全市场名称 `stock_basic`、异动原因
`limit_list_ths` → `kpl_list`、同花顺板块 `ths_index` / `ths_member`。
结果只放内存（`market_state`）并落 immutablev2，不读也不写本机 8000 端口服务。

- 仍需有效 token：`TUSHARE_TOKEN` 环境变量，或 `~/.tushare_token`（`TOKEN=xxx`）。
- 失败自动重试（`QSG_REMOTE_RETRIES`，默认 2 次）；仍失败则启动检查直接报错，
  不再像以前那样静默变成「昨日涨停 0 只」。
- 统一入口：`service/app/market/tushare_remote.py`。

> 下文第 1.1 / 1.2 节的 tushare_db 启动步骤属于历史方案，已非必需（仅回放缓存
> 生成等边缘场景可选）；保留作为排障参考。

---

## 🚀 本地开发环境配置

### 1. 前置条件

#### 1.1 检查 tushare_db 服务
```bash
# 检查服务状态
curl http://127.0.0.1:8000/healthz

# 期望输出
{"status":"ok"}
```

#### 1.2 如服务未运行，启动 tushare_db
```bash
# 启动服务
cd /srv/tushare_db
nohup python3 -m uvicorn api:app --host 127.0.0.1 --port 8000 > /tmp/tushare_db.log 2>&1 &

# 验证启动
sleep 2
curl http://127.0.0.1:8000/healthz
```

#### 1.3 查看服务日志（如有问题）
```bash
tail -f /tmp/tushare_db.log
```

---

## 📚 tushare_db API 文档

### 文档位置
```bash
# 主要文档
ls /srv/tushare_db/docs/

# 常用文档
/srv/tushare_db/docs/api.md          # API 使用说明
/srv/tushare_db/docs/tables.md       # 数据表列表
/srv/tushare_db/docs/schemas/        # 各表字段定义
```

### 快速查看文档
```bash
# 查看 API 文档
cat /srv/tushare_db/docs/api.md

# 查看表列表
cat /srv/tushare_db/docs/tables.md

# 查看特定表的字段
cat /srv/tushare_db/docs/schemas/limit_list_d.md
cat /srv/tushare_db/docs/schemas/stock_basic.md
```

---

## 🔌 API 使用方法

### 方法 1: 使用封装的客户端（推荐）

**文件**: `service/app/market/tushare_local.py`

```python
from app.market.tushare_local import query_local, is_available

# 检查服务是否可用
if not is_available():
    print("❌ tushare_db 服务不可用")
    exit(1)

# 查询涨停列表
rows = query_local(
    "limit_list_d",
    {"trade_date": "20260910", "limit": "U"}
)

# 查询股票基本信息
rows = query_local(
    "stock_basic",
    {"list_status": "L"}
)

# 返回结果
# rows = [
#     {"ts_code": "000001.SZ", "name": "平安银行", ...},
#     {"ts_code": "000002.SZ", "name": "万科A", ...},
#     ...
# ]
```

### 方法 2: 直接调用 HTTP API

```bash
# 查询涨停列表
curl -X POST http://127.0.0.1:8000/v1/query/limit_list_d \
  -H "Content-Type: application/json" \
  -d '{
    "params": {
      "trade_date": "20260910",
      "limit": "U"
    }
  }' | jq '.'

# 查询股票基本信息
curl -X POST http://127.0.0.1:8000/v1/query/stock_basic \
  -H "Content-Type: application/json" \
  -d '{
    "params": {
      "list_status": "L"
    }
  }' | jq '.data | length'
```

### 响应格式
```json
{
  "api_name": "limit_list_d",
  "params": {
    "trade_date": "20260910",
    "limit": "U"
  },
  "source": "sqlite",  // "sqlite" = 本地缓存, "tushare" = 回源
  "count": 35,         // 结果数量
  "truncated": false,  // 是否截断
  "data": [            // 数据数组
    {
      "ts_code": "000048.SZ",
      "name": "京基智农",
      "close": 23.2,
      "pct_chg": 10.0,
      "limit_times": 1,
      ...
    },
    ...
  ]
}
```

---

## 📖 常用数据表

### 1. limit_list_d - 涨跌停列表
**用途**: 获取每日涨停/跌停股票

**参数**:
- `trade_date`: 交易日期 YYYYMMDD
- `limit`: "U"=涨停, "D"=跌停

**字段**:
- `ts_code`: 股票代码
- `name`: 股票名称
- `close`: 收盘价
- `pct_chg`: 涨跌幅
- `limit_times`: 连板次数
- `first_time`: 首次涨停时间
- `last_time`: 最后涨停时间
- `fc_ratio`: 封成比
- `fd_amount`: 封单金额

**示例**:
```python
rows = query_local("limit_list_d", {
    "trade_date": "20260910",
    "limit": "U"
})
```

### 2. stock_basic - 股票基本信息
**用途**: 获取股票列表和基本属性

**参数**:
- `list_status`: "L"=上市, "D"=退市, "P"=暂停上市

**字段**:
- `ts_code`: 股票代码
- `symbol`: 6位代码
- `name`: 股票名称
- `area`: 地域
- `industry`: 行业
- `list_date`: 上市日期
- `market`: 市场（主板/创业板/科创板）

**示例**:
```python
rows = query_local("stock_basic", {
    "list_status": "L"
})
```

### 3. trade_cal - 交易日历
**用途**: 获取交易日信息

**参数**:
- `exchange`: 交易所（SSE/SZSE）
- `start_date`: 开始日期
- `end_date`: 结束日期

**字段**:
- `cal_date`: 日期
- `is_open`: 是否交易日（1=是, 0=否）

**示例**:
```python
rows = query_local("trade_cal", {
    "exchange": "SSE",
    "start_date": "20260901",
    "end_date": "20260930"
})
```

### 4. daily - 日线行情
**用途**: 获取股票日线数据

**参数**:
- `ts_code`: 股票代码
- `trade_date`: 交易日期
- `start_date`: 开始日期
- `end_date`: 结束日期

**字段**:
- `ts_code`: 股票代码
- `trade_date`: 交易日期
- `open`, `high`, `low`, `close`: OHLC
- `vol`: 成交量（手）
- `amount`: 成交额（千元）

**示例**:
```python
rows = query_local("daily", {
    "ts_code": "000001.SZ",
    "start_date": "20260901",
    "end_date": "20260930"
})
```

### 5. concept - 概念板块
**用途**: 获取概念板块列表

**参数**:
- `src`: 数据源（ts=Tushare, ths=同花顺, em=东方财富）

**字段**:
- `code`: 概念代码
- `name`: 概念名称
- `src`: 来源

### 6. concept_detail - 概念成分股
**用途**: 获取概念包含的股票

**参数**:
- `id`: 概念代码
- `ts_code`: 股票代码

**字段**:
- `id`: 概念代码
- `ts_code`: 股票代码
- `name`: 股票名称

---

## 💡 开发最佳实践

### 1. 查询前检查服务
```python
from app.market.tushare_local import is_available

if not is_available():
    logger.error("tushare_db 服务不可用")
    # 降级处理或报错
```

### 2. 处理缺失数据
```python
rows = query_local("limit_list_d", {"trade_date": "20260910"})

if not rows:
    logger.warning(f"没有找到数据: trade_date=20260910")
    # 返回空或使用默认值
```

### 3. 注意字段可能为空
```python
for row in rows:
    # 使用 .get() 和默认值
    limit_times = int(row.get('limit_times', 1) or 1)
    first_time = str(row.get('first_time', '') or '')
```

### 4. 查看数据来源
```python
# API 响应中的 source 字段
# "sqlite" = 本地缓存（快）
# "tushare" = 回源（慢，但数据最新）

# 如果频繁回源，考虑：
# 1. 检查本地数据是否已更新
# 2. 是否在盘中查询当日数据（需等收盘后更新）
```

---

## 🔧 故障排查

### 问题 1: 服务无法访问
```bash
# 检查服务是否运行
ps aux | grep uvicorn | grep 8000

# 如未运行，启动服务
cd /srv/tushare_db
nohup python3 -m uvicorn api:app --host 127.0.0.1 --port 8000 > /tmp/tushare_db.log 2>&1 &
```

### 问题 2: 查询返回空数据
```bash
# 检查参数是否正确
curl -X POST http://127.0.0.1:8000/v1/query/limit_list_d \
  -H "Content-Type: application/json" \
  -d '{"params": {"trade_date": "20260910"}}'

# 查看服务日志
tail -50 /tmp/tushare_db.log
```

### 问题 3: 422 Unprocessable Entity
```bash
# 原因：参数格式错误
# 正确格式：{"params": {...}}，不要额外的 fields 参数

# ❌ 错误
{"params": {...}, "fields": [...]}

# ✅ 正确
{"params": {...}}
```

### 问题 4: 频繁回源（source: "tushare"）
```bash
# 原因：本地缓存没有数据
# 解决：等待收盘后更新（通常 18:30）

# 检查数据库
sqlite3 /srv/tushare_db/data/tushare.db "SELECT COUNT(*) FROM limit_list_d WHERE trade_date='2026-09-10'"
```

---

## 📦 数据更新机制

### 本地缓存更新时间
- **日线数据**: 每日 18:30 后更新
- **分钟数据**: 盘中实时
- **概念板块**: 不定期更新

### 盘中查询策略
```python
# 盘中查询当日数据会自动回源 Tushare
# 如果不需要最新数据，使用前一交易日

from datetime import datetime

if datetime.now().hour < 18:
    # 盘中，使用昨日数据
    query_date = get_prev_trading_date(today)
else:
    # 收盘后，可查询当日
    query_date = today
```

---

## 🛠️ 开发工具

### 1. 交互式查询工具
```bash
# Python REPL
cd /home/huajun/ai_projects/Qsg_Monitor/service
.venv/bin/python

>>> from app.market.tushare_local import query_local
>>> rows = query_local("limit_list_d", {"trade_date": "20260910", "limit": "U"})
>>> len(rows)
35
>>> rows[0]
{'ts_code': '000048.SZ', 'name': '京基智农', ...}
```

### 2. 快速测试脚本
```bash
# 创建测试脚本
cat > /tmp/test_query.py << 'EOF'
import sys
sys.path.insert(0, '/home/huajun/ai_projects/Qsg_Monitor/service')

from app.market.tushare_local import query_local

rows = query_local("limit_list_d", {
    "trade_date": "20260910",
    "limit": "U"
})

print(f"找到 {len(rows)} 条记录")
for row in rows[:3]:
    print(f"{row['ts_code']} {row['name']} {row['limit_times']}板")
EOF

# 运行测试
python3 /tmp/test_query.py
```

### 3. 数据探索脚本
```python
#!/usr/bin/env python3
"""数据探索工具"""

import sys
sys.path.insert(0, '/home/huajun/ai_projects/Qsg_Monitor/service')

from app.market.tushare_local import query_local
import json

def explore_table(table_name: str, params: dict):
    """探索数据表"""
    rows = query_local(table_name, params)
    
    print(f"\n表名: {table_name}")
    print(f"记录数: {len(rows)}")
    
    if rows:
        print(f"\n字段列表:")
        for key in rows[0].keys():
            print(f"  - {key}")
        
        print(f"\n示例记录:")
        print(json.dumps(rows[0], ensure_ascii=False, indent=2))

if __name__ == '__main__':
    # 探索涨停列表
    explore_table("limit_list_d", {
        "trade_date": "20260910",
        "limit": "U"
    })
    
    # 探索股票基本信息
    explore_table("stock_basic", {
        "list_status": "L"
    })
```

---

## 📝 代码示例

### 示例 1: 获取昨日涨停股票
```python
from app.market.tushare_local import query_local

def get_prev_limit_stocks(trade_date: str) -> list[dict]:
    """获取指定日期的涨停股票"""
    rows = query_local("limit_list_d", {
        "trade_date": trade_date,
        "limit": "U"
    })
    
    result = []
    for row in rows:
        result.append({
            'ts_code': row['ts_code'],
            'name': row['name'],
            'limit_times': int(row.get('limit_times', 1) or 1),
            'first_time': row.get('first_time', ''),
        })
    
    return result

# 使用
stocks = get_prev_limit_stocks("20260910")
print(f"找到 {len(stocks)} 只涨停股票")
```

### 示例 2: 获取股票基本信息
```python
from app.market.tushare_local import query_local

def get_stock_info(ts_code: str) -> dict | None:
    """获取股票基本信息"""
    rows = query_local("stock_basic", {
        "ts_code": ts_code,
        "list_status": "L"
    })
    
    return rows[0] if rows else None

# 使用
info = get_stock_info("000001.SZ")
if info:
    print(f"{info['name']} ({info['industry']})")
```

### 示例 3: 获取交易日列表
```python
from app.market.tushare_local import query_local

def get_trading_dates(start: str, end: str) -> list[str]:
    """获取指定范围的交易日"""
    rows = query_local("trade_cal", {
        "exchange": "SSE",
        "start_date": start,
        "end_date": end
    })
    
    return [
        row['cal_date'].replace('-', '')
        for row in rows
        if row['is_open'] == 1
    ]

# 使用
dates = get_trading_dates("20260901", "20260930")
print(f"9月共 {len(dates)} 个交易日")
```

---

## ✅ 检查清单

### 开发前
- [ ] tushare_db 服务已启动
- [ ] 能访问 http://127.0.0.1:8000/healthz
- [ ] 已查阅 `/srv/tushare_db/docs/` 文档
- [ ] 了解目标数据表和字段

### 开发中
- [ ] 使用 `query_local()` 而非直接调用 Tushare API
- [ ] 处理空结果和空字段
- [ ] 记录日志（查询参数、结果数量、来源）

### 开发后
- [ ] 测试查询成功
- [ ] 验证数据正确性
- [ ] 检查是否频繁回源（应大部分从 sqlite）

---

## 🔗 相关文档

### tushare_db 文档
- `/srv/tushare_db/docs/api.md` - API 使用说明
- `/srv/tushare_db/docs/tables.md` - 数据表列表
- `/srv/tushare_db/docs/schemas/` - 字段定义

### 项目文档
- `service/app/market/tushare_local.py` - 客户端封装
- `service/scripts/load_prev_limit_data.py` - 使用示例
- `docs/final_implementation_report.md` - 功能实现报告

---

**记住：所有 Tushare 数据必须通过 /srv/tushare_db/ 本地 API 获取！**
