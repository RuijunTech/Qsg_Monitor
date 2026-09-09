# 实时行情接入 + 三条件识别 + 展示 实现计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在 Qsg_Monitor 接入实时行情（开发期回放 `/srv/quote` 落库、生产期消费 51567 JSON 流），识别涨幅>8%/开盘封板/连板三类标的并在前端实时展示。

**Architecture:** 新增 `service/app/quote/` 包，定义统一 `QuoteSource` 异步接口（CSV 回放 + 实时 JSON 两实现），`QuoteConditionEngine` 做三条件识别（纯逻辑 + per-symbol 跨日状态），命中产出 `QuoteAlert` 复用现有 `RecordBus`→SSE→前端链路。连板判定依赖 Tushare `limit_list_d` 昨日涨停集合。

**Tech Stack:** Python 3.11 / FastAPI / Pydantic v2 / sse-starlette / pytest + pytest-asyncio；前端 Next.js/React/TypeScript。

**Spec:** `docs/superpowers/specs/2026-09-09-realtime-quote-display-design.md`

## Global Constraints

- Python `>=3.11`；测试用 `pytest` + `pytest-asyncio`，从 `service/` 目录运行 `python -m pytest`。
- 不可变优先，函数 <50 行，文件 <400 行，错误显式处理，无硬编码密钥。
- 阈值等常量集中定义：`PCT_CHANGE_THRESHOLD = 0.08`。
- 股票代码归一规则：`6xxxxx→.SH`、`0/3xxxxx→.SZ`、`8/4xxxxx→.BJ`。
- tick CSV 列序（57 列）以 `service/tests/fixtures/quote_ticks_sample.csv` 表头为准；关键列：`code,time,price,acc_volume,acc_turover,match_item,pre_close,open,high,low,upper_limit,lower_limit,...,send_idx,recv_idx,local_time`。
- fixture `service/tests/fixtures/quote_ticks_sample.csv` 已存在（真实 20260909 裁剪，含各条件命中样本），不要重新生成。
- 提交遵循 conventional commits；不加 Co-Authored-By。

---

### Task 1: 数据模型 QuoteTick / QuoteAlert / AlertKind

**Files:**
- Create: `service/app/quote/__init__.py`
- Create: `service/app/quote/models.py`
- Test: `service/tests/test_quote_models.py`

**Interfaces:**
- Produces:
  - `AlertKind`（`str, Enum`）：`PCT_CHANGE="pct_change_8"`、`OPEN_BOARD="open_board"`、`CONSECUTIVE="consecutive_board"`
  - `QuoteTick`（Pydantic BaseModel）字段：`code: str`、`time: str`、`price: float`、`pre_close: float`、`open: float`、`high: float`、`low: float`、`upper_limit: float`、`lower_limit: float`、`recv_idx: int`
  - `QuoteAlert`（Pydantic BaseModel）字段：`code: str`、`kind: AlertKind`、`price: float`、`pct: float`、`limit_times: int = 0`、`time: str`

- [ ] **Step 1: Write the failing test**

```python
# service/tests/test_quote_models.py
from app.quote.models import QuoteTick, QuoteAlert, AlertKind


def test_quote_tick_construction():
    tick = QuoteTick(
        code="000523", time="10:47:03.000", price=4.36, pre_close=3.96,
        open=4.36, high=4.36, low=4.30, upper_limit=4.36, lower_limit=3.17,
        recv_idx=1,
    )
    assert tick.code == "000523"
    assert tick.price == 4.36


def test_quote_alert_defaults_limit_times_zero():
    alert = QuoteAlert(
        code="000523", kind=AlertKind.PCT_CHANGE, price=4.36, pct=0.101, time="10:47:03.000"
    )
    assert alert.limit_times == 0
    assert alert.kind == AlertKind.PCT_CHANGE
    assert alert.kind.value == "pct_change_8"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd service && python -m pytest tests/test_quote_models.py -v`
Expected: FAIL（`ModuleNotFoundError: app.quote.models`）

- [ ] **Step 3: Write minimal implementation**

```python
# service/app/quote/__init__.py
```

```python
# service/app/quote/models.py
"""行情领域模型：QuoteTick（快照）、QuoteAlert（命中提示）、AlertKind。"""

from enum import Enum

from pydantic import BaseModel


class AlertKind(str, Enum):
    PCT_CHANGE = "pct_change_8"
    OPEN_BOARD = "open_board"
    CONSECUTIVE = "consecutive_board"


class QuoteTick(BaseModel):
    code: str
    time: str
    price: float
    pre_close: float
    open: float
    high: float
    low: float
    upper_limit: float
    lower_limit: float
    recv_idx: int


class QuoteAlert(BaseModel):
    code: str
    kind: AlertKind
    price: float
    pct: float
    limit_times: int = 0
    time: str
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd service && python -m pytest tests/test_quote_models.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add service/app/quote/__init__.py service/app/quote/models.py service/tests/test_quote_models.py
git commit -m "feat(quote): add QuoteTick/QuoteAlert/AlertKind models"
```

---

### Task 2: 股票代码归一 code→ts_code

**Files:**
- Create: `service/app/quote/codes.py`
- Test: `service/tests/test_quote_codes.py`

**Interfaces:**
- Produces: `to_ts_code(code: str) -> str`（6 位纯代码 → 带交易所后缀）

- [ ] **Step 1: Write the failing test**

```python
# service/tests/test_quote_codes.py
import pytest
from app.quote.codes import to_ts_code


@pytest.mark.parametrize("code,expected", [
    ("600000", "600000.SH"),
    ("603895", "603895.SH"),
    ("000001", "000001.SZ"),
    ("300750", "300750.SZ"),
    ("002594", "002594.SZ"),
    ("830799", "830799.BJ"),
    ("430047", "430047.BJ"),
])
def test_to_ts_code(code, expected):
    assert to_ts_code(code) == expected


def test_to_ts_code_rejects_bad_length():
    with pytest.raises(ValueError):
        to_ts_code("60000")
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd service && python -m pytest tests/test_quote_codes.py -v`
Expected: FAIL（`ModuleNotFoundError`）

