# Qsg_Monitor 系统稳定性深度诊断报告

**日期**: 2026-09-14 00:00  
**问题**: 前端频繁出现"无回放数据"、状态丢失、降级到 limit_up.csv

---

## 🔴 问题现象

### 1. 刷新页面后状态丢失
**表现**: 
- 刷新浏览器后显示"无回放数据"
- 回放状态清空
- 需要重新选择日期

### 2. 降级到错误数据源
**表现**:
- 有时使用 limit_tick.csv（123MB，只有涨停股票）
- 应该使用 tick.csv（9GB，全市场）

### 3. 已工作 3 小时仍不稳定
**问题严重性**: 这表明不是简单的代码 bug，而是系统性问题

---

## 🔍 根因分析

### 问题 1: 前端状态管理缺陷

#### 当前实现
```typescript
// QuoteModeBar.tsx
const [state, setState] = useState<QuoteMode | null>(null);

useEffect(() => {
  poll();
  const timer = setInterval(poll, 1000);
  return () => clearInterval(timer);
}, []);
```

**问题**:
1. ❌ 状态仅存在内存，刷新即丢失
2. ❌ 依赖轮询，网络波动导致状态不一致
3. ❌ 无持久化，无法恢复上次状态

#### 根因
**前端状态 ≠ 后端状态**
```
前端状态（内存）   后端状态（运行中）
     ↓ 刷新            ↓ 回放继续
   状态丢失          状态保持
     ↓                 ↓
  "无回放数据"      实际在运行
```

---

### 问题 2: 后端状态不可靠

#### CSV 文件选择逻辑
```python
# quote/control.py
REPLAY_FILE_CANDIDATES = (
    "tick.csv",         # 优先
    "limit_tick.csv",   # 降级
    "tick_100k.csv"     # 测试
)

def _find_replay_csv(date: str, root: str):
    for name in REPLAY_FILE_CANDIDATES:
        path = Path(root) / date / name
        if path.exists():
            return str(path)  # 找到第一个就返回
    return None
```

**问题**:
1. ❌ 没有日志记录选择了哪个文件
2. ❌ 文件缺失时静默降级
3. ❌ 用户无感知使用了错误数据

#### 根因
**降级策略过于激进**
```
期望: tick.csv (9GB 全市场)
实际: limit_tick.csv (123MB 涨停股票)
用户: 不知道数据不完整
```

---

### 问题 3: 服务重启导致状态丢失

#### 当前架构
```
后端 (FastAPI)
  ├─ QuoteControl (内存状态)
  │   ├─ _state: QuoteModeState
  │   ├─ _task: asyncio.Task
  │   └─ _replay_ctl: ReplayControl
  │
  └─ 重启 → 所有状态丢失
```

**问题**:
1. ❌ 状态只在内存，重启即丢
2. ❌ 无状态持久化
3. ❌ 无法恢复上次回放位置

#### 根因
**无状态存储**
```
服务启动 → 加载配置 → 运行
服务重启 → 状态丢失 → 从头开始
```

---

### 问题 4: 错误处理掩盖问题

#### 过度宽泛的异常捕获
```python
# main.py
except Exception:  # noqa: BLE001
    pass  # 静默忽略
```

**问题**:
1. ❌ 所有错误都被吞掉
2. ❌ 日志没有记录
3. ❌ 用户不知道出错了

#### 根因
**错误静默化**
```
错误发生 → 捕获 → pass → 继续运行
          ↓
      用户不知道
      系统降级运行
```

---

### 问题 5: 缺少可观测性

#### 当前状态
```
✅ 后端日志: 基本日志
❌ 前端可见性: 无
❌ 数据源显示: 无
❌ 运行状态: 需要查日志
❌ 错误提示: 无
```

**问题**:
1. ❌ 用户不知道系统在做什么
2. ❌ 不知道使用了哪个数据文件
3. ❌ 不知道为什么降级
4. ❌ 不知道是否出错

#### 根因
**黑盒运行**
```
用户 ─ 看不到内部状态 ─→ 系统
     ← 只看到结果 ←─
```

---

## 🏗️ 架构问题

### 问题 1: 前后端状态不同步

#### 当前架构
```
前端 (Next.js)          后端 (FastAPI)
   ↓                       ↓
 内存状态               内存状态
   ↓                       ↓
 轮询获取   →   HTTP  →   返回快照
   ↓                       ↓
 刷新丢失               持续运行
```

**问题**: 两套状态，不一致

---

### 问题 2: 状态无持久化

#### 当前架构
```
所有状态在内存:
  - 前端: React State
  - 后端: QuoteControl._state
  
重启/刷新 → 状态丢失
```

**问题**: 无法恢复

---

### 问题 3: 无健康检查机制

#### 当前架构
```
服务启动 → 运行
           ↓
         异常 → pass → 降级运行
           ↓
       用户不知道
```

**问题**: 故障静默

---

## 💡 解决方案

### 方案 1: 前端状态持久化（立即，30分钟）

