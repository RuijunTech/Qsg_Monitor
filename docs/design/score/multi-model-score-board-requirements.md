# 多模型共享内存打分与动态看板列

> **状态**：已确认需求（2026-10-20，两轮评审定稿）
> **范围**：多模型并行打分 Runner、分数共享内存 v2、最新结果表、看板动态列
> **术语**：见 `CONTEXT.md`；看板现行契约见 `docs/design/board/board-contract.md`；架构见 `docs/plan_20260907.md`
>
> **对既有文档的影响**（实施时同步修订，本文为准）：
>
> | 文档 | 影响 |
> |---|---|
> | `docs/design/board/board-contract.md` §2 列 7/8（得分/封板概率） | 列口径改为本文 §6.5 列配置驱动 |
> | `docs/design/score/scoring-runtime-version-switch-design.md` | 其管理的单模型 Runner / release / 激活链路**休眠**（本文 §4.2），代码保留 |
> | `docs/design/score/in-memory-score-no-compat-plan.md` | 历史文档，无影响 |

## 1. 背景与目标

当前打分链路是**单模型、固定两输出**：一个 `limit_up` 算法在独立 Runner 里每轮产出
`score` / `seal_prob` 两列，落 `strategy_score` 表（PK `(trade_date, ts_code, strategy_id)`），
看板硬编码 13 列中固定两列展示。新增模型或新增输出字段都要改表、改看板、改前端。

目标链路：

```text
因子共享内存（仅六张看板股票池）
    → 独立 multi-model Score Runner（每轮完成 +5s 再来）
        → 多模型并行计算（线程池，单模型失败互不阻断）
            → 每模型输出多个命名字段（score / seal_prob / rank ...）
    → 分数共享内存（v2 段）
    → FastAPI 消费者 UPSERT 最新结果表
    → Board API 返回 columns + rows.model_values
    → 前端按 columns 动态渲染
```

核心转变：**从"单模型固定两列"变成"多模型多输出、列由数据库配置驱动"**。
新增模型 = seed 一行 registry + 若干行列配置，不改表结构、不改前端代码。

## 2. 已确认决策

