"""pytest 路径准备：让 `fixtures.*`（测试夹具）与 `app.*` 都可导入。"""

import sys
from pathlib import Path

_TESTS_DIR = Path(__file__).resolve().parent
_SERVICE_DIR = _TESTS_DIR.parent

for _path in (str(_SERVICE_DIR), str(_TESTS_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import pytest

from app.scoring import control_db


@pytest.fixture(autouse=True)
def _no_board_fallbacks(monkeypatch):
    """测试默认关闭看板流值/概念兜底（不触网）；相关用例自行置 `1`。"""
    monkeypatch.setenv("BOARD_FLOAT_FALLBACK", "0")
    monkeypatch.setenv("BOARD_TOPIC_FALLBACK", "0")


@pytest.fixture()
def control_conn(tmp_path, monkeypatch):
    """临时控制库 + 临时 runtime 目录（不碰 /nas）。"""
    monkeypatch.setenv("QSG_SCORING_CONTROL_DB", str(tmp_path / "control.db"))
    monkeypatch.setenv("QSG_SCORING_RUNTIME_DIR", str(tmp_path / "runtime"))
    control_db.init_control_db()
    conn = control_db.connect()
    try:
        yield conn
    finally:
        conn.close()
