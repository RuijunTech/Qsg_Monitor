"""P3-10：FastAPI 生命周期接入（初始化/校验/失败降级）。"""

import pytest

from app.scoring import lifecycle, runtime_state


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("QSG_SCORING_CONTROL_DB", str(tmp_path / "control.db"))
    monkeypatch.setenv("QSG_SCORING_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.delenv("QSG_SCORING_ENABLED", raising=False)


def test_startup_initializes_control_db(tmp_path):
    result = lifecycle.startup_scoring()
    assert result.enabled is True
    assert result.errors == []
    assert result.release_id is None
    assert (tmp_path / "control.db").exists()


def test_startup_disabled(tmp_path, monkeypatch):
    monkeypatch.setenv("QSG_SCORING_ENABLED", "0")
    result = lifecycle.startup_scoring()
    assert result.enabled is False
    assert not (tmp_path / "control.db").exists()


def test_startup_reports_missing_active_release(tmp_path):
    from app.scoring import control_db

    db_path = control_db.init_control_db()
    conn = control_db.connect(db_path)
    runtime_state.activate_without_candidate(
        conn,
        release_id="ghost",
        factor_segment="qsg_factors_main_t1",
        score_segment="qsg_score_main_t1_1",
    )
    conn.close()
    result = lifecycle.startup_scoring()
    assert any("正式版本未登记" in e for e in result.errors)


def test_unwritable_control_db_is_non_fatal(tmp_path, monkeypatch):
    blocker = tmp_path / "blocked"
    blocker.write_text("not a dir")
    monkeypatch.setenv("QSG_SCORING_CONTROL_DB", str(blocker / "control.db"))
    result = lifecycle.startup_scoring()
    assert result.errors
    # 不抛异常即满足「不阻断后端其他功能」
    lifecycle.shutdown_scoring()
