"""控制库初始化与迁移（任务 P1-01）。"""

import sqlite3

import pytest

from app.scoring.control_db import (
    EXPECTED_TABLES,
    apply_migrations,
    connect,
    ensure_runtime_state,
    init_control_db,
    table_names,
    transaction,
)


def test_init_creates_all_expected_tables(tmp_path):
    db = init_control_db(tmp_path / "control.db")
    conn = connect(db)
    try:
        assert table_names(conn) == set(EXPECTED_TABLES)
        assert len(EXPECTED_TABLES) == 13  # 12 张业务表 + schema_migrations
    finally:
        conn.close()


def test_init_is_idempotent_and_records_migration(tmp_path):
    db = tmp_path / "control.db"
    init_control_db(db)
    init_control_db(db)  # 第二次不抛异常、不重复应用

    conn = connect(db)
    try:
        versions = [r[0] for r in conn.execute("SELECT version FROM schema_migrations")]
        assert versions == ["001_init"]
        # 单例行只有一条
        assert conn.execute("SELECT COUNT(*) FROM runtime_state").fetchone()[0] == 1
    finally:
        conn.close()


def test_apply_migrations_returns_only_new_versions(tmp_path):
    db = init_control_db(tmp_path / "control.db")
    conn = connect(db)
    try:
        assert apply_migrations(conn) == []
    finally:
        conn.close()


def test_wal_and_busy_timeout_enabled(tmp_path):
    db = init_control_db(tmp_path / "control.db")
    conn = connect(db)
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    finally:
        conn.close()


def test_connect_rejects_missing_db(tmp_path):
    with pytest.raises(FileNotFoundError):
        connect(tmp_path / "nope.db")


def test_runtime_state_singleton_is_enforced(tmp_path):
    db = init_control_db(tmp_path / "control.db")
    conn = connect(db)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO runtime_state (singleton_id) VALUES (2)")
    finally:
        conn.close()


def test_ensure_runtime_state_does_not_reset_existing_values(tmp_path):
    db = init_control_db(tmp_path / "control.db")
    conn = connect(db)
    try:
        conn.execute(
            "UPDATE runtime_state SET actual_release_id = 'r1', activation_seq = 7 WHERE singleton_id = 1"
        )
        ensure_runtime_state(conn)
        row = conn.execute(
            "SELECT actual_release_id, activation_seq FROM runtime_state WHERE singleton_id = 1"
        ).fetchone()
        assert tuple(row) == ("r1", 7)
    finally:
        conn.close()


def test_foreign_keys_cascade_from_task_to_steps(tmp_path):
    db = init_control_db(tmp_path / "control.db")
    conn = connect(db)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """INSERT INTO workflow_steps
                   (step_id, task_id, step_name, step_order, status)
                   VALUES ('s1', 'missing-task', 'prepare_upload', 1, 'PENDING')"""
            )

        conn.execute(
            """INSERT INTO workflow_tasks (task_id, operation, status, created_by)
               VALUES ('t1', 'upgrade', 'CREATED', 'u1')"""
        )
        conn.execute(
            """INSERT INTO workflow_steps
               (step_id, task_id, step_name, step_order, status)
               VALUES ('s1', 't1', 'prepare_upload', 1, 'PENDING')"""
        )
        conn.execute("DELETE FROM workflow_tasks WHERE task_id = 't1'")
        assert conn.execute("SELECT COUNT(*) FROM workflow_steps").fetchone()[0] == 0
    finally:
        conn.close()


def test_workflow_steps_unique_per_task_and_name(tmp_path):
    db = init_control_db(tmp_path / "control.db")
    conn = connect(db)
    try:
        conn.execute(
            """INSERT INTO workflow_tasks (task_id, operation, status, created_by)
               VALUES ('t1', 'upgrade', 'CREATED', 'u1')"""
        )
        conn.execute(
            """INSERT INTO workflow_steps
               (step_id, task_id, step_name, step_order, status)
               VALUES ('s1', 't1', 'prepare_upload', 1, 'PENDING')"""
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """INSERT INTO workflow_steps
                   (step_id, task_id, step_name, step_order, status)
                   VALUES ('s2', 't1', 'prepare_upload', 2, 'PENDING')"""
            )
    finally:
        conn.close()


def test_transaction_rolls_back_on_error(tmp_path):
    db = init_control_db(tmp_path / "control.db")
    conn = connect(db)
    try:
        with pytest.raises(RuntimeError):
            with transaction(conn) as tx:
                tx.execute(
                    """INSERT INTO workflow_tasks (task_id, operation, status, created_by)
                       VALUES ('t1', 'upgrade', 'CREATED', 'u1')"""
                )
                raise RuntimeError("boom")
        assert conn.execute("SELECT COUNT(*) FROM workflow_tasks").fetchone()[0] == 0
    finally:
        conn.close()
