//! 契约 smoke test：读取共享 fixture，跑参考实现，断言产出与 fixture 期望一致。
//! 与 `python/tests/test_contract.py` 读取同一份 fixture，两端产出必须相同。

use std::collections::BTreeMap;

use serde::Deserialize;

use signal_code_spec::{
    DataSource, FieldSpec, FieldType, FieldValue, Result, ScoreValue, SignalCode, SignalId,
    SignalInput, SpecError, StrategyCode, StrategyId, StrategyInput, Timeframe,
};

// ---- fixture 结构（测试专用，非契约类型） ----

#[derive(Deserialize)]
struct Fixture {
    symbol: String,
    timestamp: i64,
    fields: BTreeMap<String, serde_json::Value>,
    expected: Expected,
}

#[derive(Deserialize)]
struct Expected {
    signals: BTreeMap<String, f64>,
    strategy: BTreeMap<String, f64>,
}

fn field_value(v: &serde_json::Value) -> FieldValue {
    match v {
        serde_json::Value::Number(n) => {
            if let Some(i) = n.as_i64() {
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

fn to_signal_input(f: &Fixture) -> SignalInput {
    let fields = f
        .fields
        .iter()
        .map(|(k, v)| (k.clone(), field_value(v)))
        .collect();
    SignalInput {
        symbol: f.symbol.clone(),
        timestamp: f.timestamp,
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
            FieldSpec {
                name: "close".to_string(),
                source: DataSource::Hlib,
                dtype: FieldType::F64,
                timeframe: Timeframe::Daily,
                required: true,
            },
            FieldSpec {
                name: "prev_close".to_string(),
                source: DataSource::Hlib,
                dtype: FieldType::F64,
                timeframe: Timeframe::Daily,
                required: true,
            },
        ]
    }

    fn compute(&self, input: &SignalInput) -> Result<ScoreValue> {
        let close = input.get_f64("close")?;
        let prev = input.get_f64("prev_close")?;
        Ok(ScoreValue {
            score: (close - prev) / prev,
            meta: BTreeMap::new(),
        })
    }
}

struct TurnoverNormSignal;

impl SignalCode for TurnoverNormSignal {
    fn signal_id(&self) -> SignalId {
        SignalId("turnover_norm".to_string())
    }

    fn required_fields(&self) -> Vec<FieldSpec> {
        vec![FieldSpec {
            name: "turnover_rate".to_string(),
            source: DataSource::Tushare,
            dtype: FieldType::F64,
            timeframe: Timeframe::Daily,
            required: true,
        }]
    }

    fn compute(&self, input: &SignalInput) -> Result<ScoreValue> {
        Ok(ScoreValue {
            score: input.get_f64("turnover_rate")? / 100.0,
            meta: BTreeMap::new(),
        })
    }
}

struct FirstBoardStrategy;

impl StrategyCode for FirstBoardStrategy {
    fn strategy_id(&self) -> StrategyId {
        StrategyId("first_board".to_string())
    }

    fn required_signals(&self) -> Vec<SignalId> {
        vec![
            SignalId("pct_change".to_string()),
            SignalId("turnover_norm".to_string()),
        ]
    }

    fn compute(&self, input: &StrategyInput) -> Result<ScoreValue> {
        let pct = input
            .signals
            .get(&SignalId("pct_change".to_string()))
            .ok_or_else(|| SpecError::MissingSignal("pct_change".to_string()))?;
        let turnover = input
            .signals
            .get(&SignalId("turnover_norm".to_string()))
            .ok_or_else(|| SpecError::MissingSignal("turnover_norm".to_string()))?;
        Ok(ScoreValue {
            score: 0.6 * pct.score + 0.4 * turnover.score,
            meta: BTreeMap::new(),
        })
    }
}

fn assert_close(actual: f64, expected: f64) {
    assert!(
        (actual - expected).abs() < 1e-9,
        "expected {expected}, got {actual}"
    );
}

#[test]
fn contract_smoke_matches_fixture() {
    let raw = include_str!(concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../tests/fixtures/smoke.json"
    ));
    let fx: Fixture = serde_json::from_str(raw).expect("parse fixture");
    let input = to_signal_input(&fx);

    let pct = PctChangeSignal.compute(&input).expect("pct_change");
    let turnover = TurnoverNormSignal.compute(&input).expect("turnover_norm");
    assert_close(pct.score, fx.expected.signals["pct_change"]);
    assert_close(turnover.score, fx.expected.signals["turnover_norm"]);

    let mut signals = BTreeMap::new();
    signals.insert(SignalId("pct_change".to_string()), pct);
    signals.insert(SignalId("turnover_norm".to_string()), turnover);
    let sinput = StrategyInput {
        symbol: fx.symbol.clone(),
        timestamp: fx.timestamp,
        signals,
    };
    let strat = FirstBoardStrategy.compute(&sinput).expect("first_board");
    assert_close(strat.score, fx.expected.strategy["first_board"]);
}