- [ ] **Step 3: Write minimal implementation**

```python
# service/app/quote/codes.py
"""股票代码归一：交易所落库用 6 位纯代码，Tushare 用带后缀 ts_code。"""


def to_ts_code(code: str) -> str:
    """6 位纯代码 → ts_code。6→.SH，0/3→.SZ，8/4→.BJ。"""
    if len(code) != 6 or not code.isdigit():
        raise ValueError(f"非法证券代码: {code!r}")
    head = code[0]
    if head == "6":
        return f"{code}.SH"
    if head in ("0", "3"):
        return f"{code}.SZ"
    if head in ("8", "4"):
        return f"{code}.BJ"
    raise ValueError(f"无法判定交易所: {code!r}")
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd service && python -m pytest tests/test_quote_codes.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add service/app/quote/codes.py service/tests/test_quote_codes.py
git commit -m "feat(quote): add code->ts_code normalization"
```

---

### Task 3: 三条件识别引擎 QuoteConditionEngine

**Files:**
- Create: `service/app/quote/conditions.py`
- Test: `service/tests/test_quote_conditions.py`

**Interfaces:**
- Consumes: `QuoteTick`、`QuoteAlert`、`AlertKind`（Task 1）
- Produces:
  - `PCT_CHANGE_THRESHOLD = 0.08`
  - `QuoteConditionEngine(prev_limit_up: dict[str, int] | None = None)`：构造参数是「昨日涨停集合」映射 `ts_code -> limit_times`（连板天数），来自 Task 5；缺省空 dict（连板不命中）。
  - `engine.evaluate(tick: QuoteTick) -> list[QuoteAlert]`：返回本 tick 触发的**新**命中（已报过的条件不再返回）。
  - `engine.reset() -> None`：清空当日 per-symbol 状态。
- 注意：连板判定用 `to_ts_code(tick.code)` 去查 `prev_limit_up`。

- [ ] **Step 1: Write the failing test**

```python
# service/tests/test_quote_conditions.py
from app.quote.conditions import QuoteConditionEngine, PCT_CHANGE_THRESHOLD
from app.quote.models import QuoteTick, AlertKind


def _tick(**kw):
    base = dict(code="000523", time="10:00:00.000", price=4.36, pre_close=3.96,
               open=4.36, high=4.36, low=4.30, upper_limit=4.36,
               lower_limit=3.17, recv_idx=1)
    base.update(kw)
    return QuoteTick(**base)


def test_pct_change_hit_above_8pct():
    engine = QuoteConditionEngine()
    alerts = engine.evaluate(_tick(code="000019", price=8.46, pre_close=7.69,
                                   open=7.50, upper_limit=8.46))
    kinds = {a.kind for a in alerts}
    assert AlertKind.PCT_CHANGE in kinds


def test_pct_change_near_miss_not_hit():
    engine = QuoteConditionEngine()
    # 5.5% < 8%
    alerts = engine.evaluate(_tick(code="000338", price=28.08, pre_close=26.61,
                                   open=27.00, upper_limit=29.27))
    assert all(a.kind != AlertKind.PCT_CHANGE for a in alerts)


def test_open_board_hit_when_open_ge_uplimit():
    engine = QuoteConditionEngine()
    alerts = engine.evaluate(_tick(code="000912", price=5.20, pre_close=4.73,
                                   open=5.20, upper_limit=5.20))
    assert AlertKind.OPEN_BOARD in {a.kind for a in alerts}


def test_condition_reported_once_per_day():
    engine = QuoteConditionEngine()
    t = _tick(code="000019", price=8.46, pre_close=7.69, open=7.50, upper_limit=8.46)
    first = engine.evaluate(t)
    second = engine.evaluate(t)
    assert AlertKind.PCT_CHANGE in {a.kind for a in first}
    assert all(a.kind != AlertKind.PCT_CHANGE for a in second)


def test_consecutive_board_hit_uses_prev_limit_up():
    # 000019 昨日涨停 1 板；今日 price>=upper_limit → 触板 → 二板
    engine = QuoteConditionEngine(prev_limit_up={"000019.SZ": 1})
    alerts = engine.evaluate(_tick(code="000019", price=8.46, pre_close=7.69,
                                   open=7.50, upper_limit=8.46))
    consec = [a for a in alerts if a.kind == AlertKind.CONSECUTIVE]
    assert consec and consec[0].limit_times == 2


def test_consecutive_not_hit_without_prev_limit():
    engine = QuoteConditionEngine(prev_limit_up={})
    alerts = engine.evaluate(_tick(code="000019", price=8.46, pre_close=7.69,
                                   open=7.50, upper_limit=8.46))
    assert all(a.kind != AlertKind.CONSECUTIVE for a in alerts)


def test_reset_clears_state():
    engine = QuoteConditionEngine()
    t = _tick(code="000019", price=8.46, pre_close=7.69, open=7.50, upper_limit=8.46)
    engine.evaluate(t)
    engine.reset()
    again = engine.evaluate(t)
    assert AlertKind.PCT_CHANGE in {a.kind for a in again}


def test_threshold_constant():
    assert PCT_CHANGE_THRESHOLD == 0.08
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd service && python -m pytest tests/test_quote_conditions.py -v`
Expected: FAIL（`ModuleNotFoundError`）

- [ ] **Step 3: Write minimal implementation**

