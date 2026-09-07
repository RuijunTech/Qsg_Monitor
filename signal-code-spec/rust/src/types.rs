//! 跨语言共享的类型定义（Rust 端）。
//!
//! 与 `python/signal_code_spec/types.py` 一一对应，两端必须保持一致。

use std::collections::BTreeMap;
use std::fmt;

/// 契约版本。Rust 与 Python 两端必须一致，变更需同步 bump。
pub const CONTRACT_VERSION: &str = "0.1.0";

/// 标的代码，如 `"600000.SH"`。
pub type Symbol = String;

/// 毫秒级 epoch 时间戳。
pub type TimestampMs = i64;

/// 信号唯一标识。
#[derive(Debug, Clone, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub struct SignalId(pub String);

/// 策略唯一标识。
#[derive(Debug, Clone, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub struct StrategyId(pub String);

/// 字段数据类型。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum FieldType {
    F64,
    I64,
    Bool,
    Str,
}

/// 数据时间粒度。
///
/// `Minute` 的粒度（1m/5m/15m 等）暂不建模；待有信号需要时 bump 版本并补充字段。
/// Python 端对应扁平枚举 `Timeframe::MINUTE`。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Timeframe {
    Tick,
    Minute,
    Daily,
    Weekly,
}

/// 原始数据来源。策略输入是"信号值"，不使用本枚举（见 `StrategyCode::required_signals`）。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DataSource {
    /// hlib_rs 行情类数据
    Hlib,
    /// Tushare 数据源
    Tushare,
    /// DataYes 数据源
    DataYes,
    /// Level2 数据源
    Level2,
}

/// 跨语言字段值。
#[derive(Debug, Clone, PartialEq)]
pub enum FieldValue {
    F64(f64),
    I64(i64),
    Bool(bool),
    Str(String),
    Null,
}

impl FieldValue {
    /// 值类型名（用于错误信息）。
    pub fn type_name(&self) -> &'static str {
        match self {
            FieldValue::F64(_) => "f64",
            FieldValue::I64(_) => "i64",
            FieldValue::Bool(_) => "bool",
            FieldValue::Str(_) => "str",
            FieldValue::Null => "null",
        }
    }

    /// 转为 f64（i64 可无损提升，其余返回 None）。
    pub fn as_f64(&self) -> Option<f64> {
        match self {
            FieldValue::F64(x) => Some(*x),
            FieldValue::I64(x) => Some(*x as f64),
            _ => None,
        }
    }

    /// 转为 i64（仅 i64 可转）。
    pub fn as_i64(&self) -> Option<i64> {
        match self {
            FieldValue::I64(x) => Some(*x),
            _ => None,
        }
    }
}

/// 信号代码"数据提取接口"声明的单个字段需求。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct FieldSpec {
    pub name: String,
    pub source: DataSource,
    pub dtype: FieldType,
    pub timeframe: Timeframe,
    pub required: bool,
}

/// 打分结果。`score` 为有限 f64（越大越强），`meta` 为可选附加信息。
///
/// 请通过 `ScoreValue::new` 构造，直接赋值字段会绕过有限性校验。
#[derive(Debug, Clone, PartialEq, Default)]
pub struct ScoreValue {
    pub score: f64,
    pub meta: BTreeMap<String, String>,
}

impl ScoreValue {
    /// 构造打分结果；`score` 必须是有限值（禁止 NaN / ±Inf），否则返回 `SpecError::ScoreOutOfRange`。
    pub fn new(score: f64) -> Result<Self> {
        if score.is_finite() {
            Ok(ScoreValue {
                score,
                meta: BTreeMap::new(),
            })
        } else {
            Err(SpecError::ScoreOutOfRange {
                id: "score".into(),
                score,
            })
        }
    }
}

/// 信号代码的输入：某标的某时刻的原始数据快照 + 可选历史窗口。
#[derive(Debug, Clone, Default)]
pub struct SignalInput {
    pub symbol: Symbol,
    pub timestamp: TimestampMs,
    /// 当前快照：字段名 -> 字段值。
    pub fields: BTreeMap<String, FieldValue>,
    /// 历史窗口：字段名 -> 按时间升序的历史值（含或不含当前值由调度器约定）。
    pub history: BTreeMap<String, Vec<FieldValue>>,
}

impl SignalInput {
    pub fn get_f64(&self, name: &str) -> Result<f64> {
        match self.fields.get(name) {
            None => Err(SpecError::MissingField(name.to_string())),
            Some(v) => v.as_f64().ok_or_else(|| SpecError::TypeMismatch {
                field: name.to_string(),
                expected: "f64",
                got: v.type_name(),
            }),
        }
    }

    pub fn get_i64(&self, name: &str) -> Result<i64> {
        match self.fields.get(name) {
            None => Err(SpecError::MissingField(name.to_string())),
            Some(v) => v.as_i64().ok_or_else(|| SpecError::TypeMismatch {
                field: name.to_string(),
                expected: "i64",
                got: v.type_name(),
            }),
        }
    }
}

/// 策略代码的输入：某标的某时刻的已计算信号打分。
#[derive(Debug, Clone, Default)]
pub struct StrategyInput {
    pub symbol: Symbol,
    pub timestamp: TimestampMs,
    pub signals: BTreeMap<SignalId, ScoreValue>,
}

/// 契约错误。
#[derive(Debug, Clone, PartialEq)]
pub enum SpecError {
    MissingField(String),
    MissingSignal(String),
    TypeMismatch {
        field: String,
        expected: &'static str,
        got: &'static str,
    },
    Expression(String),
    ScoreOutOfRange {
        id: String,
        score: f64,
    },
}

impl fmt::Display for SpecError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            SpecError::MissingField(n) => write!(f, "missing required field `{n}`"),
            SpecError::MissingSignal(n) => write!(f, "missing required signal `{n}`"),
            SpecError::TypeMismatch {
                field,
                expected,
                got,
            } => write!(f, "type mismatch for field `{field}`: expected {expected}, got {got}"),
            SpecError::Expression(e) => write!(f, "expression error: {e}"),
            SpecError::ScoreOutOfRange { id, score } => {
                write!(f, "score out of range for `{id}`: {score}")
            }
        }
    }
}

impl std::error::Error for SpecError {}

pub type Result<T> = std::result::Result<T, SpecError>;
