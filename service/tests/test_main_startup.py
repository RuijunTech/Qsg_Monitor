"""main 启动配置测试：不可变状态库路径解析。"""

from app.main import immutable_db_path


def test_immutable_db_path_default(monkeypatch):
    monkeypatch.delenv("IMMUTABLE_DB", raising=False)
    assert immutable_db_path() == "/nas/qsg_monitor/state/immutable.db"


def test_immutable_db_path_override(monkeypatch, tmp_path):
    db = tmp_path / "immutable.db"
    monkeypatch.setenv("IMMUTABLE_DB", str(db))
    assert immutable_db_path() == str(db)