```python
# service/app/quote/conditions.py
"""三条件识别引擎：涨幅>8% / 开盘封板 / 连板。纯逻辑 + per-symbol 跨日状态。

去重：每只股票每种条件当日只报首次命中。reset() 日初清空。
"""

from .codes import to_ts_code
from .models import AlertKind, QuoteAlert, QuoteTick

PCT_CHANGE_THRESHOLD = 0.08


class QuoteConditionEngine:
    def __init__(self, prev_limit_up: dict[str, int] | None = None):
        self._prev_limit_up = prev_limit_up or {}
        self._reported: dict[str, set[AlertKind]] = {}

    def reset(self) -> None:
        self._reported = {}

    def evaluate(self, tick: QuoteTick) -> list[QuoteAlert]:
        reported = self._reported.setdefault(tick.code, set())
        pct = (tick.price / tick.pre_close - 1) if tick.pre_close > 0 else 0.0
        alerts: list[QuoteAlert] = []

        if AlertKind.PCT_CHANGE not in reported and tick.pre_close > 0 and pct > PCT_CHANGE_THRESHOLD:
            reported.add(AlertKind.PCT_CHANGE)
            alerts.append(QuoteAlert(code=tick.code, kind=AlertKind.PCT_CHANGE,
                                     price=tick.price, pct=pct, time=tick.time))

        if AlertKind.OPEN_BOARD not in reported and tick.open > 0 and tick.upper_limit > 0 and tick.open >= tick.upper_limit:
            reported.add(AlertKind.OPEN_BOARD)
            alerts.append(QuoteAlert(code=tick.code, kind=AlertKind.OPEN_BOARD,
                                     price=tick.price, pct=pct, time=tick.time))

        prev = self._prev_limit_up.get(to_ts_code(tick.code))
        if (AlertKind.CONSECUTIVE not in reported and prev is not None
                and tick.upper_limit > 0 and tick.price >= tick.upper_limit):
            reported.add(AlertKind.CONSECUTIVE)
            alerts.append(QuoteAlert(code=tick.code, kind=AlertKind.CONSECUTIVE,
                                     price=tick.price, pct=pct,
                                     limit_times=prev + 1, time=tick.time))

        return alerts
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd service && python -m pytest tests/test_quote_conditions.py -v`
Expected: PASS（8 passed）

- [ ] **Step 5: Commit**

```bash
git add service/app/quote/conditions.py service/tests/test_quote_conditions.py
git commit -m "feat(quote): add 3-condition detection engine with per-day dedup"
```

---

### Task 4: QuoteSource 抽象 + CSV 回放源

**Files:**
- Create: `service/app/quote/source.py`
- Create: `service/app/quote/csv_replay.py`
- Test: `service/tests/test_quote_csv_replay.py`

**Interfaces:**
- Consumes: `QuoteTick`（Task 1）
- Produces:
  - `source.py`：`class QuoteSource(ABC)`，抽象方法 `async def stream(self) -> AsyncIterator[QuoteTick]`；模块级 `parse_tick_row(row: dict[str, str]) -> QuoteTick`（把 CSV 一行 dict 转 QuoteTick，只取需要列）。
  - `csv_replay.py`：`class CsvReplayQuoteSource(QuoteSource)`，构造 `(csv_path: str, delay: float = 0.0)`；`stream()` 按文件行序 yield `QuoteTick`，每条间隔 `delay` 秒。

- [ ] **Step 1: Write the failing test**

```python
# service/tests/test_quote_csv_replay.py
from pathlib import Path

import pytest

from app.quote.csv_replay import CsvReplayQuoteSource
from app.quote.source import parse_tick_row
from app.quote.models import QuoteTick

FIXTURE = Path(__file__).parent / "fixtures" / "quote_ticks_sample.csv"


def test_parse_tick_row_maps_columns():
    row = {"code": "000523", "time": "10:47:03.000", "price": "4.3600",
           "pre_close": "3.9600", "open": "4.3600", "high": "4.3600",
           "low": "4.3000", "upper_limit": "4.3600", "lower_limit": "3.1700",
           "recv_idx": "42"}
    tick = parse_tick_row(row)
    assert isinstance(tick, QuoteTick)
    assert tick.code == "000523"
    assert tick.price == 4.36
    assert tick.recv_idx == 42


@pytest.mark.asyncio
async def test_csv_replay_yields_all_rows():
    src = CsvReplayQuoteSource(str(FIXTURE), delay=0.0)
    ticks = [t async for t in src.stream()]
    assert len(ticks) == 15  # fixture 15 数据行
    assert all(isinstance(t, QuoteTick) for t in ticks)
    assert ticks[0].code == "000060"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd service && python -m pytest tests/test_quote_csv_replay.py -v`
Expected: FAIL（`ModuleNotFoundError`）

- [ ] **Step 3: Write minimal implementation**

```python
# service/app/quote/source.py
"""QuoteSource 抽象接口 + CSV 行解析。"""

from abc import ABC, abstractmethod
from typing import AsyncIterator

from .models import QuoteTick


def parse_tick_row(row: dict[str, str]) -> QuoteTick:
    """把 quote_export tick CSV 的一行（dict）转成 QuoteTick，只取所需列。"""
    return QuoteTick(
        code=row["code"],
        time=row["time"],
        price=float(row["price"]),
        pre_close=float(row["pre_close"]),
        open=float(row["open"]),
        high=float(row["high"]),
        low=float(row["low"]),
        upper_limit=float(row["upper_limit"]),
        lower_limit=float(row["lower_limit"]),
        recv_idx=int(row["recv_idx"]),
    )


class QuoteSource(ABC):
    @abstractmethod
    def stream(self) -> AsyncIterator[QuoteTick]:
        """异步产出 QuoteTick。"""
        raise NotImplementedError
```