| # | 决策 | 出处 |
|---|---|---|
| D1 | 新 multi-model Runner **直接替换**旧 limit_up Runner；直接切换，无并行验证窗 | Q1/Q20 |
| D2 | 旧打分运行时（release / 激活 / 候选验证 / 上传）**代码不动，只从启动路径摘除**，休眠待删 | Q16/Q25 |
| D3 | `admin/scoring` 管理页与 API **原样保留**（不加横幅 / 不返回 409）；休眠后误调用会失败在休眠体系上，风险记档接受 | Q25 |
| D4 | 新 Runner 仍挂 **supervisor**（心跳 / 有限重启 / 段创建基建复用）；`release_id` / `task_id` 降为可选 | Q16 |
| D5 | **不留应急回滚开关**；回滚 = 部署回退；必须配套"盘中连续 N 轮无输出"告警日志 | Q24/Q20 |
| D6 | 调度 = 上一轮全部模型完成后 +5s；**5s 是最小间隔，不是精确周期** | Q12 |
| D7 | 线程池并行、每模型独立 try、**软超时**默认 4s（registry 可按模型覆盖），超时弃结果不强杀线程 | Q15 |
| D8 | 输入标的池 = **六张 `*_snapshot` 表全量行并集**（展示过滤 / seal_prob 门槛 / latch 之前）；Runner 只读 immutable.db | Q13/Q22 |
| D9 | 截面输出（rank）允许；模型接口 = 全池行进、全池结果出；**rank universe = 看板池** | Q10/Q13 |
| D10 | 同一轮所有模型使用**同一份因子快照 + 同一份池** | 需求 |
| D11 | 首版模型**只消费共享内存因子**；板块、日频等外部数据必须先转成因子 | 需求 |
| D12 | 输出值**仅数值**（REAL；rank 存整数浮点）；不支持字符串 / 布尔 | Q9 |
| D13 | 新结果表 PK = `(trade_date, ts_code, model_id, output_name)`；UPSERT 带 `produced_at` 新者胜；`strategy_score` 不迁移不双写 | Q5/Q14 |
| D14 | 分数段**单段**、帧带 `model_id` + 多输出同帧、槽位键含 `model_id`；schema **v2 新段名**，不留旧布局读兼容 | Q14 |
| D15 | 结果表 + `model_registry` + 列配置表**全放 immutable.db**；seed 由 FastAPI 启动幂等自检执行（表空才写默认行，不覆盖已有配置）+ 代码默认列配置兜底 | Q21/Q2/Q6/Q31 |
| D16 | registry 启动读 + 60s 刷新、下一轮生效；模型文件固定目录 `service/models/<model_id>/<version>/`；**盘中版本变更不允许**（日志提示重启） | Q19 |
| D17 | 失败模型当轮无输出 = 不 UPSERT，表值自然保留；无成功结果不造值；跨交易日按 PK 隔离 | Q14/需求 |
| D18 | 13 列契约重写：score / seal_prob 移出硬编码改列配置驱动；`columns` 返回**全量列序**，前端**完全由 columns 驱动**；localStorage 存档升 v6 | Q7/Q18 |
| D19 | 展示门槛（seal_prob ≥ 0.75）与 latch 改用 `admission_output` 指定的主模型字段（默认 `limit_up_v1.seal_prob`） | Q8 |
| D20 | 切换日前的历史日期无分显示 `-`；**回放补分是明确特性**（回放某日 = 该日走同一链路重算入新表） | Q17/Q23 |
| D21 | 六张看板**共用同一套列配置**，仅股票池不同 | 需求 |
| D22 | `test_board_columns.py` 三方守护重写为"基础列契约 + 列配置表"两段验证 | Q18 |
| D23 | 输入行 = **池 ∩ 因子覆盖集**；无因子标的不出分（null）、不喂全零行；rank 在输入行集合内排名（容量模式池无因子标的长期无分，接受） | Q26 |
| D24 | **准入模型停用保护**：`enabled=0` 的模型是 `admission_output` 来源时拒绝生效 | Q27 |
| D25 | 资源上限：每模型输出 **≤8** 字段（超限拒载）、分数段默认 **262144** 槽、线程池 **min(模型数, 8)** 超出排队 | Q28 |
| D26 | `model_values` 只含 enabled 列且该模型有输出的键 | Q29 |
| D27 | 状态接口：`GET /admin/multi-score/status` 明细 + `/system/health` 聚合布尔 `multi_score_ok`；数据经 supervisor 心跳载荷聚合 | Q30 |
| D28 | seed 由 FastAPI 启动幂等自检执行；只在表空时写默认行，不覆盖已有配置 | Q31 |

## 3. 架构与进程拓扑

### 3.1 运行边界

```text
因子进程（不变）
    └── 加载因子 .so，写因子共享内存

supervisor
    ├── 管理因子进程（不变）
    ├── 管理 multi-model Runner（新；心跳 + 有限重启 + 创建分数段 v2）
    └── 旧 runner / 候选链 / release 激活：不再启动（代码保留休眠）

multi-model Runner（新独立进程）
    └── 读 registry + 池（immutable.db 只读）+ 因子段 → 多模型并行推理 → 写分数段 v2

FastAPI
    ├── 新消费者：读分数段 v2 → UPSERT model_score_latest
    ├── 看板：读 model_score_latest + 列配置 → columns + model_values
    ├── 状态接口：GET /admin/multi-score/status + health 聚合布尔（§7.1）
    └── 旧 consumer_runtime 不再启动；admin/scoring 路由与页面不动（D3）
```

### 3.2 启动路径变更清单（唯一改动面，D2/D25）

