//! 契约 smoke test：读取共享 fixture，跑参考实现，断言产出与 fixture 期望一致。
//! 与 `python/tests/test_contract.py` 读取同一份 fixture，两端产出必须相同。

use std::collections::BTreeMap;

use serde::Deserialize;

use signal_code_spec::{
    CONTRACT_VERSION, DataSource, FieldSpec, FieldType, FieldValue, Result, ScoreValue, SignalCode,
    SignalId, SignalInput, SpecError, StrategyCode, StrategyId, StrategyInput, Timeframe,
};

// ---- fixture 结构（测试专用，非契约类型） ----

#[derive(Deserialize)]
struct Fixture {
    contract_version: String,
    symbol: String,
    timestamp: i64,
    fields: BTreeMap<String, serde_json::Value>,
    expected: Expected,
    signals_metadata: BTreeMap<String, SignalMeta>,
    strategies_metadata: BTreeMap<String, StrategyMeta>,
    error_cases: Vec<ErrorCase>,
}

#[derive(Deserialize)]
struct Expected {
    signals: BTreeMap<String, f64>,
    strategy: BTreeMap<String, f64>,
}

#[derive(Deserialize)]
struct SignalMeta {
    signal_id: String,
    required_fields: Vec<FieldSpecMeta>,
}

#[derive(Deserialize)]
struct FieldSpecMeta {
    name: String,
    source: String,
    dtype: String,
    timeframe: String,
    required: bool,
}

#[derive(Deserialize)]
struct StrategyMeta {
    strategy_id: String,
    required_signals: Vec<String>,
}

#[derive(Deserialize)]
struct ErrorCase {
    id: String,
    fields: BTreeMap<String, serde_json::Value>,
    expected_error: String,
}

fn field_value(v: &serde_json::Value) -> FieldValue {
    match v {
        serde_json::Value::Number(n) => {
            // Use serde_json's own type info instead of string serialization,
            // because ryu may render 11.0 without a decimal point.
            if n.is_f64() {
                FieldValue::F64(n.as_f64().expect("number"))
            } else if let Some(i) = n.as_i64() {
                FieldValue::I64(i)
            } else {
                FieldValue::F64(n.as_f64().expect("number"))
            }
        }
        serde_json::Value::Bool(b) => FieldValue::Bool(*b),
        serde_json::Value::String(s) => FieldValue::Str(s.clone()),
        _ => FieldValue::Null,
    }
}

fn to_signal_input(
    symbol: &str,
    timestamp: i64,
    raw: &BTreeMap<String, serde_json::Value>,
) -> SignalInput {
    let fields = raw.iter().map(|(k, v)| (k.clone(), field_value(v))).collect();
    SignalInput {
        symbol: symbol.to_string(),
        timestamp,
        fields,
        history: BTreeMap::new(),
    }
}

// ---- 参考实现（同时作为两端一致性的金标准） ----

struct PctChangeSignal;

impl SignalCode for PctChangeSignal {
    fn signal_id(&self) -> SignalId {
        SignalId("pct_change".to_string())
    }
    fn required_fields(&self) -> Vec<FieldSpec> {
        vec![
            FieldSpec { name: "close".to_string(), source: DataSource::Hlib, dtype: FieldType::F64, timeframe: Timeframe::Daily, required: true },
            FieldSpec { name: "prev_close".to_string(), source: DataSource::Hlib, dtype: FieldType::F64, timeframe: Timeframe::Daily, required: true },
        ]
    }
    fn compute(&self, input: &SignalInput) -> Result<ScoreValue> {
        let close = input.get_f64("close")?;
        let prev = input.get_f64("prev_close")?;
        ScoreValue::new((close - prev) / prev)
    }
}

struct TurnoverNormSignal;

impl SignalCode for TurnoverNormSignal {
    fn signal_id(&self) -> SignalId {
        SignalId("turnover_norm".to_string())
    }
    fn required_fields(&self) -> Vec<FieldSpec> {
        vec![FieldSpec { name: "turnover_rate".to_string(), source: DataSource::Tushare, dtype: FieldType::F64, timeframe: Timeframe::Daily, required: true }]
    }
    fn compute(&self, input: &SignalInput) -> Result<ScoreValue> {
        ScoreValue::new(input.get_f64("turnover_rate")? / 100.0)
    }
}

struct FirstBoardStrategy;

impl StrategyCode for FirstBoardStrategy {
    fn strategy_id(&self) -> StrategyId {
        StrategyId("first_board".to_string())
    }
    fn required_signals(&self) -> Vec<SignalId> {
        vec![SignalId("pct_change".to_string()), SignalId("turnover_norm".to_string())]
    }
    fn compute(&self, input: &StrategyInput) -> Result<ScoreValue> {
        let pct = input.signals.get(&SignalId("pct_change".to_string()))
            .ok_or_else(|| SpecError::MissingSignal("pct_change".to_string()))?;
        let turnover = input.signals.get(&SignalId("turnover_norm".to_string()))
            .ok_or_else(|| SpecError::MissingSignal("turnover_norm".to_string()))?;
        ScoreValue::new(0.6 * pct.score + 0.4 * turnover.score)
    }
}

fn assert_close(actual: f64, expected: f64) {
    assert!((actual - expected).abs() < 1e-9, "expected {expected}, got {actual}");
}

// helpers: map fixture strings to enum variants