```python
# service/app/quote/csv_replay.py
"""CSV 回放行情源：读 quote_export 导出的 tick CSV，按行序回放。"""

import asyncio
import csv
from typing import AsyncIterator

from .models import QuoteTick
from .source import QuoteSource, parse_tick_row


class CsvReplayQuoteSource(QuoteSource):
    def __init__(self, csv_path: str, delay: float = 0.0):
        self._csv_path = csv_path
        self._delay = delay

    async def stream(self) -> AsyncIterator[QuoteTick]:
        with open(self._csv_path, newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                yield parse_tick_row(row)
                if self._delay > 0:
                    await asyncio.sleep(self._delay)
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd service && python -m pytest tests/test_quote_csv_replay.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add service/app/quote/source.py service/app/quote/csv_replay.py service/tests/test_quote_csv_replay.py
git commit -m "feat(quote): add QuoteSource abstraction + CSV replay source"
```

---

### Task 5: 昨日涨停集合 provider（Tushare limit_list_d）

**Files:**
- Create: `service/app/quote/prev_limit.py`
- Test: `service/tests/test_quote_prev_limit.py`

**Interfaces:**
- Consumes: 现有 `app.datasources.tushare.query(api, params)`（返回 `list[dict]`）
- Produces:
  - `build_prev_limit_up(rows: list[dict]) -> dict[str, int]`：从 `limit_list_d` 行（含 `ts_code`、`limit`、`limit_times`）过滤 `limit == "U"`，返回 `ts_code -> limit_times`。纯函数，便于单测（不触网）。
  - `load_prev_limit_up(trade_date: str) -> dict[str, int]`：调 `tushare.query("limit_list_d", {"trade_date": trade_date, "limit": "U"})` 再交给 `build_prev_limit_up`；查询异常时返回空 dict 并记录（连板降级为不命中，不阻断主流程）。

- [ ] **Step 1: Write the failing test**

```python
# service/tests/test_quote_prev_limit.py
from app.quote.prev_limit import build_prev_limit_up


def test_build_prev_limit_up_filters_limit_up_only():
    rows = [
        {"ts_code": "000019.SZ", "limit": "U", "limit_times": 1},
        {"ts_code": "600000.SH", "limit": "U", "limit_times": 3},
        {"ts_code": "000002.SZ", "limit": "D", "limit_times": 1},  # 跌停，排除
        {"ts_code": "000003.SZ", "limit": "Z", "limit_times": 0},  # 炸板，排除
    ]
    result = build_prev_limit_up(rows)
    assert result == {"000019.SZ": 1, "600000.SH": 3}


def test_build_prev_limit_up_handles_missing_limit_times():
    rows = [{"ts_code": "000019.SZ", "limit": "U"}]
    result = build_prev_limit_up(rows)
    assert result == {"000019.SZ": 1}  # 缺 limit_times 默认按 1 板
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd service && python -m pytest tests/test_quote_prev_limit.py -v`
Expected: FAIL（`ModuleNotFoundError`）

- [ ] **Step 3: Write minimal implementation**

```python
# service/app/quote/prev_limit.py
"""昨日涨停集合 provider：从 Tushare limit_list_d 提取 ts_code -> 连板天数。

连板判定依赖此集合。查询失败时降级为空 dict（连板不命中），不阻断主流程。
"""

import logging

from ..datasources import tushare

logger = logging.getLogger(__name__)


def build_prev_limit_up(rows: list[dict]) -> dict[str, int]:
    """过滤 limit=='U' 的行，返回 ts_code -> limit_times（缺省 1）。"""
    result: dict[str, int] = {}
    for row in rows:
        if row.get("limit") != "U":
            continue
        ts_code = row.get("ts_code")
        if not ts_code:
            continue
        times = row.get("limit_times")
        result[ts_code] = int(times) if times is not None else 1
    return result


def load_prev_limit_up(trade_date: str) -> dict[str, int]:
    """查昨日涨停股。异常降级为空 dict。trade_date 形如 '20260908'。"""
    try:
        rows = tushare.query("limit_list_d", {"trade_date": trade_date, "limit": "U"})
    except Exception as exc:  # noqa: BLE001
        logger.warning("load_prev_limit_up 失败(%s)，连板降级为不命中: %s", trade_date, exc)
        return {}
    return build_prev_limit_up(rows)
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd service && python -m pytest tests/test_quote_prev_limit.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add service/app/quote/prev_limit.py service/tests/test_quote_prev_limit.py
git commit -m "feat(quote): add prev-day limit-up provider (tushare limit_list_d)"
```

---

### Task 6: 实时 JSON 流源 LiveJsonQuoteSource

**Files:**
- Create: `service/app/quote/live_json.py`
- Test: `service/tests/test_quote_live_json.py`

**Interfaces:**
- Consumes: `QuoteTick`（Task 1）、`QuoteSource`（Task 4）
- Produces:
  - `CATEGORY_PATTERN`（编译好的 `re`，`^\{"type":"(tick|order|index)"`）
  - `parse_tick_line(line: str) -> QuoteTick | None`：先正则取类别；非 tick 返回 None；tick 行 json 解析并映射字段（JSON 字段 `volume/amount/matchItems/preClose/open/high/low/upLimit/downLimit/recvIdx`）。字段缺失/非法返回 None。
  - `class LiveJsonQuoteSource(QuoteSource)`，构造 `(host="127.0.0.1", port=51567)`；`stream()` 连接、按行读、`parse_tick_line` 过滤出 tick。（本任务只要求 `parse_tick_line` 有测试；socket 连接逻辑作为实现细节，不在离线测试范围。）

- [ ] **Step 1: Write the failing test**

