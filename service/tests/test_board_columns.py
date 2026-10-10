"""列契约：13 列定义完整，与契约文档 §1/§2、前端 BoardRow 三方一致。"""

import re
from pathlib import Path

from app.board import columns

FRONTEND_TYPES = Path(__file__).resolve().parents[2] / "frontend" / "lib" / "boardTypes.ts"
CONTRACT_DOC = Path(__file__).resolve().parents[2] / "docs" / "design" / "board" / "board-contract.md"


def _doc_lines() -> list[str]:
    if not CONTRACT_DOC.exists():
        return []
    return CONTRACT_DOC.read_text(encoding="utf-8").splitlines()


def _contract_rows() -> list[list[str]]:
    """解析契约文档 §2 的 13 列表格行（| # | 列 | 字段 | … | 按表差异 |）。"""
    rows: list[list[str]] = []
    for line in _doc_lines():
        if not line.startswith("| "):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) == 8 and cells[0].isdigit():
            rows.append(cells)
    return rows


def test_contract_has_thirteen_columns():
    """需求里的「代码/名称」是一项，实际渲染为两列，共 13 列。"""
    assert len(columns.COLUMNS) == 13
    assert len(set(columns.FIELDS)) == 13


def test_every_column_declares_producer_and_store():
    for column in columns.COLUMNS:
        assert column.producer, f"{column.field} 缺少产出方"
        assert column.store, f"{column.field} 缺少载体"
        assert column.missing, f"{column.field} 缺少缺失行为说明"
        assert column.label


def test_score_and_seal_prob_are_produced_by_strategy_task():
    """得分/封板概率必须由策略计算任务产出（不得由看板自行推算）。"""
    producers = {column.field: column.producer for column in columns.COLUMNS}
    assert producers["score"] == columns.STRATEGY_TASK
    assert producers["seal_prob"] == columns.STRATEGY_TASK


def test_contract_matches_frontend_board_row():
    if not FRONTEND_TYPES.exists():
        return  # 前端未随仓库检出时跳过（契约仍由上面的断言兜底）
    match = re.search(r"interface BoardRow \{(.*?)\}", FRONTEND_TYPES.read_text(encoding="utf-8"), re.S)
    assert match, "未找到 BoardRow 接口定义"
    frontend_fields = set(re.findall(r"^\s*(\w+)\??:", match.group(1), re.M))
    assert set(columns.FIELDS) <= frontend_fields


def test_per_table_columns_are_explicitly_marked():
    """time / pct_chg vary by table; score and seal_prob share one strategy."""
    per_table = {column.field: column.per_table for column in columns.COLUMNS}
    for field in ("time", "pct_chg"):
        assert per_table[field].startswith("按表"), f"{field} 未显式标注按表差异"
    assert per_table["score"].startswith("6 表共用")
    assert per_table["seal_prob"].startswith("6 表共用")
    rest = [
        c
        for c in columns.COLUMNS
        if c.field not in {"time", "pct_chg", "score", "seal_prob"}
    ]
    assert all(c.per_table == columns.SAME_FOR_ALL_TABLES for c in rest)


def test_contract_doc_lists_same_columns_in_same_order():
    """契约文档 §2 与 columns.py 必须逐列一致（字段、展示名、顺序）。"""
    rows = _contract_rows()
    if not rows:
        return  # 文档未随仓库检出时跳过（列契约仍由上面的断言兜底）
    assert len(rows) == len(columns.COLUMNS), f"文档 §2 行数 {len(rows)} ≠ 契约列数 {len(columns.COLUMNS)}"
    assert [row[2].strip("`") for row in rows] == list(columns.FIELDS)
    assert [row[1] for row in rows] == [column.label for column in columns.COLUMNS]


def test_contract_doc_section_two_names_match_labels():
    """§2 的列名清单必须与 §3 / columns.py 的展示名一致。"""
    line = next((text for text in _doc_lines() if text.startswith("时间、概念、")), "")
    if not line:
        return
    assert [name.strip() for name in line.strip().rstrip("。").split("、")] == [
        column.label for column in columns.COLUMNS
    ]


def test_contract_doc_per_table_markers_match_code():
    """§2 cross-table markers match code."""
    rows = _contract_rows()
    if not rows:
        return
    for row, column in zip(rows, columns.COLUMNS):
        marker = row[7].replace("**", "").strip()  # 文档里按表差异可能加粗
        if column.per_table == columns.SAME_FOR_ALL_TABLES:
            assert marker == columns.SAME_FOR_ALL_TABLES, f"{column.field} 的按表差异标注应为「6 表相同」"
        else:
            assert marker.startswith(("按表", "6 表共用")), f"{column.field} 跨表标注不明确"
