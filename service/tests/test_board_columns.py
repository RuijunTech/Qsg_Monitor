"""列契约（D18/D22）：基础 11 列（代码）+ 模型列（DB seed）→ 全量 columns 响应；
与需求文档 §6.1、前端 BoardRow 三方一致。"""

import re
import sqlite3
from pathlib import Path

import pytest

from app.board import columns, sources
from app.persistence.schema import init_immutable_db

FRONTEND_TYPES = Path(__file__).resolve().parents[2] / "frontend" / "lib" / "boardTypes.ts"
CONTRACT_DOC = Path(__file__).resolve().parents[2] / "docs" / "design" / "board" / "board-contract.md"
REQUIREMENTS_DOC = (
    Path(__file__).resolve().parents[2]
    / "docs" / "design" / "score" / "multi-model-score-board-requirements.md"
)


def _doc_rows(doc: Path, cell_count: int) -> list[list[str]]:
    if not doc.exists():
        return []
    rows: list[list[str]] = []
    for line in doc.read_text(encoding="utf-8").splitlines():
        if not line.startswith("| "):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) == cell_count and cells[0].isdigit():
            rows.append(cells)
    return rows


# ── 基础列（代码契约）────────────────────────────────────────────────────────


def test_base_columns_are_eleven():
    """13 列中的 score/seal_prob 移出硬编码，改列配置驱动（D18）。"""
    assert len(columns.COLUMNS) == 11
    assert len(set(columns.FIELDS)) == 11
    assert "score" not in columns.FIELDS
    assert "seal_prob" not in columns.FIELDS


def test_row_fields_keep_legacy_compat_keys():
    """行数据仍携带兼容键（旧 drawer/表测试）；权威数据在 model_values。"""
    assert columns.ROW_FIELDS == columns.FIELDS + ("score", "seal_prob")


def test_every_base_column_declares_producer_and_store():
    for column in columns.COLUMNS:
        assert column.producer, f"{column.field} 缺少产出方"
        assert column.store, f"{column.field} 缺少载体"
        assert column.missing, f"{column.field} 缺少缺失行为说明"
        assert column.label


def test_base_order_uses_reserved_display_orders():
    """§6.1：基础列占 10/20/…/110；「异动原因/新闻事件」payload key 是 content。"""
    keys = [key for key, _label, _sortable in columns._BASE_ORDER]
    assert keys == [
        "time", "code", "name", "price", "pct_chg", "auction_pct",
        "auction_amount", "amount", "float_mv", "topics", "content",
    ]
    orders = [order for order in range(10, 111, 10)]
    payload = columns._base_columns_payload()
    assert [column["display_order"] for column in payload] == orders
    assert all(column["base"] and "format" not in column for column in payload)


def test_text_columns_are_sortable():
    """代码/名称/概念参与排序；content 不排序，避免与现有交互不一致。"""
    flags = {key: sortable for key, _label, sortable in columns._BASE_ORDER}
    assert flags["code"] is True
    assert flags["name"] is True
    assert flags["topics"] is True
    assert flags["content"] is False


# ── 全量列序（代码 + DB seed）────────────────────────────────────────────────


@pytest.fixture
def db(monkeypatch, tmp_path) -> str:
    path = str(tmp_path / "immutable.db")
    init_immutable_db(path)
    monkeypatch.setenv("IMMUTABLE_DB", path)
    return path


def test_panels_columns_merges_model_columns_in_display_order(db):
    """seed 默认（95/96）精确复现切换前 13 列布局（§5.5）。"""
    with sources.read_scope():
        merged = columns.panels_columns()
    assert [column["key"] for column in merged] == [
        "time", "code", "name", "price", "pct_chg", "auction_pct",
        "auction_amount", "amount", "float_mv",
        "limit_up_v1.score", "limit_up_v1.seal_prob",
        "topics", "content",
    ]
    model_cols = {c["key"]: c for c in merged if not c["base"]}
    assert model_cols["limit_up_v1.score"]["format"] == "float:0"
    assert model_cols["limit_up_v1.seal_prob"]["format"] == "prob"
    assert model_cols["limit_up_v1.score"]["label"] == "得分值"


def test_disabled_model_column_is_excluded(db):
    """enabled=0 的列不出现在 columns（D26）。"""
    conn = sqlite3.connect(db)
    conn.execute("UPDATE board_model_column SET enabled = 0 WHERE column_key = 'limit_up_v1.score'")
    conn.commit()
    conn.close()
    with sources.read_scope():
        merged = columns.panels_columns()
    assert "limit_up_v1.score" not in {column["key"] for column in merged}
    assert "limit_up_v1.seal_prob" in {column["key"] for column in merged}


def test_seed_never_overwrites_existing_config(db):
    """D28：seed 只在表空时写默认行，不覆盖运维改动。"""
    conn = sqlite3.connect(db)
    conn.execute("UPDATE board_model_column SET label = '自定义得分' WHERE column_key = 'limit_up_v1.score'")
    conn.commit()
    conn.close()
    init_immutable_db(db)  # 重跑 init（幂等）
    conn = sqlite3.connect(db)
    label = conn.execute(
        "SELECT label FROM board_model_column WHERE column_key = 'limit_up_v1.score'"
    ).fetchone()[0]
    conn.close()
    assert label == "自定义得分"


# ── 与前端 BoardRow 的三方比对 ──────────────────────────────────────────────


def test_frontend_board_row_covers_fields_and_model_values():
    if not FRONTEND_TYPES.exists():
        return
    text = FRONTEND_TYPES.read_text(encoding="utf-8")
    match = re.search(r"interface BoardRow \{(.*?)\}", text, re.S)
    assert match, "未找到 BoardRow 接口定义"
    fields = set(re.findall(r"^\s*(\w+)\??:", match.group(1), re.M))
    assert set(columns.ROW_FIELDS) <= fields
    assert "model_values" in fields


# ── 与契约文档的比对 ─────────────────────────────────────────────────────────


def test_contract_doc_base_columns_match():
    """board-contract §2 的 13 列中，除 score/seal_prob（改列配置驱动）外与基础列一致。"""
    rows = _doc_rows(CONTRACT_DOC, 8)
    if not rows:
        return
    doc_fields = [row[2].strip("`") for row in rows]
    base_only = [f for f in doc_fields if f not in {"score", "seal_prob"}]
    assert set(base_only) == set(columns.FIELDS)
    # 文档顺序（契约顺序）保留；基础列 payload 顺序另由 _BASE_ORDER 定义
    assert [f for f in base_only if f in columns.FIELDS] == base_only


def test_requirements_doc_lists_same_model_columns_as_seed():
    """需求文档 §5.5 的 seed 默认 = 代码内置默认（D6/D15）。"""
    if not REQUIREMENTS_DOC.exists():
        return
    text = REQUIREMENTS_DOC.read_text(encoding="utf-8")
    seed_section = text.split("### 5.5")[1].split("## 6")[0]
    assert '"column_key": "limit_up_v1.score"' in seed_section
    assert '"column_key": "limit_up_v1.seal_prob"' in seed_section
    assert '"display_order": 95' in seed_section
    assert '"display_order": 96' in seed_section
