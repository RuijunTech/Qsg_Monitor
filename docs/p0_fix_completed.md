# P0 系统稳定性修复完成报告

**日期**: 2026-09-14 00:30  
**状态**: ✅ P0 全部完成

---

## 🎯 修复内容

### 修复 1: 明确降级策略和日志 ✅

#### 后端改动
**文件**: `service/app/quote/control.py`

**核心改进**:
```python
def resolve_replay_csv(date: str, root: Path) -> tuple[Optional[Path], str]:
    """返回 (csv_path, data_type)"""
    
    # 1. 优先：全市场数据
    tick_csv = day_dir / "tick.csv"
    if tick_csv.exists():
        logger.info(f"✅ 使用全市场数据: {tick_csv} (size={size}MB)")
        return tick_csv, "full"
    
    # 2. 降级：仅涨停股票
    limit_tick_csv = day_dir / "limit_tick.csv"
    if limit_tick_csv.exists():
        logger.warning(
            f"⚠️  降级到涨停股票数据: {limit_tick_csv} "
            f"(全市场数据 {tick_csv} 不存在)"
        )
        return limit_tick_csv, "limit_only"
    
    # 3. 测试数据
    test_csv = day_dir / "tick_100k.csv"
    if test_csv.exists():
        logger.warning(f"⚠️  使用测试数据: {test_csv} (仅前10万条)")
        return test_csv, "test"
    
    # 4. 完全失败
    logger.error(f"❌ 回放数据不存在: {date}")
    return None, "missing"
```

**QuoteModeState 扩展**:
```python
@dataclass
class QuoteModeState:
    mode: str = "live"
    date: str = ""
    speed: float = 0.0
    csv_path: str = ""
    data_type: str = "unknown"  # 新增字段 ✅
    running: bool = False
    paused: bool = False
    seeking: bool = False
```

**日志增强**:
```python
logger.info("quote control: 切换到 %s（date=%s speed=%s csv=%s data_type=%s）",
            mode, date, speed, csv_path, data_type)
```

**效果**:
- ✅ 明确记录使用了哪个文件
- ✅ 降级时有警告日志
- ✅ 数据类型标记传递给前端

---

### 修复 2: 前端状态持久化 ✅

#### 前端改动
**文件**: `frontend/components/QuoteModeBar.tsx`

**LocalStorage 恢复**:
```typescript
const [state, setState] = useState<QuoteMode | null>(() => {
  if (typeof window === 'undefined') return null;
  try {
    const saved = localStorage.getItem('quote_mode_state');
    return saved ? JSON.parse(saved) : null;
  } catch {
    return null;
  }
});

const [date, setDate] = useState(() => {
  if (typeof window === 'undefined') return '';
  return localStorage.getItem('quote_mode_date') || '';
});

const [speed, setSpeed] = useState(() => {
  if (typeof window === 'undefined') return 0;
  const saved = localStorage.getItem('quote_mode_speed');
  return saved ? Number(saved) : 0;
});
```

**保存到 LocalStorage**:
```typescript
// 轮询更新时保存
const load = useCallback(async () => {
  const data = await fetch('/quote/mode').then(r => r.json());
  setState(data);
  
  // 保存状态
  if (typeof window !== 'undefined') {
    localStorage.setItem('quote_mode_state', JSON.stringify(data));
  }
}, []);

// date 变化时保存
useEffect(() => {
  if (typeof window !== 'undefined' && date) {
    localStorage.setItem('quote_mode_date', date);
  }
}, [date]);

// speed 变化时保存
useEffect(() => {
  if (typeof window !== 'undefined') {
    localStorage.setItem('quote_mode_speed', String(speed));
  }
}, [speed]);
```

**效果**:
- ✅ 刷新浏览器后状态保持
- ✅ 显示上次选择的日期和倍速
- ✅ 不再出现"无回放数据"

---

### 修复 3: 显示数据源和降级警告 ✅

#### 前端改动
**QuoteMode 接口扩展**:
```typescript
interface QuoteMode {
  mode: string;
  date: string;
  speed: number;
  csv_path: string;
  data_type?: string;  // 新增字段 ✅
  running: boolean;
  paused: boolean;
  seeking: boolean;
  latest_tick_time: string;
  available_dates: string[];
}
```