#### 使用 LocalStorage
```typescript
// QuoteModeBar.tsx
const [state, setState] = useState<QuoteMode | null>(() => {
  // 启动时从 localStorage 恢复
  const saved = localStorage.getItem('quote_mode_state');
  return saved ? JSON.parse(saved) : null;
});

useEffect(() => {
  // 状态变化时保存
  if (state) {
    localStorage.setItem('quote_mode_state', JSON.stringify(state));
  }
}, [state]);
```

**优点**:
- ✅ 刷新不丢失状态
- ✅ 显示上次回放位置
- ✅ 立即见效

---

### 方案 2: 显示数据源和状态（立即，30分钟）

#### 前端显示增强
```typescript
// 显示当前使用的数据文件
<div className="text-xs text-gray-600">
  数据源: {state.csv_path}
  {state.csv_path.includes('limit_tick') && (
    <span className="text-orange-600 ml-2">
      ⚠️ 降级模式（仅涨停股票）
    </span>
  )}
</div>

// 显示运行状态
<div className="text-xs">
  状态: {state.running ? '运行中' : '已停止'}
  {state.paused && ' (已暂停)'}
  当前时间: {state.latest_tick_time}
</div>
```

**优点**:
- ✅ 用户可见数据源
- ✅ 知道是否降级
- ✅ 实时状态可见

---

### 方案 3: 后端状态持久化（短期，2小时）

#### 使用 SQLite 存储状态
```python
# app/state_store.py
import sqlite3
from pathlib import Path

class StateStore:
    def __init__(self, db_path="/nas/qsg_monitor/state.db"):
        self.conn = sqlite3.connect(db_path)
        self._init_tables()
    
    def _init_tables(self):
        self.conn.execute('''
            CREATE TABLE IF NOT EXISTS quote_state (
                id INTEGER PRIMARY KEY,
                mode TEXT,
                date TEXT,
                speed REAL,
                csv_path TEXT,
                current_time TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
    
    def save_state(self, state: QuoteModeState):
        self.conn.execute('''
            INSERT OR REPLACE INTO quote_state (id, mode, date, speed, csv_path, current_time)
            VALUES (1, ?, ?, ?, ?, ?)
        ''', (state.mode, state.date, state.speed, state.csv_path, state.latest_tick_time))
        self.conn.commit()
    
    def load_state(self) -> dict | None:
        row = self.conn.execute('SELECT * FROM quote_state WHERE id = 1').fetchone()
        if row:
            return {
                'mode': row[1],
                'date': row[2],
                'speed': row[3],
                'csv_path': row[4],
                'current_time': row[5]
            }
        return None
```

**优点**:
- ✅ 重启后恢复状态
- ✅ 可以resume回放
- ✅ 持久化历史状态

---

### 方案 4: 明确的降级策略（立即，1小时）

#### 严格的文件检查
```python
def _find_replay_csv(date: str, root: str):
    """查找回放文件，明确降级策略"""
    
    # 1. 优先全市场数据
    tick_path = Path(root) / date / "tick.csv"
    if tick_path.exists():
        logger.info(f"使用全市场数据: {tick_path}")
        return str(tick_path), "full"
    
    # 2. 明确警告降级
    limit_tick_path = Path(root) / date / "limit_tick.csv"
    if limit_tick_path.exists():
        logger.warning(
            f"⚠️ 降级到涨停数据: {limit_tick_path} "
            f"(全市场数据 {tick_path} 不存在)"
        )
        return str(limit_tick_path), "limit_only"
    
    # 3. 测试数据最后
    test_path = Path(root) / date / "tick_100k.csv"
    if test_path.exists():
        logger.warning(f"⚠️ 使用测试数据: {test_path}")
        return str(test_path), "test"
    
    # 4. 完全失败
    logger.error(f"❌ 回放数据不存在: {date}")
    return None, None
```

**返回数据类型标记**:
```python
class QuoteModeState:
    mode: str
    date: str
    speed: float
    csv_path: str
    data_type: str  # 新增: "full" | "limit_only" | "test"
```

**前端显示**:
```typescript
{state.data_type === 'limit_only' && (
  <div className="bg-orange-50 border border-orange-200 p-2 rounded">
    ⚠️ 当前使用涨停股票数据（非全市场）
  </div>
)}
```

**优点**:
- ✅ 明确降级原因
- ✅ 用户可见警告
- ✅ 日志清晰

---

### 方案 5: 增强错误处理（立即，1小时）

#### 具体化异常捕获
```python
# ❌ 过于宽泛
except Exception:
    pass

# ✅ 明确捕获
except FileNotFoundError as e:
    logger.error(f"文件不存在: {e}")
except ValueError as e:
    logger.error(f"参数错误: {e}")
except Exception as e:
    logger.exception(f"未预期错误: {e}")
    # 抛出或返回错误信息
```

#### 错误传递给前端
```python
@router.post("/mode")
async def switch_mode(req: ModeSwitchRequest):
    try:
        await ctrl.switch(req.mode, date=req.date, speed=req.speed)
        return {
            **_state_dict(),
            "success": True,
            "warnings": []  # 降级警告
        }
    except FileNotFoundError as e:
        return {
            "success": False,
            "error": f"回放数据不存在: {req.date}",
            "detail": str(e)
        }
    except Exception as e:
        logger.exception("模式切换失败")
        return {
            "success": False,
            "error": "系统错误",
            "detail": str(e)
        }
```