```python
# service/tests/test_quote_live_json.py
from app.quote.live_json import parse_tick_line
from app.quote.models import QuoteTick

TICK_LINE = ('{"type":"tick","code":"002745","time":"10:55:45.000","price":11.12,'
             '"volume":17314106,"amount":192522933,"matchItems":16823,"preClose":11.00,'
             '"open":11.05,"high":11.22,"low":11.00,"upLimit":12.10,"downLimit":9.90,'
             '"sendIdx":223413010,"recvIdx":712728}')

ORDER_LINE = ('{"type":"order","code":"002945","time":"11:12:41.390","type":70,'
              '"bsFlag":"","price":14.79,"qty":300,"sendIdx":244550974,"recvIdx":30585245}')


def test_parse_tick_line_returns_quotetick():
    tick = parse_tick_line(TICK_LINE)
    assert isinstance(tick, QuoteTick)
    assert tick.code == "002745"
    assert tick.upper_limit == 12.10
    assert tick.pre_close == 11.00
    assert tick.recv_idx == 712728


def test_parse_tick_line_ignores_order_lines():
    # order 行有两个 type 键，绝不能被当成 tick
    assert parse_tick_line(ORDER_LINE) is None


def test_parse_tick_line_ignores_garbage():
    assert parse_tick_line("not json at all") is None
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd service && python -m pytest tests/test_quote_live_json.py -v`
Expected: FAIL（`ModuleNotFoundError`）

- [ ] **Step 3: Write minimal implementation**

```python
# service/app/quote/live_json.py
"""实时 JSON 流源：连 51567，逐行消费，只取 tick。

order 行有两个 type 键，必须先正则取第一个判类别（见 LOCAL_JSON_FEED.md）。
"""

import asyncio
import json
import logging
import re
from typing import AsyncIterator

from .models import QuoteTick
from .source import QuoteSource

logger = logging.getLogger(__name__)

CATEGORY_PATTERN = re.compile(r'^\{"type":"(tick|order|index)"')


def parse_tick_line(line: str) -> QuoteTick | None:
    """解析一行 JSON 行情，仅返回 tick；非 tick/非法返回 None。"""
    match = CATEGORY_PATTERN.match(line)
    if match is None or match.group(1) != "tick":
        return None
    try:
        data = json.loads(line)
        return QuoteTick(
            code=data["code"],
            time=data["time"],
            price=float(data["price"]),
            pre_close=float(data["preClose"]),
            open=float(data["open"]),
            high=float(data["high"]),
            low=float(data["low"]),
            upper_limit=float(data["upLimit"]),
            lower_limit=float(data["downLimit"]),
            recv_idx=int(data["recvIdx"]),
        )
    except (json.JSONDecodeError, KeyError, ValueError, TypeError) as exc:
        logger.debug("跳过无法解析的 tick 行: %s: %.120r", exc, line)
        return None


class LiveJsonQuoteSource(QuoteSource):
    def __init__(self, host: str = "127.0.0.1", port: int = 51567):
        self._host = host
        self._port = port

    async def stream(self) -> AsyncIterator[QuoteTick]:
        reader, writer = await asyncio.open_connection(self._host, self._port)
        try:
            while True:
                raw = await reader.readline()
                if not raw:
                    break
                tick = parse_tick_line(raw.decode("utf-8", "replace").rstrip("\n"))
                if tick is not None:
                    yield tick
        finally:
            writer.close()
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd service && python -m pytest tests/test_quote_live_json.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add service/app/quote/live_json.py service/tests/test_quote_live_json.py
git commit -m "feat(quote): add live JSON feed source with tick-only parsing"
```

---

### Task 7: 导出工具封装（cp --sparse + quote_export）

**Files:**
- Create: `service/app/quote/export.py`
- Test: `service/tests/test_quote_export.py`

**Interfaces:**
- Produces:
  - `SRV_QUOTE_DATA = "/srv/quote/data"`、`QUOTE_EXPORT_BIN = "/srv/quote/bin/quote_export"`（模块常量）
  - `build_export_commands(trade_date: str, work_dir: str) -> list[list[str]]`：纯函数，返回要执行的命令序列（`mkdir`→`cp --sparse=always`→`quote_export`），便于单测断言，不实际执行。
  - `export_tick_csv(trade_date: str, work_dir: str) -> str`：执行上述命令（`subprocess.run`），返回导出的 `tick.csv` 路径；任一步失败抛 `RuntimeError`。

- [ ] **Step 1: Write the failing test**

```python
# service/tests/test_quote_export.py
from app.quote.export import build_export_commands, SRV_QUOTE_DATA


def test_build_export_commands_structure():
    cmds = build_export_commands("20260909", "/tmp/qwork")
    # 应包含 cp --sparse 与 quote_export
    joined = [" ".join(c) for c in cmds]
    assert any("cp" in j and "--sparse=always" in j for j in joined)
    assert any("quote_export" in j for j in joined)
    # 源路径来自 /srv/quote/data
    assert any(f"{SRV_QUOTE_DATA}/20260909/mdbx.dat" in j for j in joined)


def test_build_export_commands_uses_workdir():
    cmds = build_export_commands("20260909", "/tmp/qwork")
    joined = " ".join(" ".join(c) for c in cmds)
    assert "/tmp/qwork" in joined
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd service && python -m pytest tests/test_quote_export.py -v`
Expected: FAIL（`ModuleNotFoundError`）

- [ ] **Step 3: Write minimal implementation**

