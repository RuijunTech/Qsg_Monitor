# signal-code-spec：信号代码 / 策略代码接口契约

> 本目录是 Qsg_Monitor 唯一的跨仓库代码契约：`qsg-aggregation`（Rust）与 `service`（Python）双方实现信号/策略代码时必须遵守这里的接口定义。
> 术语见仓库根 `CONTEXT.md` 的"信号代码 / 策略代码 / 调度器 / 三段式结构 / 消费契约层"词条。

## 契约版本

- `CONTRACT_VERSION = "0.1.0"`（Rust `rust/src/types.rs` 与 Python `python/signal_code_spec/types.py` 各定义一份，必须一致）
- 破坏性改动必须 bump 版本并在本文件"变更记录"登记；两端实现同步升级。
- 一致性验证：两端读取同一份 `tests/fixtures/smoke.json`，产出必须相同（见"验证方式"）。

## 三段式结构

所有信号与策略（预置或客户自定义）都是同一个抽象，统一三段式：

1. **数据提取接口**：声明需要哪些输入，不关心数据从哪来。
   - 信号：`required_fields() -> Vec<FieldSpec>`（原始数据字段）
   - 策略：`required_signals() -> Vec<SignalId>`（已计算好的信号值）
2. **处理逻辑**：`compute(input) -> ScoreValue`，只按内部逻辑计算并返回结果。
3. **输出接口**：由调度器根据场景决定（实时 → 共享内存；回放 → 本地硬盘），**不属于代码本身**。

三段式使同一份代码能被调度器分别用于实时计算与历史回放，调用方式完全一致——这也是"历史回放需覆盖预置信号"得以成立的基础。

## 共享类型注意事项

- **Timeframe**：`Minute` 的内部粒度（1m/5m/15m 等）暂不建模，待有信号需要时 bump 版本并补充字段。

## 信号 vs 策略

| | 输入 | 输出 | 数据提取接口 |
|---|---|---|---|
| `SignalCode` | 原始数据（hlib 行情 / Tushare / DataYes / Level2） | 单项打分 | `required_fields()` |
| `StrategyCode` | 已计算好的信号打分 | 综合打分 | `required_signals()` |

策略组合是相对更重的计算，放在独立的"策略计算任务"进程执行，不在聚合层（避免阻塞共享内存读写）。

## 三种表达形式（复杂度台阶）

1. **描述性逻辑**：自然语言描述（AI 生成时的中间形态，需转成表达式或代码才能执行）。
2. **表达式**：简单场景的规则表达式（策略起步阶段即此形态；简单信号也可停留在此层）。见 `expression.rs` / `expression.py`。
3. **原始数据 + 代码**：完整三段式代码，需要直接处理原始数据的复杂信号才使用。

## 打分约定（score）

- `score` 为 f64，**必须是有限值**（禁止 NaN / ±Inf）。
- Rust 用 `ScoreValue::new(score)` 构造，非有限值返回 `SpecError::ScoreOutOfRange`；Python `ScoreValue` 是 `frozen=True` 的 dataclass，构造时通过 `__post_init__` 自动校验，且字段不可被外部修改。
- 方向约定：**越大表示信号越强 / 越值得关注**。
- 是否归一化由信号作者负责；`StrategyCode` 组合时假设各信号已归一化或同量纲，否则加权无意义。
- `meta` 为可选附加信息，建议用 `"triggered"` / `"threshold"` 等键说明阈值触发情况。

## 目录结构

```
signal-code-spec/
├── README.md                 # 本文档
├── rust/                     # Rust trait 绑定（crate: signal_code_spec）
│   ├── Cargo.toml
│   ├── src/{lib,types,signal,strategy,expression}.rs
│   └── tests/contract_smoke.rs
├── python/                   # Python Protocol 绑定（package: signal_code_spec）
│   ├── pyproject.toml
│   ├── signal_code_spec/{__init__,types,signal,strategy,expression}.py
│   └── tests/test_contract.py
└── tests/fixtures/smoke.json # 共享契约 smoke test 数据
```

## 验证方式（契约 smoke test）

两端读取同一 fixture，跑同一组参考实现（`pct_change` 信号、`turnover_norm` 信号、`first_board` 策略），断言产出一致：

```bash
# Rust（在 rust/ 下，需安装 Rust 工具链）
cd rust && cargo test

# Python（在 python/ 下）
cd python && python3 -m unittest discover -s tests -v
```

fixture：`close=12.10, prev_close=11.00, turnover_rate=8.5`，
期望 `pct_change=0.10, turnover_norm=0.085, first_board=0.094`。

## 边界：不在本 spec 内

- **消费契约层**：写入接口（Rust/Python binding）与信号/策略输出端点的网络格式、校验方式，属 Qsg_Monitor 侧另行定义（见 CONTEXT.md"消费契约层"）。
- **表达式引擎选型**：`evalexpr` / `rhai` 等具体实现留待实施阶段技术选型，本 spec 只定义 `ExpressionEngine` 接口。
- **序列化/传输格式**：类型的内存表示由本 spec 定义，JSON/二进制传输格式由消费契约层定义。

## 变更记录

- 0.1.0（2026-09-07）：初版三段式接口 + 表达式接口 + 契约 smoke test。