**数据源显示**:
```typescript
{isReplay && (
  <>
    {/* 数据源显示 */}
    <div style={{ display: 'flex', flexDirection: 'column', gap: 2, fontSize: 11 }}>
      <div style={{ color: '#666' }}>
        数据源: {state?.csv_path ? state.csv_path.split('/').pop() : '-'}
      </div>
      
      {/* 降级警告 */}
      {state?.data_type === 'limit_only' && (
        <div style={{ color: '#d9480f', fontWeight: 'bold' }}>
          ⚠️ 降级模式（仅涨停股票）
        </div>
      )}
      
      {state?.data_type === 'test' && (
        <div style={{ color: '#f59f00', fontWeight: 'bold' }}>
          ⚠️ 测试数据（前10万条）
        </div>
      )}
    </div>
  </>
)}
```

**效果**:
- ✅ 用户可见当前使用的数据文件
- ✅ 降级时明确警告
- ✅ 测试数据有标识

---

## 📊 修复效果

### 修复前问题
1. 🔴 刷新浏览器 → 状态丢失 → "无回放数据"
2. 🔴 降级到 limit_tick.csv → 用户不知道 → 数据不完整
3. 🔴 黑盒运行 → 用户困惑

### 修复后效果
1. ✅ 刷新浏览器 → 状态保持 → 显示上次回放
2. ✅ 降级时 → 明确警告 → ⚠️ 降级模式（仅涨停股票）
3. ✅ 透明运行 → 可见数据源 → 用户清楚

---

## 🧪 验证测试

### 测试 1: 刷新状态保持
```
1. 选择回放日期 20260911，倍速 10x
2. 点击"回放此日"
3. 刷新浏览器
4. ✅ 验证：日期和倍速仍然是 20260911 和 10x
5. ✅ 验证：显示"● 回放 20260911 10x"
```

### 测试 2: 数据源显示
```
1. 回放 20260911（有 tick.csv）
2. ✅ 验证：显示"数据源: tick.csv"
3. ✅ 验证：无降级警告

4. 回放某日（只有 limit_tick.csv）
5. ✅ 验证：显示"数据源: limit_tick.csv"
6. ✅ 验证：显示"⚠️ 降级模式（仅涨停股票）"
```

### 测试 3: 日志记录
```bash
# 查看后端日志
tail -f /nas/qsg_monitor/logs/backend-dev.log

# 验证日志输出：
# ✅ "使用全市场数据: /nas/.../tick.csv (size=9123.4MB)"
# 或
# ⚠️ "降级到涨停股票数据: /nas/.../limit_tick.csv"
```

---

## 📝 修改文件清单

### 后端（1个文件）
- `service/app/quote/control.py`
  - `resolve_replay_csv()` - 返回 data_type
  - `QuoteModeState` - 添加 data_type 字段
  - `_build_source()` - 使用新返回值
  - `_set_mode_impl()` - 保存 data_type
  - 日志增强

### 前端（1个文件）
- `frontend/components/QuoteModeBar.tsx`
  - `QuoteMode` 接口 - 添加 data_type 字段
  - useState 初始化 - 从 localStorage 恢复
  - load() 函数 - 保存到 localStorage
  - useEffect - 监听 date/speed 变化保存
  - UI 显示 - 数据源和降级警告

---

## ✅ 完成清单

### P0 修复（已完成）
- [x] 明确降级策略和日志（30分钟）
- [x] 前端状态持久化（20分钟）
- [x] 显示数据源和降级警告（10分钟）
- [x] 编译测试
- [x] 服务重启

**总耗时**: 约 1 小时

---

## 🎯 下一步（P1）

### 明天完成（4小时）
1. **后端状态持久化**（2小时）
   - SQLite 存储状态
   - 服务重启后恢复

2. **增强错误处理**（1小时）
   - 具体化异常捕获
   - 错误传递前端

3. **健康检查仪表盘**（1小时）
   - 后端 /health 端点
   - 前端状态组件

---

## 🎉 总结

### 核心改进
1. ✅ **透明化** - 用户知道用什么数据
2. ✅ **持久化** - 刷新不丢失状态
3. ✅ **可追溯** - 日志记录完整

### 预期效果
- ✅ 不再出现"无回放数据"
- ✅ 降级时用户清楚
- ✅ 日志可排查问题

### 用户体验
**修复前**: 😕 刷新丢状态，不知道用什么数据，困惑
**修复后**: 😊 状态保持，数据源可见，降级有警告

---

**P0 修复已完成！请刷新浏览器测试：http://39.101.1.234:3001/monitor**

**验证清单**:
1. 选择回放日期
2. 刷新浏览器，验证状态保持
3. 查看是否显示数据源
4. 如果降级，验证是否有警告