```python
# service/app/quote/export.py
"""开发期导出封装：把 /srv/quote 落库 mdbx.dat 稀疏复制到本地可写目录后导出 tick CSV。

MDBX 只读打开仍需写 mdbx.lck；/srv/quote 目录不可写，故复制到本地目录规避。
mdbx.dat 为稀疏文件，cp --sparse=always 秒级完成。
"""

import os
import subprocess

SRV_QUOTE_DATA = "/srv/quote/data"
QUOTE_EXPORT_BIN = "/srv/quote/bin/quote_export"


def build_export_commands(trade_date: str, work_dir: str) -> list[list[str]]:
    """返回导出命令序列（不执行）。"""
    day_dir = os.path.join(work_dir, trade_date)
    src_dat = f"{SRV_QUOTE_DATA}/{trade_date}/mdbx.dat"
    out_dir = os.path.join(work_dir, f"{trade_date}_csv")
    return [
        ["mkdir", "-p", day_dir],
        ["cp", "--sparse=always", src_dat, os.path.join(day_dir, "mdbx.dat")],
        [QUOTE_EXPORT_BIN, day_dir, "--out", out_dir],
    ]


def export_tick_csv(trade_date: str, work_dir: str) -> str:
    """执行导出，返回 tick.csv 路径。失败抛 RuntimeError。"""
    for cmd in build_export_commands(trade_date, work_dir):
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            raise RuntimeError(f"导出失败 {' '.join(cmd)}: {result.stderr.strip()}")
    return os.path.join(work_dir, f"{trade_date}_csv", "tick.csv")
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd service && python -m pytest tests/test_quote_export.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add service/app/quote/export.py service/tests/test_quote_export.py
git commit -m "feat(quote): add export helper (sparse copy + quote_export)"
```

---

### Task 8: 行情运行器（source→engine→bus）+ 接入 SSE

**Files:**
- Create: `service/app/quote/runner.py`
- Modify: `service/app/sse/endpoint.py`（新增 quote_alert 事件分支）
- Modify: `service/app/ingress/bus.py:1-10`（`Record` 联合类型扩展说明）
- Test: `service/tests/test_quote_runner.py`

**Interfaces:**
- Consumes: `QuoteSource`（Task 4）、`QuoteConditionEngine`（Task 3）、`RecordBus`（现有）、`QuoteAlert`（Task 1）
- Produces:
  - `class QuoteRunner`，构造 `(source: QuoteSource, engine: QuoteConditionEngine, bus: RecordBus)`；`async def run(self) -> None`：`async for tick in source.stream(): for alert in engine.evaluate(tick): bus.publish(alert)`。
- SSE：`filter_to_event` 增加分支——当 record 是 `QuoteAlert` 时，`event="quote_alert"`，data 为 `alert.model_dump_json()`，且**不经订阅过滤**（三条件面向所有登录用户）。
- 注意：`RecordBus.publish` 接受任意对象（当前是 `Record` 联合），`QuoteAlert` 可直接 publish；SSE 端点用 `isinstance` 区分。

- [ ] **Step 1: Write the failing test**

```python
# service/tests/test_quote_runner.py
import pytest

from app.quote.runner import QuoteRunner
from app.quote.conditions import QuoteConditionEngine
from app.quote.models import QuoteTick, QuoteAlert, AlertKind
from app.quote.source import QuoteSource
from app.ingress.bus import RecordBus


class _StubSource(QuoteSource):
    def __init__(self, ticks):
        self._ticks = ticks

    async def stream(self):
        for t in self._ticks:
            yield t


@pytest.mark.asyncio
async def test_runner_publishes_alerts_to_bus():
    ticks = [QuoteTick(code="000019", time="09:30:00.000", price=8.46,
                       pre_close=7.69, open=7.50, high=8.46, low=7.50,
                       upper_limit=8.46, lower_limit=6.15, recv_idx=1)]
    bus = RecordBus()
    received = []

    async def consume():
        async for r in bus.subscribe():
            received.append(r)
            return

    import asyncio
    task = asyncio.create_task(consume())
    await asyncio.sleep(0.05)

    runner = QuoteRunner(_StubSource(ticks), QuoteConditionEngine(), bus)
    await runner.run()
    await asyncio.wait_for(task, timeout=1.0)

    assert any(isinstance(r, QuoteAlert) for r in received)
    assert received[0].kind in (AlertKind.PCT_CHANGE, AlertKind.OPEN_BOARD)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd service && python -m pytest tests/test_quote_runner.py -v`
Expected: FAIL（`ModuleNotFoundError`）

- [ ] **Step 3: Write minimal implementation**

```python
# service/app/quote/runner.py
"""行情运行器：把 QuoteSource 的 tick 喂给识别引擎，命中 alert 灌入 bus。"""

from ..ingress.bus import RecordBus
from .conditions import QuoteConditionEngine
from .source import QuoteSource


class QuoteRunner:
    def __init__(self, source: QuoteSource, engine: QuoteConditionEngine, bus: RecordBus):
        self._source = source
        self._engine = engine
        self._bus = bus

    async def run(self) -> None:
        async for tick in self._source.stream():
            for alert in self._engine.evaluate(tick):
                self._bus.publish(alert)
```

修改 `service/app/sse/endpoint.py` 的 `filter_to_event`：

```python
from ..quote.models import QuoteAlert  # 顶部 import 区
```

```python
def filter_to_event(record: Record, user_id: str) -> dict | None:
    # 三条件命中：面向所有登录用户，不经订阅过滤
    if isinstance(record, QuoteAlert):
        return {"event": "quote_alert", "data": record.model_dump_json()}
    subs = state.store.list(user_id)
    if any(match(record, s) for s in subs):
        kind = "signal" if isinstance(record, SignalRecord) else "strategy"
        return {"event": kind, "data": record.model_dump_json()}
    return None
```

在 `service/app/ingress/bus.py` 顶部 docstring 后补一行注释说明 bus 现也承载 `QuoteAlert`（不改逻辑）：

```python
# 注：bus 现同时承载 quote.models.QuoteAlert（三条件命中），SSE 端点用 isinstance 区分。
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd service && python -m pytest tests/test_quote_runner.py tests/test_sse_endpoint.py -v`
Expected: PASS（新测试通过，且现有 SSE 测试不回归）

- [ ] **Step 5: Commit**

```bash
git add service/app/quote/runner.py service/app/sse/endpoint.py service/app/ingress/bus.py service/tests/test_quote_runner.py
git commit -m "feat(quote): add runner and wire quote_alert into SSE"
```

---

### Task 9: 启动装配（main.py lifespan 起 QuoteRunner）