**优点**:
- ✅ 错误清晰
- ✅ 前端可显示
- ✅ 可排查

---

### 方案 6: 健康检查仪表盘（短期，2小时）

#### 后端健康检查增强
```python
@router.get("/health")
def get_health():
    """系统健康检查"""
    checks = []
    
    # 1. 回放状态
    if quote_control:
        state = quote_control.get_mode_info()
        checks.append({
            "component": "quote_control",
            "status": "healthy" if state['running'] else "stopped",
            "details": state
        })
    
    # 2. 数据文件
    if state.get('csv_path'):
        file_exists = Path(state['csv_path']).exists()
        checks.append({
            "component": "data_file",
            "status": "healthy" if file_exists else "error",
            "path": state['csv_path'],
            "type": state.get('data_type', 'unknown')
        })
    
    # 3. Bar 聚合器
    bar_health = async_bar_aggregator.get_health()
    checks.append({
        "component": "bar_aggregator",
        "status": "healthy" if bar_health['healthy'] else "degraded",
        "stats": bar_health['stats']
    })
    
    # 4. 内存使用
    import psutil
    process = psutil.Process()
    checks.append({
        "component": "memory",
        "status": "healthy",
        "rss_mb": process.memory_info().rss / 1024 / 1024
    })
    
    all_healthy = all(c['status'] in ['healthy', 'stopped'] for c in checks)
    
    return {
        "overall": "healthy" if all_healthy else "degraded",
        "checks": checks
    }
```

#### 前端健康仪表盘
```typescript
// components/HealthDashboard.tsx
export function HealthDashboard() {
  const [health, setHealth] = useState(null);
  
  useEffect(() => {
    const poll = async () => {
      const res = await fetch('/api/market/health');
      setHealth(await res.json());
    };
    
    poll();
    const timer = setInterval(poll, 5000);
    return () => clearInterval(timer);
  }, []);
  
  return (
    <div className="health-dashboard">
      {health?.checks.map(check => (
        <div key={check.component} className={`status-${check.status}`}>
          {check.component}: {check.status}
        </div>
      ))}
    </div>
  );
}
```

---

## 🎯 实施优先级

### P0 - 立即修复（今晚，2小时）
1. **前端状态持久化** (30分钟)
   - LocalStorage 保存状态
   - 刷新不丢失

2. **显示数据源和状态** (30分钟)
   - 显示 csv_path
   - 显示降级警告
   - 显示运行状态

3. **明确降级策略** (1小时)
   - 记录文件选择日志
   - 返回数据类型
   - 前端显示警告

### P1 - 短期修复（明天，4小时）
4. **后端状态持久化** (2小时)
   - SQLite 存储状态
   - 重启后恢复

5. **增强错误处理** (1小时)
   - 具体化异常
   - 错误传递前端

6. **健康检查仪表盘** (2小时)
   - 后端 /health 端点
   - 前端仪表盘组件

### P2 - 长期优化（本周，1天）
7. **监控告警**
   - Prometheus 指标
   - Grafana 仪表盘
   - 告警规则

8. **日志中心化**
   - 结构化日志
   - 日志聚合
   - 可检索

---

## 📊 鲁棒性增强检查清单

### 状态管理
- [ ] 前端状态持久化（LocalStorage）
- [ ] 后端状态持久化（SQLite）
- [ ] 状态恢复机制
- [ ] 状态同步机制

### 可观测性
- [ ] 数据源显示（前端）
- [ ] 降级警告显示
- [ ] 运行状态显示
- [ ] 健康检查仪表盘

### 错误处理
- [ ] 具体化异常捕获
- [ ] 错误传递前端
- [ ] 降级策略明确
- [ ] 日志完整记录

### 数据管理
- [ ] 文件存在性检查
- [ ] 数据完整性校验
- [ ] 降级路径明确
- [ ] 数据类型标记

### 监控告警
- [ ] 健康检查端点
- [ ] 性能指标导出
- [ ] 异常告警
- [ ] 日志监控

---

## ✅ 结论

### 根本问题
1. 🔴 **前端状态只在内存** → 刷新丢失
2. 🔴 **降级策略不透明** → 用户不知道用错数据
3. 🔴 **错误处理过于宽泛** → 问题被掩盖
4. 🔴 **缺少可观测性** → 黑盒运行

### 核心改进
1. ✅ **状态持久化**（前端 + 后端）
2. ✅ **透明化**（显示数据源、状态、降级）
3. ✅ **错误可见**（具体化、传递、显示）
4. ✅ **健康检查**（实时监控、告警）

### 预期效果
- ✅ 刷新不丢状态
- ✅ 用户知道用什么数据
- ✅ 错误清晰可见
- ✅ 系统稳定可靠

---

**这不是 3 小时能完全解决的架构问题，需要系统性改进。建议立即实施 P0 修复，明天完成 P1，本周完成 P2。**