| 位置 | 变更 |
|---|---|
| FastAPI lifespan | 不启动旧 `consumer_runtime`；启动新消费者（读 v2 段 UPSERT 新表） |
| supervisor | 不再生成旧 `runner-config.json` / release 链；改为管理 multi-model Runner（简化 config：shm 路径、心跳间隔、段参数；`release_id`/`task_id` 可选） |
| `admin/scoring` 页面与 API | **不动**（可查看历史任务；写操作会失败在休眠体系上，D3 已接受） |
| 其余旧代码 | 一律不动，下个里程碑统一删除 |

## 4. 计算模型

### 4.1 调度

- 每轮 = 取池 → 读因子段稳定快照 → 组装输入行 → 多模型并行推理 → 写分数段；**全部完成后等 5s** 再启动下一轮，不重叠（D6）。
- 模型超时 / 失败不拖累下一轮：超时结果当轮作废，下一轮照常参与。

### 4.2 并行与超时

- 线程池并行执行（现有 xgboost / numpy 推理释放 GIL）；**线程池大小 = min(模型数, 8)**，超出的模型排队等下一轮并记 WARN（D25）。若未来接入纯 Python CPU 密集模型导致串行化，再评估进程池，本期不做。
- 每模型独立 try：异常只记该模型 `last_error / failed_count / last_success`，按轮重试，不做指数退避和永久降级。
- **软超时**：到点弃结果、记日志，不强杀线程；runaway 线程自然结束后其结果被丢弃。默认 4s（一轮 5s 里留 1s 给组装与写段），registry `timeout_s` 可按模型覆盖。

### 4.3 股票池（D8/D9）

- 池 = 六张 `*_snapshot` 表（`first_board_auction` / `first_board_intraday` / `consecutive_auction` / `consecutive_intraday` / `tipping_mode` / `capacity_mode`）当日**全量行**的 ts_code 并集——是展示过滤、seal_prob 门槛、latch **之前**的行（展示过滤依赖 seal_prob，先有分才谈过滤，不可反向）。
- Runner **只读**打开 immutable.db 取池与 registry（WAL 模式多读单写并发安全，`busy_timeout` 沿用）。
- `trade_date` 与池表内日期同源（看板 `panels_trade_date()` 同一逻辑）。
- 后果实现在语义里：**新入池标的首分延迟一个调度周期**（≤5s + 池读取滞后），此为预期行为不是 bug；早盘池为空时空转（DEBUG 日志，不算错误）。
- **rank universe = 看板池**：名次随池动态变化（新标的入池会使池内名次整体变动），接受此口径。
- **输入行 = 池 ∩ 当轮因子覆盖集**（D23）：因子段中至少有一条记录的标的才进输入行；池内无因子的标的不出分（看板显示 `-`），**不喂全零行**——缺列填 0 是为个别列缺失兜底，全部信息缺失的标的产出一个看起来合法的伪分比不出分危险。后果：容量模式02 池内无因子的标的长期无分（因子侧扩容覆盖属 D11 范围）。

### 4.4 快照一致性（D10）

同一轮内：所有模型看到**同一份**因子快照（一次读取、签名校验）+ **同一份**池（一次查询）。registry 变更不作用于进行中的轮次。

### 4.5 模型接口（D9/D11/D12）

```python
def predict(rows: list[dict], trade_date: int) -> list[dict]:
    """输入全池行（{ts_code, 因子名列: 值, ...}），输出全池结果。

    返回每行: {"ts_code": ..., "<output_name>": <float>, ...}
    截面输出（如 rank：先逐股打分再整体排名）在模型内部两阶段完成。
    """
```

