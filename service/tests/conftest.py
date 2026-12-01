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
def _no_board_fallbacks(monkeypatch, tmp_path):
    """测试默认关闭看板流值/概念兜底（不触网）；相关用例自行置 `1`。"""
    monkeypatch.setenv("BOARD_FLOAT_FALLBACK", "0")
    monkeypatch.setenv("BOARD_TOPIC_FALLBACK", "0")
    # 隔离宿主 /dev/shm 的实盘交易日提示：否则 Runner 会按宿主的当前交易日取池，
    # 测试 seed 的固定日期池为空 → 打分为 0（与机器上是否在跑回放相关）。
    monkeypatch.setenv("QSG_TRADE_DATE_FILE", str(tmp_path / "qsg_trade_date"))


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
