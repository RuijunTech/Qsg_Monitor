//! 信号代码三段式接口。

use crate::types::{FieldSpec, Result, ScoreValue, SignalId, SignalInput};

/// 信号代码 = "原始数据 → 单项打分"。
///
/// 三段式：
/// ① 数据提取接口：`required_fields()` 声明需要哪些原始字段，不关心数据从哪来。
/// ② 处理逻辑：`compute()` 按声明字段计算打分，不关心数据来源。
/// ③ 输出接口由调度器根据场景决定（实时 → 共享内存 / 回放 → 本地硬盘），不属于本 trait。
///
/// 同一实现可被调度器用于实时计算与历史回放，调用方式完全一致。
pub trait SignalCode: Send + Sync {
    fn signal_id(&self) -> SignalId;

    fn required_fields(&self) -> Vec<FieldSpec>;

    fn compute(&self, input: &SignalInput) -> Result<ScoreValue>;
}