- 输入行 = 因子快照按 symbol 聚合的 `signal.field` 列（沿用现行展开规则），范围 = 池 ∩ 因子覆盖集（§4.3）；缺失因子填 `0.0` + `skip_invalid=True`（沿用 D1 决策——仅限个别列缺失，不适用于全无因子标的）。
- 首版模型只消费因子共享内存中的因子；板块、日频等外部数据必须先转换为因子（因子侧扩容，不在本文范围）。
- 输出值仅数值；`output_name` 由模型自定义（`score` / `seal_prob` / `rank` ...），不同模型输出互不覆盖。

## 5. 数据契约

### 5.1 因子输入快照

每轮组装（沿用现行 `FactorSnapshot` 稳定快照机制：读前读后 ver 签名比对，不稳重试一次，仍不稳标记 unstable 跳过本轮）：

```json
{
  "trade_date": 20261020,
  "ts_code": "600000.SH",
  "input_ts": 1777000000.5,
  "factors": {"limit_up_amount.amount": 123456789.0, "limit_up_strength.value": 0.42}
}
```

只覆盖池内标的（§4.3）。

### 5.2 分数共享内存段 v2（D14）

- **单段**，新段名（如 `qsg_scores_v2`），schema 版本 v2，**不保留旧布局读兼容**（旧链路已下线，D1）。
- 槽位布局沿用"每 key 固定槽、更新即覆盖、段恒定不轮转"模式；**槽位键 = `hash(trade_date, ts_code, model_id)`**；容量必须按"标的数 × 模型数"扩容：**默认 262144 槽**（≈ 65536×4，supervisor 可配，D25）。
- 帧逻辑字段（二进制布局由实施设计定）：

```text
seq            u64    槽位版本号（单调）
trade_date     str
ts_code        str
model_id       str
model_version  str
outputs        [(output_name, value), ...]   # 同一次推理的全部输出字段同帧
input_ts       float   # 因子快照时间
produced_at    float   # 推理完成时间
release_id     str?    # 可空（运行追踪，不参与业务 key）
task_id        str?    # 可空
```

- 业务 key（`outputs` 展开后）= `(trade_date, ts_code, model_id, output_name)`，同 key 保留最新。
- 沿用**每 5s 全量重发**机制（消费者重启追平）。

### 5.3 最新结果表 `model_score_latest`（D13/D15，immutable.db）

```sql
CREATE TABLE IF NOT EXISTS model_score_latest (
    trade_date    TEXT NOT NULL,
    ts_code       TEXT NOT NULL,
    model_id      TEXT NOT NULL,
    output_name   TEXT NOT NULL,
    model_version TEXT,
    value         REAL,
    input_ts      REAL,
    produced_at   REAL,
    updated_at    TEXT,
    release_id    TEXT,   -- 可空：运行追踪，不参与唯一键
    task_id       TEXT,   -- 可空
    PRIMARY KEY (trade_date, ts_code, model_id, output_name)
);
```

UPSERT（单写者消费者执行，`produced_at` 新者胜，挡重启回放 / 乱序回退）：

```sql
INSERT INTO model_score_latest
    (trade_date, ts_code, model_id, output_name, model_version, value,
     input_ts, produced_at, updated_at, release_id, task_id)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(trade_date, ts_code, model_id, output_name) DO UPDATE SET
    model_version = excluded.model_version,
    value         = excluded.value,
    input_ts      = excluded.input_ts,
    produced_at   = excluded.produced_at,
    updated_at    = excluded.updated_at,
    release_id    = excluded.release_id,
    task_id       = excluded.task_id
WHERE excluded.produced_at >= model_score_latest.produced_at;
```

- `strategy_score` 表**保留不迁移不双写**（历史数据原地不动）。
- 看板读侧**只读本表**：表里没有 → null。切换日前的历史日期因此无分（D20），回放后补齐。

### 5.4 模型注册表 `model_registry`（D15/D16，immutable.db）

