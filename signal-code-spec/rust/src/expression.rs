//! 表达式形式：起步阶段的轻量级表达方式。
//!
//! 信号与策略都可用"表达式"表达（简单场景停留在此层，复杂场景才写三段式代码）。
//! 具体表达式引擎（evalexpr / rhai 等）留待实施阶段技术选型，这里只定义接口与数据模型。

use std::collections::BTreeMap;

use crate::types::{Result, ScoreValue, SignalId, SpecError, StrategyId, StrategyInput};

/// 表达式引擎接口：在给定变量绑定下求值表达式，返回数值结果。
///
/// 要求 Send + Sync：引擎可能被 Arc<dyn ExpressionEngine> 共享并用于并发调度。
pub trait ExpressionEngine: Send + Sync {
    fn eval(&self, expr: &str, vars: &BTreeMap<String, f64>) -> Result<f64>;
}

/// 表达式策略：把"多个信号 → 综合打分"写成一条表达式文本。
#[derive(Debug, Clone)]
pub struct ExpressionStrategy {
    pub strategy_id: StrategyId,
    /// 表达式文本，如 `"0.6 * pct + 0.4 * turnover"`。
    pub expr: String,
    /// 表达式变量名 -> 信号 id。
    pub var_map: BTreeMap<String, SignalId>,
}

impl ExpressionStrategy {
    /// 从策略输入中取出依赖信号打分，交给引擎求值。
    pub fn evaluate<E: ExpressionEngine + ?Sized>(&self, engine: &E, input: &StrategyInput) -> Result<ScoreValue> {
        let mut vars = BTreeMap::new();
        for (var, sig) in &self.var_map {
            let score = input
                .signals
                .get(sig)
                .ok_or_else(|| SpecError::MissingSignal(sig.0.clone()))?;
            vars.insert(var.clone(), score.score);
        }
        let score = engine.eval(&self.expr, &vars)?;
        Ok(ScoreValue {
            score,
            meta: BTreeMap::new(),
        })
    }
}

/// 表达式信号：简单场景的规则表达式，如 `"close / prev_close - 1 >= 0.08"`。
///
/// 表达式信号也须能被统一调度（喂数据 → 求值 → 取结果），只是处理逻辑以表达式文本表示。
#[derive(Debug, Clone)]
pub struct ExpressionSignal {
    pub signal_id: SignalId,
    pub expr: String,
    /// 表达式变量名 -> 字段名。
    pub var_map: BTreeMap<String, String>,
}