**Files:**
- Modify: `service/app/main.py:16-30`（lifespan 增加行情运行器）
- Modify: `service/app/state.py`（新增 `quote_engine` 单例）
- Test: `service/tests/test_quote_startup.py`

**Interfaces:**
- Consumes: `CsvReplayQuoteSource`（Task 4）、`QuoteConditionEngine`（Task 3）、`QuoteRunner`（Task 8）、`load_prev_limit_up`（Task 5）
- Produces:
  - `state.quote_engine: QuoteConditionEngine` 单例
  - 环境变量约定：`QUOTE_REPLAY_CSV`（回放 CSV 路径，开发期）、`QUOTE_PREV_DATE`（昨日交易日，用于连板）；均可选。设了 `QUOTE_REPLAY_CSV` 才启动回放 runner。
  - `build_quote_runner() -> QuoteRunner | None`（在 main.py，读环境变量装配；未配置返回 None）

- [ ] **Step 1: Write the failing test**

```python
# service/tests/test_quote_startup.py
import os
from pathlib import Path

from app.main import build_quote_runner
from app.quote.runner import QuoteRunner

FIXTURE = Path(__file__).parent / "fixtures" / "quote_ticks_sample.csv"


def test_build_quote_runner_none_without_env(monkeypatch):
    monkeypatch.delenv("QUOTE_REPLAY_CSV", raising=False)
    assert build_quote_runner() is None


def test_build_quote_runner_with_csv_env(monkeypatch):
    monkeypatch.setenv("QUOTE_REPLAY_CSV", str(FIXTURE))
    monkeypatch.delenv("QUOTE_PREV_DATE", raising=False)
    runner = build_quote_runner()
    assert isinstance(runner, QuoteRunner)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd service && python -m pytest tests/test_quote_startup.py -v`
Expected: FAIL（`ImportError: build_quote_runner`）

- [ ] **Step 3: Write minimal implementation**

在 `service/app/state.py` 增加：

```python
from .quote.conditions import QuoteConditionEngine

quote_engine = QuoteConditionEngine()
```

在 `service/app/main.py`：

```python
import os
from .quote.csv_replay import CsvReplayQuoteSource
from .quote.prev_limit import load_prev_limit_up
from .quote.runner import QuoteRunner


def build_quote_runner() -> QuoteRunner | None:
    """按环境变量装配开发期回放 runner；未配置 QUOTE_REPLAY_CSV 返回 None。"""
    csv_path = os.getenv("QUOTE_REPLAY_CSV")
    if not csv_path:
        return None
    prev_date = os.getenv("QUOTE_PREV_DATE")
    if prev_date:
        state.quote_engine._prev_limit_up = load_prev_limit_up(prev_date)
    source = CsvReplayQuoteSource(csv_path, delay=float(os.getenv("QUOTE_REPLAY_DELAY", "0")))
    return QuoteRunner(source, state.quote_engine, state.bus)
```

修改 lifespan：

```python
@asynccontextmanager
async def lifespan(app: FastAPI):
    source = MockAggregationSource(state.bus)
    task = asyncio.create_task(source.run())
    quote_runner = build_quote_runner()
    quote_task = asyncio.create_task(quote_runner.run()) if quote_runner else None
    yield
    task.cancel()
    if quote_task:
        quote_task.cancel()
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd service && python -m pytest tests/test_quote_startup.py -v && python -m pytest -q`
Expected: PASS（新测试通过 + 全量测试不回归）

- [ ] **Step 5: Commit**

```bash
git add service/app/main.py service/app/state.py service/tests/test_quote_startup.py
git commit -m "feat(quote): wire QuoteRunner into app lifespan via env config"
```

---

### Task 10: 前端「打板看板」三列展示

**Files:**
- Modify: `frontend/lib/types.ts`（新增 `QuoteAlert` 类型）
- Modify: `frontend/lib/useSSEStream.ts`（监听 `quote_alert` 事件）
- Modify: `frontend/app/monitor/page.tsx`（新增三列看板区块）

**Interfaces:**
- Produces（TS）：
  - `interface QuoteAlert { code: string; kind: 'pct_change_8' | 'open_board' | 'consecutive_board'; price: number; pct: number; limit_times: number; time: string; }`
  - `useSSEStream` 返回值增加 `alerts: QuoteAlert[]`（最近最多 200 条，倒序）。

- [ ] **Step 1: 类型与 hook 扩展**

`frontend/lib/types.ts` 追加：

```typescript
export interface QuoteAlert {
  code: string;
  kind: 'pct_change_8' | 'open_board' | 'consecutive_board';
  price: number;
  pct: number;
  limit_times: number;
  time: string;
}
```

`frontend/lib/useSSEStream.ts`：新增 `alerts` 状态并监听 `quote_alert`：

```typescript
const [alerts, setAlerts] = useState<QuoteAlert[]>([]);
// ... 在 useEffect 内：
const onAlert = (e: MessageEvent) => {
  try {
    const data = JSON.parse(e.data) as QuoteAlert;
    setAlerts((prev) => [data, ...prev].slice(0, 200));
  } catch { /* 忽略非法帧 */ }
};
es.addEventListener('quote_alert', onAlert);
// ... return 时保持 es.close()
// 函数返回值：return { events, alerts, connected };
```

（记得在文件顶部 `import { StreamRecord, QuoteAlert } from './types';`）

- [ ] **Step 2: 看板区块**

`frontend/app/monitor/page.tsx`：从 hook 取 `alerts`，新增三列区块：

```tsx
const { events, alerts, connected } = useSSEStream(token);
const KIND_LABEL: Record<string, string> = {
  pct_change_8: '涨幅 > 8%',
  open_board: '开盘封板',
  consecutive_board: '连板',
};
const byKind = (k: string) => alerts.filter((a) => a.kind === k);
```