```sql
CREATE TABLE IF NOT EXISTS model_registry (
    model_id         TEXT PRIMARY KEY,   -- 如 'limit_up_v1'
    model_version    TEXT NOT NULL,
    enabled          INTEGER NOT NULL DEFAULT 1,
    display_name     TEXT,
    admission_output TEXT,               -- 全表至多一行非空；如 'limit_up_v1.seal_prob'
    expanded_path    TEXT NOT NULL,      -- 相对 service/models/，部署时放好
    entry            TEXT NOT NULL,      -- 'module:attr'，如 'limit_up:load_model'
    input_factors    TEXT,               -- JSON 数组；空 = 全部因子
    timeout_s        REAL,               -- 空 = 默认 4s
    updated_at       TEXT
);
```

- **刷新语义**：启动读一次 + 每 60s 重读；变更下一轮生效，不改进行中的轮次。
  - 新增（enabled）→ 下一轮全新加载并运行；
  - `enabled=0` → 下一轮停跑（段与表中旧值保留，看板沿用，不删值）；**例外**：该模型是 `admission_output` 来源时拒绝停用（D24）；
  - `model_version` 变化 → **盘中不生效**，记 ERROR 日志提示需重启。
- 约束：`admission_output` 至多一行非空，且必须指向 enabled 模型的 enabled 列（seed/写入侧校验）。
- **准入模型停用保护（D24）**：`enabled=0` 的模型恰是 `admission_output` 来源时，该停用**拒绝生效**（ERROR 日志）——必须先把 `admission_output` 指向别处，防止一次误操作清空六表准入。
- **输出字段上限（D25）**：每模型输出 ≤8 个字段；加载后首轮输出超限即拒绝运行该模型（ERROR），此后按轮校验、超限当轮作废。
- **命名约束**：`model_id` 与 `output_name` 不得包含 `.`（`column_key` 解析歧义），seed/加载校验。
- 本期模型文件无上传机制：固定目录约定 `service/models/<model_id>/<version>/`，由部署放置（D16）。

### 5.5 看板模型列配置 `board_model_column`（D15/D18/D21，immutable.db）

```sql
CREATE TABLE IF NOT EXISTS board_model_column (
    column_key    TEXT PRIMARY KEY,   -- 固定 '{model_id}.{output_name}'
    model_id      TEXT NOT NULL,
    output_name   TEXT NOT NULL,
    label         TEXT NOT NULL,      -- 界面列名
    display_order INTEGER NOT NULL,   -- 全局排序键，见下
    format        TEXT,               -- 见 format 词表
    unit          TEXT,               -- 展示后缀（可空）
    sortable      INTEGER NOT NULL DEFAULT 1,
    enabled       INTEGER NOT NULL DEFAULT 1
);
```

- **`display_order` 是全局排序键**：基础 11 列占用保留值（10/20/…/110，见 §6.1），模型列取任意整数插入其间；同值按 `column_key` 字典序稳定排序。
- **format 词表**（本期仅数值，D12）：`int`（整数）、`float:<n>`（固定 n 位小数）、`pct:<n>`（×100 加 %）、`prob`（[0,1] → 百分比一位小数）、`amount`（元 → 万/亿自适应）。未知 format 前端按 `float:2` 兜底。
- `enabled=0` 的列不出现在 `columns` 响应与 `model_values` 里（模型照常计算，纯展示开关，D26）。
- **seed 默认**（FastAPI 启动幂等自检执行，**只在表空时写默认行、不覆盖已有配置**；代码内置同款默认作空表兜底，D15/D28）：

```json
[
  {"column_key": "limit_up_v1.score",     "model_id": "limit_up_v1", "output_name": "score",     "label": "得分值",   "display_order": 95, "format": "float:0", "sortable": 1, "enabled": 1},
  {"column_key": "limit_up_v1.seal_prob", "model_id": "limit_up_v1", "output_name": "seal_prob", "label": "封板概率", "display_order": 96, "format": "prob",    "sortable": 1, "enabled": 1}
]
```

配 `model_registry` 中 `admission_output = 'limit_up_v1.seal_prob'`，**精确复现现行 13 列布局与门槛口径**。

