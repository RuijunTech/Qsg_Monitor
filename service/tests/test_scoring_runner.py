"""P3-05：Runner 骨架（配置校验、心跳、优雅退出）。"""

import importlib
import json
import threading

import pytest

from app.runner import config as runner_config

runner_main = importlib.import_module("app.runner.__main__")


def _config_dict(**overrides):
    base = {
        "task_id": "11111111-1111-4111-8111-111111111111",
        "release_id": "22222222-2222-4222-8222-222222222222",
        "role": "candidate",
        "algorithm_path": "/nas/qsg_monitor/runtime/releases/score/s1/limit_up.pyz",
        "expanded_path": "/nas/qsg_monitor/runtime/expanded/sha256-abc",
        "factor_shared_memory": "qsg_factors_candidate_t1",
        "score_shared_memory": "qsg_score_candidate_t1_1",
        "score_segment_id": "qsg_score_candidate_t1_1",
        "input_schema_version": 4,
        "output_schema_version": 1,
        "log_path": "/tmp/runner.log",
        "heartbeat_interval_seconds": 1,
    }
    base.update(overrides)
    return base


def test_parse_config_ok():
    cfg = runner_config.parse_config(_config_dict())
    assert cfg.role == "candidate"
    assert cfg.strategy_id == "limit_up"
    assert cfg.score_capacity == 65536
    assert cfg.heartbeat_interval_seconds == 1.0


def test_unknown_and_missing_fields_rejected():
    with pytest.raises(runner_config.ConfigError):
        runner_config.parse_config(_config_dict(unknown_field=1))
    data = _config_dict()
    del data["algorithm_path"]
    with pytest.raises(runner_config.ConfigError) as exc:
        runner_config.parse_config(data)
    assert "algorithm_path" in str(exc.value)


def test_bad_role_rejected():
    with pytest.raises(runner_config.ConfigError):
        runner_config.parse_config(_config_dict(role="formal"))


def test_bad_heartbeat_interval_rejected():
    for value in (0, -1, "1", True):
        with pytest.raises(runner_config.ConfigError):
            runner_config.parse_config(_config_dict(heartbeat_interval_seconds=value))


def test_load_config_from_disk(tmp_path):
    path = tmp_path / "runner-config.json"
    path.write_text(json.dumps(_config_dict()), encoding="utf-8")
    cfg = runner_config.load_config(path)
    assert cfg.task_id.startswith("1111")
    with pytest.raises(runner_config.ConfigError):
        runner_config.load_config(tmp_path / "missing.json")


def test_runner_loop_and_heartbeats():
    cfg = runner_config.parse_config(_config_dict(heartbeat_interval_seconds=1))
    beats = []
    now = {"t": 0.0}

    def fake_sleep(seconds):
        now["t"] += seconds

    runner = runner_main.Runner(
        cfg,
        send_heartbeat=lambda: beats.append(1),
        sleep=fake_sleep,
        clock=lambda: now["t"],
    )
    stats = runner.run(max_iterations=3)
    assert stats.iterations == 3
    assert stats.heartbeats >= 2  # 首轮 + 间隔后
    assert stats.heartbeat_failures == 0
    assert runner.exit_reason == "max_iterations"
    assert now["t"] == pytest.approx(2.0)


def test_heartbeat_failure_does_not_stop_runner():
    cfg = runner_config.parse_config(_config_dict(heartbeat_interval_seconds=0.01))

    def boom():
        raise runner_main.HeartbeatError("supervisor down")

    runner = runner_main.Runner(cfg, send_heartbeat=boom, sleep=lambda s: None)
    stats = runner.run(max_iterations=2)
    assert stats.heartbeat_failures >= 1
    assert stats.iterations == 2


def test_signal_requests_stop():
    cfg = runner_config.parse_config(_config_dict())
    runner = runner_main.Runner(cfg, send_heartbeat=lambda: None, sleep=lambda s: None)
    runner.request_stop("signal:15")
    stats = runner.run(max_iterations=10)
    assert stats.iterations == 0
    assert runner.exit_reason == "signal:15"


def test_supervisor_process_name():
    cfg = runner_config.parse_config(_config_dict())
    assert runner_main.supervisor_process_name(cfg) == (
        "runner_candidate_11111111-1111-4111-8111-111111111111"
    )


def test_http_client_reports_unreachable():
    client = runner_main.HttpControlClient("http://127.0.0.1:1", "t", timeout=0.2)
    with pytest.raises(runner_main.HeartbeatError):
        client.heartbeat(name="x")


def test_main_rejects_missing_token(tmp_path, monkeypatch):
    path = tmp_path / "runner-config.json"
    path.write_text(json.dumps(_config_dict()), encoding="utf-8")
    monkeypatch.delenv(runner_main.ENV_SUPERVISOR_TOKEN, raising=False)
    assert runner_main.main(["--config", str(path)]) == 2


def test_main_rejects_bad_config(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text("{}", encoding="utf-8")
    assert runner_main.main(["--config", str(path)]) == 2
