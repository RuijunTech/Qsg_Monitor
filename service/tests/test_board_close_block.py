"""看板帧附带日终终值表（``model_score_close``，issue #58 展示侧）。

钉死三件事：
1. 空表 → 帧里**没有**该键（前端据此隐藏入口）；
2. 有行 → 整块附带，列元数据复用看板列配置（未配置输出按 key 兜底）；
3. 该块是**表数据本身**：不过滤 enabled 列、不做准入门槛。
"""

import sqlite3

from app.board import broadcast, sources
from app.persistence.schema import init_immutable_db

DATE = "20261020"


def _db(monkeypatch, tmp_path) -> str:
    path = str(tmp_path / "immutable.db")
    init_immutable_db(path)
    monkeypatch.setenv("IMMUTABLE_DB", path)
    return path


def _seed_close(path: str) -> None:
    conn = sqlite3.connect(path)
    conn.executemany(
        "INSERT INTO model_score_close (trade_date, ts_code, model_id, output_name, "
        "model_version, value, input_ts, produced_at, updated_at, release_id, task_id) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        [
            (DATE, "600001.SH", "limit_up_v1", "score", "v1", 82.5, 0, 0, "2026-10-20T15:05:10+08:00", None, f"close_{DATE}"),
            (DATE, "600001.SH", "limit_up_v1", "seal_prob", "v1", 0.91, 0, 0, "2026-10-20T15:05:10+08:00", None, f"close_{DATE}"),
            (DATE, "600002.SH", "qlib_lgb_a", "score", "v1", 0.0123, 0, 0, "2026-10-20T15:05:11+08:00", None, f"close_{DATE}"),
        ],
    )
    conn.execute("INSERT INTO stock_basic (ts_code, name) VALUES ('600001.SH', 'A公司')")
    conn.commit()
    conn.close()


def test_empty_table_yields_empty_block(monkeypatch, tmp_path):
    _db(monkeypatch, tmp_path)
    assert sources.load_model_close_block(DATE) == {}


def test_block_shape_reuses_column_config(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    _seed_close(path)

    block = sources.load_model_close_block(DATE)
    assert block["rows"] == 3
    assert block["trade_date"] == DATE
    assert block["task_id"] == f"close_{DATE}"
    assert block["updated_at"] == "2026-10-20T15:05:11+08:00"

    # 配置过的输出按 display_order(95/96) 在前；未配置的输出按 key 兜底、排在末尾。
    assert [o["key"] for o in block["outputs"]] == [
        "limit_up_v1.score",
        "limit_up_v1.seal_prob",
        "qlib_lgb_a.score",
    ]
    by_key = {o["key"]: o for o in block["outputs"]}
    assert by_key["limit_up_v1.score"]["label"] == "得分值"
    assert by_key["limit_up_v1.score"]["format"] == "float:0"
    assert by_key["qlib_lgb_a.score"]["label"] == "qlib_lgb_a.score"

    assert [r["ts_code"] for r in block["data"]] == ["600001.SH", "600002.SH"]
    assert block["data"][0]["name"] == "A公司"
    assert block["data"][1]["name"] is None
    assert block["data"][0]["values"] == {"limit_up_v1.score": 82.5, "limit_up_v1.seal_prob": 0.91}


def test_block_reports_latest_write_when_rerun(monkeypatch, tmp_path):
    """失败重试覆盖后：task_id / updated_at 指向同一次（最新）写入。

    ``close_main`` 无论主跑还是重试都写同一个 ``task_id``（``close_YYYYMMDD``），
    两轮之间只能靠 ``updated_at`` 区分。
    """
    path = _db(monkeypatch, tmp_path)
    _seed_close(path)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO model_score_close (trade_date, ts_code, model_id, output_name, "
        "model_version, value, input_ts, produced_at, updated_at, release_id, task_id) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (DATE, "600003.SH", "limit_up_v1", "score", "v1", 70.0, 0, 0,
         "2026-10-20T15:41:02+08:00", None, f"close_{DATE}"),
    )
    conn.commit()
    conn.close()

    block = sources.load_model_close_block(DATE)
    assert block["rows"] == 4
    assert block["task_id"] == f"close_{DATE}"
    assert block["updated_at"] == "2026-10-20T15:41:02+08:00"


def test_frame_carries_block_only_when_table_has_rows(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    monkeypatch.setattr(sources, "panels_trade_date", lambda: DATE)

    assert "model_score_close" not in broadcast.build_panels()

    _seed_close(path)
    sources.invalidate_board_reads()  # 跨进程写库后清 _read_cached（生产靠 30s TTL）
    frame = broadcast.build_panels()
    assert frame["model_score_close"]["rows"] == 3
    # 帧其余部分保持不变（仍是 {date, groups, columns}）。
    assert {"date", "groups", "columns"} <= set(frame)