## 6. 看板契约

### 6.1 基础列与全量列序（D18）

现行 13 列中移出"得分 / 封板概率"，剩 **基础 11 列**（代码定义，单一事实来源仍在 `board/columns.py`，契约同步修订）：

| display_order（保留） | key | label |
|---|---|---|
| 10 | `time` | 时间 |
| 20 | `code` | 代码 |
| 30 | `name` | 名称 |
| 40 | `price` | 最新价 |
| 50 | `pct_chg` | 涨幅 |
| 60 | `auction_pct` | 竞价涨幅 |
| 70 | `auction_amount` | 竞价金额 |
| 80 | `amount` | 金额 |
| 90 | `float_mv` | 流值 |
| 100 | `topics` | 概念 |
| 110 | `content` | 异动原因 / 新闻事件 |

`columns` 响应 = 基础列（代码生成）+ 模型列（DB 生成），按 `display_order` 全局排序。前端**完全由 columns 驱动**：列序、label、宽度拖拽、排序白名单（`sortable=true` 列）全部来自响应；基础列渲染器（时间截断、金额万/亿、涨幅配色等）按 key 内置。**`format` 字段仅模型列携带**（词表见 §5.5）；基础列不带 `format`，渲染语义由代码契约守护。localStorage 列宽/顺序存档 key 升 **v6**（现有 sanitize 逻辑已能丢弃未知 key、自动补新列）。

### 6.2 行数据

- 行结构 = 现行基础字段（`row_id` / `time` / `code` / … / `hidden` / `news` 语义不变）+ 新增：

```json
"model_values": {
  "limit_up_v1.score": 82.5,
  "limit_up_v1.seal_prob": 0.91,
  "limit_up_v2.rank": null
}
```

- 键为 `column_key`，**只含 enabled 列且该模型有输出的键**（D26）；表里无行 → `null`（前端显示 `-`）。**0 与 null 语义沿用看板现行规则**：0 是合法值照常展示，缺失必须 null，任何一端不得用 0.0 兜底。
- 六表共用同一份列配置（D21），仅池不同。

### 6.3 展示门槛与 latch（D19）

- `BOARD_MIN_SEAL_PROB`（默认 0.75）作用于 `admission_output` 指定字段的 `model_values` 值；`tipping_mode` 豁免、latch（进过看板不消失、`board_admitted_<date>.json` 记档）逻辑不变。
- `admission_output` 缺失或指向的值无 → 现行"无 seal_prob 不展示"行为（latch 命中除外）。

### 6.4 Board API / SSE 示例（实施契约）

SSE `GET /board/first-board-auction/stream`，事件 `panels`，data 结构（节选）：

```json
{
  "date": "20261020",
  "columns": [
    {"key": "time",           "label": "时间",     "base": true,  "display_order": 10,  "sortable": true},
    {"key": "code",           "label": "代码",     "base": true,  "display_order": 20,  "sortable": true},
    {"key": "name",           "label": "名称",     "base": true,  "display_order": 30,  "sortable": true},
    {"key": "float_mv",       "label": "流值",     "base": true,  "display_order": 90,  "sortable": true},
    {"key": "limit_up_v1.score",     "label": "得分值",   "base": false, "display_order": 95, "sortable": true, "format": "float:0", "unit": null},
    {"key": "limit_up_v1.seal_prob", "label": "封板概率", "base": false, "display_order": 96, "sortable": true, "format": "prob",    "unit": null},
    {"key": "topics",         "label": "概念",     "base": true,  "display_order": 100, "sortable": true}
  ],
  "groups": [
    {
      "id": "first_board", "name": "首板组", "subtitle": "封板率",
      "metrics": {"open_pct": 1.25, "high_pct": 3.1, "low_pct": 0.4, "close_pct": 2.2, "emotion": null, "status": "监控中", "position": null},
      "tables": [
        {
          "id": "first_board_auction", "name": "首板竞价01", "seal_rate": 66.7, "count": 3,
          "rows": [
            {
              "row_id": "600000.SH", "time": "09:25:00", "code": "600000", "name": "浦发银行",
              "price": 12.34, "pct_chg": 10.01, "amount": 5600000000.0, "float_mv": 210000000000.0,
              "auction_pct": 9.98, "auction_amount": 1200000000.0,
              "topics": ["大金融"], "reason": "银行板块异动", "news": null, "hidden": false,
              "model_values": {"limit_up_v1.score": 82.5, "limit_up_v1.seal_prob": 0.91}
            }
          ]
        }
      ]
    }
  ]
}
```

