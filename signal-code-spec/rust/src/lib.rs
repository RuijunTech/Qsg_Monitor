//! Qsg_Monitor 信号代码 / 策略代码三段式接口契约（Rust 绑定）。
//!
//! 本 crate 只定义接口与共享类型，不包含任何具体信号/策略实现，也不依赖第三方库。
//! 契约说明见仓库根 `signal-code-spec/README.md`。

pub mod expression;
pub mod signal;
pub mod strategy;
pub mod types;

pub use expression::{ExpressionEngine, ExpressionSignal, ExpressionStrategy};
pub use signal::SignalCode;
pub use strategy::StrategyCode;
pub use types::{
    DataSource, FieldSpec, FieldType, FieldValue, Result, ScoreValue, SignalId, SignalInput,
    SpecError, StrategyId, StrategyInput, Symbol, Timeframe, TimestampMs, CONTRACT_VERSION,
};