fn timeframe_from_str(s: &str) -> Timeframe {
    match s { "tick" => Timeframe::Tick, "minute" => Timeframe::Minute, "daily" => Timeframe::Daily, "weekly" => Timeframe::Weekly, o => panic!("unknown timeframe: {o}") }
}
fn dtype_from_str(s: &str) -> FieldType {
    match s { "f64" => FieldType::F64, "i64" => FieldType::I64, "bool" => FieldType::Bool, "str" => FieldType::Str, o => panic!("unknown dtype: {o}") }
}
fn source_from_str(s: &str) -> DataSource {
    match s { "hlib" => DataSource::Hlib, "tushare" => DataSource::Tushare, "datayes" => DataSource::DataYes, "level2" => DataSource::Level2, o => panic!("unknown source: {o}") }
}

// ---- tests ----

/// C1+C2+C3: 数据处理、接口、metadata、error_cases 全覆盖
#[test]
fn contract_version_matches_fixture() {
    let raw = include_str!(concat!(env!("CARGO_MANIFEST_DIR"), "/../tests/fixtures/smoke.json"));
    let fx: Fixture = serde_json::from_str(raw).expect("parse fixture");
    assert_eq!(CONTRACT_VERSION, fx.contract_version);
}

#[test]
fn contract_smoke_matches_fixture() {
    let raw = include_str!(concat!(env!("CARGO_MANIFEST_DIR"), "/../tests/fixtures/smoke.json"));
    let fx: Fixture = serde_json::from_str(raw).expect("parse fixture");
    let input = to_signal_input(&fx.symbol, fx.timestamp, &fx.fields);

    let pct = PctChangeSignal.compute(&input).expect("pct_change");
    let turnover = TurnoverNormSignal.compute(&input).expect("turnover_norm");
    assert_close(pct.score, fx.expected.signals["pct_change"]);
    assert_close(turnover.score, fx.expected.signals["turnover_norm"]);

    let mut signals = BTreeMap::new();
    signals.insert(SignalId("pct_change".to_string()), pct);
    signals.insert(SignalId("turnover_norm".to_string()), turnover);
    let sinput = StrategyInput { symbol: fx.symbol.clone(), timestamp: fx.timestamp, signals };
    let strat = FirstBoardStrategy.compute(&sinput).expect("first_board");
    assert_close(strat.score, fx.expected.strategy["first_board"]);
}

#[test]
fn metadata_required_fields_match_impl() {
    let raw = include_str!(concat!(env!("CARGO_MANIFEST_DIR"), "/../tests/fixtures/smoke.json"));
    let fx: Fixture = serde_json::from_str(raw).expect("parse fixture");

    // pct_change
    let pct_meta = &fx.signals_metadata["pct_change"];
    assert_eq!(pct_meta.signal_id, PctChangeSignal.signal_id().0);
    let pct_fields = PctChangeSignal.required_fields();
    assert_eq!(pct_fields.len(), pct_meta.required_fields.len());
    for (actual, meta) in pct_fields.iter().zip(pct_meta.required_fields.iter()) {
        assert_eq!(actual.name, meta.name);
        assert_eq!(actual.dtype, dtype_from_str(&meta.dtype));
        assert_eq!(actual.timeframe, timeframe_from_str(&meta.timeframe));
        assert_eq!(actual.source, source_from_str(&meta.source));
        assert_eq!(actual.required, meta.required);
    }

    // turnover_norm
    let tn_meta = &fx.signals_metadata["turnover_norm"];
    assert_eq!(tn_meta.signal_id, TurnoverNormSignal.signal_id().0);
    let tn_fields = TurnoverNormSignal.required_fields();
    assert_eq!(tn_fields.len(), tn_meta.required_fields.len());
    for (actual, meta) in tn_fields.iter().zip(tn_meta.required_fields.iter()) {
        assert_eq!(actual.name, meta.name);
        assert_eq!(actual.dtype, dtype_from_str(&meta.dtype));
        assert_eq!(actual.timeframe, timeframe_from_str(&meta.timeframe));
        assert_eq!(actual.source, source_from_str(&meta.source));
        assert_eq!(actual.required, meta.required);
    }

    // first_board strategy
    let fb_meta = &fx.strategies_metadata["first_board"];
    assert_eq!(fb_meta.strategy_id, FirstBoardStrategy.strategy_id().0);
    let fb_sigs: Vec<String> = FirstBoardStrategy.required_signals().into_iter().map(|s| s.0).collect();
    assert_eq!(fb_sigs, fb_meta.required_signals);
}

#[test]
fn error_cases_trigger_correct_errors() {
    let raw = include_str!(concat!(env!("CARGO_MANIFEST_DIR"), "/../tests/fixtures/smoke.json"));
    let fx: Fixture = serde_json::from_str(raw).expect("parse fixture");

    for case in &fx.error_cases {
        let input = to_signal_input(&fx.symbol, fx.timestamp, &case.fields);
        let result = PctChangeSignal.compute(&input);
        assert!(result.is_err(), "case {} should fail", case.id);
        match case.expected_error.as_str() {
            "missing_field" => assert!(matches!(result.unwrap_err(), SpecError::MissingField(_)), "case {}", case.id),
            "type_mismatch" => assert!(matches!(result.unwrap_err(), SpecError::TypeMismatch { .. }), "case {}", case.id),
            other => panic!("unknown expected_error: {other}"),
        }
    }
}

#[test]
fn score_value_rejects_non_finite() {
    assert!(ScoreValue::new(f64::NAN).is_err(), "NaN should be rejected");
    assert!(ScoreValue::new(f64::INFINITY).is_err(), "INFINITY should be rejected");
    assert!(ScoreValue::new(f64::NEG_INFINITY).is_err(), "NEG_INFINITY should be rejected");
    assert!(ScoreValue::new(0.0).is_ok(), "0.0 should be accepted");
    assert!(ScoreValue::new(-1.5).is_ok(), "-1.5 should be accepted");
}