- `columns` 随 SSE 帧携带：广播器的帧 hash 去重天然保证"columns 不变不推帧、变了必推"。
- 历史日期（D20）：`model_values` 全 null（显示 `-`），基础 11 列照常来自各自来源；该日期被回放过则新表有行、有分。
- **回放与 live 互斥**（沿用现行 `signal_ingest` 行为）：回放独占喂价链路，期间 live 无新 tick、分数停更属预期；回放结束恢复 live 后自动续跑。

## 7. 异常与失败处理矩阵

| 场景 | Runner/消费者行为 | 看板表现 |
|---|---|---|
| 单模型推理失败 | 当轮该模型无输出；记 `last_error` / `failed_count` / `last_success`，下一轮重试 | 该模型列沿用最近成功值，**不展示过期提示** |
| 模型超时（> timeout_s） | 软超时弃结果，不强杀线程 | 同上 |
| 因子段缺失 / 头部非法 / 截断 | 轮空转，ERROR 日志 + 计数；进程不死（supervisor 心跳照常） | 全部模型列沿用旧值 |
| Runner 读 immutable.db 失败（池 / registry 查询异常） | 轮空转，ERROR 日志 + 计数；沿用上轮池与 registry，下一轮重试 | 值停更，无过期提示 |
| 因子快照不稳定（签名变化） | 重试一次；仍不稳标记 unstable 跳过本轮 | 同上 |
| 池为空（早盘 / 非交易日） | 空转，DEBUG 日志，不算错误 | 无行可展示 |
| 同轮重复结果（同 key 多值，不应发生） | UPSERT `produced_at` 新者胜，最终一致；WARN 日志 | 最新值 |
| 乱序 / 重启回放旧帧 | `produced_at >=` 保护拒绝回退 | 不回退 |
| Runner 重启 | supervisor 有限重启拉起；首轮重算 + 5s 全量重发恢复段 | 约 1~2 个调度周期空窗（含模型加载） |
| FastAPI / 消费者重启 | 表值仍在；段全量重发追平 | 不变 |
| registry `enabled=0` | 下一轮停跑，不删段 / 表旧值 | 该模型列沿用旧值 |
| registry 版本盘中变更 | 不生效，ERROR 日志提示重启 | 维持旧版本输出 |
| 模型文件缺失 / 加载失败 | 仅降级该模型，其余照常 | 该模型列 null / 沿用旧值 |
| 新入池标的 | 下一轮起有分（§4.3） | 首分延迟一个周期，预期行为 |
| **盘中连续 N 轮（默认 3）无任何模型输出** | **ERROR 日志 + 状态接口暴露计数**（D5 告警要求，供告警接入） | 值停更，无过期提示 |

### 7.1 状态接口（D27）

- `GET /admin/multi-score/status`（不鉴权，沿看板 / health 现状）：runner 心跳、各模型 `last_success` / `failed_count` / `timeout_count`、连续空轮计数、分数段与消费者摘要；数据由 supervisor 聚合（Runner 心跳载荷携带各模型统计）。
- `/system/health` 增加聚合布尔 `multi_score_ok`（供告警抓取），明细查专口。

