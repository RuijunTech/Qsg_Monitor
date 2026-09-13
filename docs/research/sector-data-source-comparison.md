# 题材板块精简数据源调研报告

**调研目标**: 为 [#46 题材板块精简](https://github.com/user/repo/issues/46) 寻找更精准的板块数据源，以替换或补充当前使用的 `kpl_concept_cons`。

**调研日期**: 2026-09-12

**数据库位置**: `/nas/tushare_db/tushare.db` (1.5GB)

---

## 1. 执行摘要

### 核心发现

1. **tdx_member 表存在** ✅，但数据量极少（19个板块，主要是地区板块）
2. **ths_member 表数据最丰富** ✅（2508个板块，覆盖14529只股票）
3. **当前使用的 kpl_concept_cons** 概念数最少（46个概念），但聚焦热点题材

### 推荐方案

**不建议使用 tdx_member**，原因：
- 板块数量太少（仅19个）
- 主要是地区板块（黑龙江、新疆、吉林等），缺乏题材概念
- 不适合日内题材监控场景

**推荐使用 ths_member (同花顺板块)** 作为补充数据源：
- 板块数量丰富（2508个）
- 覆盖更全面（行业板块、概念板块、指数板块等）
- 板块名称精准且标准化
- 可与当前 kpl_concept_cons 配合使用

---

## 2. 数据源对比详情

### 2.1 tdx_member (通达信板块成分)

**表结构**:
```
id                   INTEGER              不可为空
ts_code              VARCHAR              不可为空  (板块代码, 如 880201.TDX)
con_code             VARCHAR              不可为空  (股票代码, 如 600519.SH)
con_name             VARCHAR              可为空    (股票名称, 如 贵州茅台)
start_date           VARCHAR              不可为空  (成分开始日期)
end_date             VARCHAR              可为空    (成分结束日期, NULL=活跃)
last_seen_date       VARCHAR              可为空    (最后观察日期)
source_api           VARCHAR(64)          不可为空
ingest_time          DATETIME             不可为空
schema_version       VARCHAR(64)          不可为空
```

**索引**:
- `ix_tdx_member_ts_code`: (ts_code)
- `ix_tdx_member_start_date`: (start_date)
- `ix_tdx_member_end_date`: (end_date)
- `ix_tdx_member_validity`: (ts_code, start_date, end_date) — 区间查询优化

**唯一约束**:
- `uq_tdx_member_ts_code_con_code_start_date`: (ts_code, con_code, start_date)

**数据统计**:
- 总行数: 33,222
- 活跃板块数: 19
- 活跃股票数: 3,012
- 活跃关系数: 3,012
- 日期范围: 2025-03-28 ~ 2026-09-10

**活跃板块示例** (仅地区板块):
```
880201.TDX      黑龙江       地区板块
880202.TDX      新疆板块     地区板块
880203.TDX      吉林板块     地区板块
880207.TDX      北京板块     地区板块
880212.TDX      广东板块     地区板块
880216.TDX      上海板块     地区板块
880218.TDX      深圳板块     地区板块
```

**样本数据**:
```sql
-- 股票 000001.SZ (平安银行) 的板块归属
板块代码: 880216.TDX (上海板块)
股票: 000001.SZ 平安银行
有效期: 2025-10-09 ~ 至今
```

**评估结论**: ❌ **不适合**
- 板块数太少（仅19个）
- 缺乏题材概念板块
- 主要是地区分类，对日内题材监控价值有限

---

### 2.2 ths_member (同花顺板块成分)

**表结构**: (与 tdx_member 类似的区间历史模型)

**数据统计**:
- 总行数: 416,502
- 活跃板块数: 2,508
- 活跃股票数: 14,529
- 活跃关系数: 416,502

**板块类型** (type 字段):
- `I`: 行业板块 (Industry)
- `N`: 概念板块 (coNcept)
- `R`: 地区板块 (Region)
- `S`: 特殊板块 (Special, 如"昨日成交前十")
- `ST`: 指数板块
- `TH`: 同花顺自定义指数

**活跃板块示例**:
```
861070.TI       能源Ⅰ                    I (行业)
886035.TI       毫米波雷达                N (概念)
865087.TI       新能源                    N (概念)
864017.TI       太空旅行                  N (概念)
882031.TI       新疆                      R (地区)
883902.TI       昨日成交前十              S (特殊)
700092.TI       央企大盘股指数            ST (指数)
```

**样本数据**:
```sql
-- 股票 600519.SH (贵州茅台) 的板块归属 (前5个)
板块: 700004.TI    同花顺全A(加权)
板块: 883421.TI    白酒概念
板块: 884289.TI    食品饮料
板块: 884116.TI    消费蓝筹
板块: 883900.TI    贵州板块
```

**评估结论**: ✅ **强烈推荐**
- 板块数量丰富（2508个）
- 覆盖行业、概念、地区、指数等多维度
- 板块名称精准且标准化
- 数据更新及时（区间历史模型，自动跟踪成分变化）

---

### 2.3 kpl_concept_cons (开盘啦题材成分 - 当前使用)

**表结构**:
```sql
ts_code     VARCHAR    (概念代码, 如 000025.KP)
name        VARCHAR    (概念名称, 如 "AI硬件")
con_code    VARCHAR    (股票代码)
hot_num     INTEGER    (热度值)
desc        VARCHAR    (概念描述)
trade_date  VARCHAR    (交易日期, 每日快照)
```

**数据统计**:
- 最新日期: 2026-09-10
- 活跃概念数: 46
- 活跃股票数: 2,135
- 活跃关系数: 3,012

**概念示例**:
```
000013.KP    券商重组预期
000025.KP    AI硬件
000052.KP    车路云一体化
000091.KP    脑机接口
000147.KP    华为问界
000164.KP    核电
000185.KP    地产链
000193.KP    硅光技术概念
000208.KP    华为手机产业链
```

**评估结论**: ✅ **继续使用**
- 聚焦热点题材，适合日内监控
- 概念名称贴近市场热点
- 更新及时（每日快照）
- 缺点：覆盖面较窄（仅46个概念）

---

## 3. 数据源整合建议

### 3.1 推荐方案：KPL + THS 双轨并行

**主线 (KPL - 热点题材)**:
- 用途：日内题材监控、龙头捕捉
- 数据源：`kpl_concept_cons`
- 特点：聚焦热点，概念数少但精准

**辅线 (THS - 全局板块)**:
- 用途：行业轮动分析、板块全景
- 数据源：`ths_member` + `ths_index`
- 特点：覆盖全面，板块分类标准化

### 3.2 实施步骤

**Phase 1: 评估 THS 数据质量**
1. 在测试环境中加载 `ths_member` 数据
2. 对比 THS 与 KPL 在同一股票上的板块归属差异
3. 评估 THS 板块的日内活跃度和收益表现

**Phase 2: 设计双轨架构**
1. 扩展 `TopicWindow` 支持多数据源
2. 设计板块优先级规则（热点题材 > 行业板块 > 地区板块）
3. 实现板块去重和合并逻辑

**Phase 3: 渐进式上线**
1. 先在 `/sector/ths` 路由下暴露 THS 板块数据（只读）
2. 前端 UI 增加数据源切换开关
3. 收集用户反馈，调整板块筛选策略
4. 最终在主流程中集成双轨数据

### 3.3 板块精简策略

**优先级排序**:
1. **热点题材** (KPL): 权重 1.0
2. **概念板块** (THS type=N): 权重 0.8
3. **行业板块** (THS type=I): 权重 0.6
4. **地区板块** (THS type=R): 权重 0.3

**过滤规则**:
- 排除指数板块（THS type=ST）
- 排除特殊板块（THS type=S，如"昨日成交前十"）
- 合并重复概念（如 KPL "AI硬件" vs THS "人工智能"）

**UI 展示建议**:
- 默认显示 KPL 热点题材 + THS 前20强概念板块
- 提供"全部板块"入口，展示完整 THS 板块列表
- 板块卡片标注数据源（🔥热点题材 vs 📊行业板块）

---

## 4. 技术实现参考

### 4.1 扩展 TopicWindow 支持 THS

```python
@dataclass
class TopicWindow:
    """题材窗口快照（支持多数据源）。"""
    
    topics: dict[str, dict] = field(default_factory=dict)
    stock_topics: dict[str, list[str]] = field(default_factory=dict)
    
    # 新增：数据源标识
    source_map: dict[str, str] = field(default_factory=dict)  # {ts_code: "KPL" | "THS"}
    
    @classmethod
    def build_multi_source(
        cls,
        client: "TushareClient",
        today: str,
        window_days: int = 10,
        enable_ths: bool = False,
    ) -> "TopicWindow":
        """构建多数据源题材窗口。
        
        Args:
            enable_ths: 是否启用同花顺板块数据
        """
        tw = cls()
        
        # 1. 加载 KPL 热点题材（当前逻辑）
        tw._load_kpl_concepts(client, today, window_days)
        
        # 2. 可选加载 THS 板块
        if enable_ths:
            tw._load_ths_sectors(client, today)
        
        tw.stock_topics = _build_inverted_index(tw.topics)
        return tw
    
    def _load_ths_sectors(self, client: "TushareClient", today: str) -> None:
        """从本地数据库加载 THS 活跃板块（不调用 Tushare API）。"""
        from vendor.tushare_db.database import Database
        
        db = Database()
        with db.session() as session:
            # 查询活跃的 THS 概念板块（type=N）
            result = session.execute(text('''
                SELECT DISTINCT 
                    m.ts_code, 
                    i.name, 
                    i.type
                FROM ths_member m
                JOIN ths_index i ON m.ts_code = i.ts_code
                WHERE m.end_date IS NULL 
                  AND i.end_date IS NULL
                  AND i.type IN ('N', 'I')  -- 概念+行业
                LIMIT 500  -- 限制板块数量
            '''))
            
            for row in result.fetchall():
                ts_code = row.ts_code
                if ts_code not in self.topics:
                    self.topics[ts_code] = {
                        "name": row.name,
                        "members": set(),
                        "member_meta": {},
                        "active": True,
                        "type": row.type,  # 新增类型标识
                    }
                    self.source_map[ts_code] = "THS"
            
            # 批量加载成分股
            for ts_code in self.topics:
                if self.source_map.get(ts_code) == "THS":
                    result = session.execute(text(f'''
                        SELECT con_code, con_name
                        FROM ths_member
                        WHERE ts_code = '{ts_code}' AND end_date IS NULL
                    '''))
                    for row in result.fetchall():
                        self.topics[ts_code]["members"].add(row.con_code)
                        self.topics[ts_code]["member_meta"][row.con_code] = {
                            "hot_num": 0,  # THS 无热度字段
                            "desc": "",
                        }
```

### 4.2 板块优先级排序

```python
def score_with_priority(ts_code: str, source: str, sector_type: str) -> float:
    """计算板块优先级分数。"""
    base_score = {
        ("KPL", None): 1.0,      # KPL 热点题材
        ("THS", "N"):  0.8,      # THS 概念板块
        ("THS", "I"):  0.6,      # THS 行业板块
        ("THS", "R"):  0.3,      # THS 地区板块
    }.get((source, sector_type), 0.5)
    
    return base_score
```

---

## 5. 风险与注意事项

### 5.1 数据一致性

- THS 板块成分每日可能变化（区间历史模型）
- KPL 题材每日快照可能存在延迟
- 需要定时同步数据（建议每日盘前 + 盘中实时）

### 5.2 性能影响

- THS 数据量大（41万+关系），内存占用增加
- 建议按需加载（先加载板块索引，成分股延迟加载）
- 考虑 Redis 缓存热门板块数据

### 5.3 用户体验

- 板块数量激增可能导致信息过载
- UI 需要更强的筛选和搜索能力
- 建议提供"智能推荐"，只展示高相关性板块

---

## 6. 结论

**tdx_member 不适合** ❌
- 板块数量太少（仅19个地区板块）
- 不满足题材监控需求

**ths_member 强烈推荐** ✅
- 数据丰富（2508个板块）
- 覆盖全面（行业+概念+地区）
- 可作为 KPL 的有力补充

**最佳方案**:
- **保持 KPL 作为主线**（热点题材，快速响应市场）
- **引入 THS 作为辅线**（行业板块，全局视角）
- **实施渐进式上线**（先验证，后集成）

---

## 附录：查询示例

### A.1 查询股票的所有板块归属（THS）

```sql
SELECT 
    i.name AS board_name,
    i.type AS board_type,
    m.start_date,
    m.end_date
FROM ths_member m
JOIN ths_index i ON m.ts_code = i.ts_code
WHERE m.con_code = '600519.SH'  -- 贵州茅台
  AND m.end_date IS NULL
  AND i.end_date IS NULL
ORDER BY i.type, i.name;
```

### A.2 查询板块的所有成分股（THS）

```sql
SELECT 
    m.con_code,
    m.con_name,
    m.start_date
FROM ths_member m
WHERE m.ts_code = '886035.TI'  -- 毫米波雷达
  AND m.end_date IS NULL
ORDER BY m.con_code;
```

### A.3 统计各数据源的板块数量

```sql
-- TDX
SELECT 'TDX' AS source, COUNT(DISTINCT ts_code) AS board_count
FROM tdx_member WHERE end_date IS NULL
UNION ALL
-- THS
SELECT 'THS', COUNT(DISTINCT ts_code)
FROM ths_member WHERE end_date IS NULL
UNION ALL
-- KPL
SELECT 'KPL', COUNT(DISTINCT ts_code)
FROM kpl_concept_cons
WHERE trade_date = (SELECT MAX(trade_date) FROM kpl_concept_cons);
```

---

**报告作者**: AI Research Agent  
**数据来源**: `/nas/tushare_db/tushare.db`  
**相关 Issue**: #46 题材板块精简
