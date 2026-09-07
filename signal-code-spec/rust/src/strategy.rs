//! 策略代码三段式接口。

use crate::types::{Result, ScoreValue, SignalId, StrategyId, StrategyInput};

/// 策略代码 = "多个信号 → 综合打分"。
///
/// 与信号代码对称，但数据提取接口固定为"读已计算好的信号数值"（而非原始数据）：
/// ① 数据提取接口：`required_signals()` 声明依赖哪些信号。
/// ② 处理逻辑：`compute()` 组合信号打分（起步阶段为规则表达式，后续演进为 ML 推理）。
/// ③ 输出接口由调度器决定，不属于本 trait。
pub trait StrategyCode: Send + Sync {
    fn strategy_id(&self) -> StrategyId;

    fn required_signals(&self) -> Vec<SignalId>;

    fn compute(&self, input: &StrategyInput) -> Result<ScoreValue>;
}