失败语义总纲（D17）：**失败 = 当轮不 UPSERT**，表中自然是最近成功值；从未成功过则无行、无值、不造值；跨交易日按 PK 天然隔离（昨日值不会串到今日）。

## 8. 切换与回滚预案（D1/D5/D20）

**直接切换，无并行验证窗**。步骤：

1. 迁移模型文件：现有 limit_up 解压目录（含 manifest / 模型文件）复制到 `service/models/limit_up_v1/<version>/`；
2. 建表与 seed：FastAPI 启动自检自动执行（表空时写入默认 registry / 列配置，幂等，D28）；
3. 部署新代码（含 §3.2 启动路径变更），supervisor 拉起新 Runner 与新消费者；
4. 验证：`model_score_latest` 出现当日行、看板模型列显示、门槛与 latch 生效。

**切换瞬间空窗（预期）**：切换后至 Runner 首轮完成前（模型加载 + 首轮推理，预计 <1 分钟），看板模型列全 `-`。

**回滚 = 部署回退**（git revert + 重启，分钟级），不留运行期开关：回滚后旧链路（supervisor 旧配置 + 旧 Runner + 旧 consumer）恢复运行并写 `strategy_score`，看板读回旧列口径。切换日当天的观测依赖 §7 的"连续无输出"告警日志 + 状态接口。

已知接受的后果：

- 切换日前的历史日期看板无分（除非回放该日补分，D20）；
- 休眠的 `admin/scoring` 页面与 API 仍可被调用，操作会失败在休眠体系上（D3）。

## 9. 测试守护与验收

**测试守护**：

- `test_board_columns.py` 重写：基础 11 列契约（代码 ↔ 本文档 §6.1 ↔ 前端）+ 列配置段（seed ↔ DB ↔ `columns` 响应排序 / format / sortable）；
- 新增：消费者 UPSERT `produced_at` 保护（乱序不回退）、六表池并集读取 + 池 ∩ 因子覆盖集过滤（无因子标的 null）、模型超时 / 失败隔离（注入故障模型）、空池 / 段缺失 / immutable.db 读失败空转、准入模型停用拒绝生效、输出字段超限拒载、截面输出（rank）全池接口、回放补分写新表、状态接口与 `multi_score_ok`。

**验收清单**：

1. ≥2 模型并行（含 1 个故障注入模型），单轮产出互不影响；
2. 故障模型当轮无输出、其余照常，看板该列沿用旧值且无过期提示；
3. 超时模型结果被弃，下一轮自动恢复；
4. 空池 / 因子段缺失空转不崩、不误报错误；
5. UPSERT 乱序不回退（`produced_at` 保护）；
6. 动态列：加列 / 停列 / 改排序在下一帧生效；localStorage v6 迁移不丢自定义宽度；
7. 门槛与 latch 用 `admission_output` 字段，行为与切换前一致；
8. 回放某历史日 → 该日 `model_values` 出现；
9. 切换日之后新交易日开市，首轮 5 分钟内六表均有分。

## 10. 本期边界（不做清单）

- 模型上传、版本切换、候选验证、发布回滚（旧体系休眠待删，D2）；
- 列配置管理界面（seed 脚本 / SQL 维护）；
- 模型对象热重载、盘中版本变更（D16）；
- 字符串 / 布尔输出、枚举映射 format（D12）；
- 旧链路代码删除（下个里程碑）；
- 板块、日频等外部数据接入（必须先转因子，D11）。

---

**附：实施时的单一事实来源映射**——列契约 `board/columns.py`（重写）、池与池表 `board/groups.py` + `persistence/schema.py`（六张 `*_snapshot`）、分数段 v2 `runner/score_writer.py` + `scoring/segments.py`、新表与 seed `persistence/schema.py`、消费者 `scoring/`（新）、registry 加载 `runner/`、前端动态列 `components/board/BoardTable.tsx` + `lib/boardTypes.ts`。