在 JSX 中新增：

```tsx
<section>
  <h2>打板看板</h2>
  <div style={{ display: 'flex', gap: 24 }}>
    {(['pct_change_8', 'open_board', 'consecutive_board'] as const).map((k) => (
      <div key={k} style={{ flex: 1 }}>
        <h3>{KIND_LABEL[k]}（{byKind(k).length}）</h3>
        <ul>
          {byKind(k).map((a, i) => (
            <li key={`${a.code}-${i}`}>
              {a.code} — {a.price.toFixed(2)} — {(a.pct * 100).toFixed(2)}%
              {a.kind === 'consecutive_board' ? ` — ${a.limit_times}板` : ''} — {a.time}
            </li>
          ))}
        </ul>
      </div>
    ))}
  </div>
</section>
```

- [ ] **Step 3: 构建校验**

Run: `cd frontend && npm run build`
Expected: 构建成功、无 TypeScript 类型错误。

- [ ] **Step 4: Commit**

```bash
git add frontend/lib/types.ts frontend/lib/useSSEStream.ts frontend/app/monitor/page.tsx
git commit -m "feat(frontend): add board-alert three-column view via quote_alert SSE"
```

---

### Task 11: 端到端集成测试（fixture 回放 → alert 集合）

**Files:**
- Test: `service/tests/test_quote_integration.py`

**Interfaces:**
- Consumes: `CsvReplayQuoteSource`、`QuoteConditionEngine`、`QuoteRunner`、`RecordBus`、`QuoteAlert`、`AlertKind`

- [ ] **Step 1: Write the failing test**

```python
# service/tests/test_quote_integration.py
from pathlib import Path

import pytest

from app.quote.csv_replay import CsvReplayQuoteSource
from app.quote.conditions import QuoteConditionEngine
from app.quote.models import AlertKind

FIXTURE = Path(__file__).parent / "fixtures" / "quote_ticks_sample.csv"


@pytest.mark.asyncio
async def test_replay_fixture_produces_expected_alerts():
    src = CsvReplayQuoteSource(str(FIXTURE), delay=0.0)
    # 000019 昨日涨停 → 今日触板可命中连板
    engine = QuoteConditionEngine(prev_limit_up={"000019.SZ": 1})
    alerts = []
    async for tick in src.stream():
        alerts.extend(engine.evaluate(tick))

    by_code = {}
    for a in alerts:
        by_code.setdefault(a.code, set()).add(a.kind)

    # 涨幅>8% 命中（000523/000019/000020 之一）
    assert any(AlertKind.PCT_CHANGE in kinds for kinds in by_code.values())
    # 开盘封板命中（000523/000912/002295/002470 之一）
    assert any(AlertKind.OPEN_BOARD in kinds for kinds in by_code.values())
    # 连板命中（000019 昨日涨停 + 今日 price>=upper_limit）
    assert AlertKind.CONSECUTIVE in by_code.get("000019", set())
    # 去重：每 code 每 kind 至多一次（集合天然去重，验证 alert 数不爆炸）
    assert len(alerts) <= len(by_code) * 3
```

- [ ] **Step 2: Run test to verify it fails / passes**

Run: `cd service && python -m pytest tests/test_quote_integration.py -v`
Expected: PASS（前序任务已实现全部依赖；本任务是组合验证）。若失败，核对 fixture 中 000019 的 `price>=upper_limit`（8.46>=8.46 成立）。

- [ ] **Step 3: 全量回归 + 覆盖率**

Run: `cd service && python -m pytest -q --tb=short`
Expected: 全部通过。

- [ ] **Step 4: Commit**

```bash
git add service/tests/test_quote_integration.py
git commit -m "test(quote): add end-to-end replay integration test"
```

---

## Self-Review

**1. Spec coverage：**
- 涨幅>8% / 开盘封板 / 连板 → Task 3（+ Task 5 连板数据源）✓
- 开发期落库回放（cp --sparse + quote_export → CSV → 回放）→ Task 4 + Task 7 ✓
- 生产期实时流 → Task 6 ✓
- 展示 → Task 10 ✓
- 复用 bus→SSE → Task 8 ✓
- 启动装配 → Task 9 ✓
- 测试策略（单元/集成/实时源/fixture 进 git）→ Task 1-7 单元 + Task 11 集成 + Task 6 实时源 ✓
- 代码归一 → Task 2 ✓

**2. Placeholder scan：** 无 TBD/TODO；每步含真实代码。✓

**3. Type consistency：** `QuoteTick`/`QuoteAlert`/`AlertKind` 字段在 Task 1 定义，Task 3/4/6/8/10/11 一致引用；`QuoteConditionEngine(prev_limit_up=...)`、`.evaluate()`、`.reset()` 跨任务一致；`QuoteSource.stream()`、`parse_tick_row`、`parse_tick_line`、`build_prev_limit_up`/`load_prev_limit_up`、`build_export_commands`/`export_tick_csv`、`QuoteRunner(source, engine, bus).run()`、`build_quote_runner()` 命名前后一致。✓

**注意点（执行者留意）：** Task 9 中 `state.quote_engine._prev_limit_up` 直接改私有字段是权宜；若偏好公开 setter，可在 Task 3 的引擎加 `set_prev_limit_up(mapping)` 方法并在此调用（不影响其它任务接口）。

## 后续跟进（本次未实现）

- **W3**：生产期 `LiveJsonQuoteSource` 尚未接线（`build_quote_runner` 仅支持 `QUOTE_REPLAY_CSV`），且缺断线重连。需增加 `QUOTE_LIVE_HOST`/`PORT` 分支与重连循环。
- **W4**：引擎去重状态与 `prev_limit_up` 无每日重置调度。`reset()`/`set_prev_limit_up()` 已存在但无人调用；需在开盘时调度重置+刷新，或明确"开盘重启"契约。
