"""P1-08：部署初始化命令（校验 → 构建 release → 登记别名 → 写 runtime_state）。"""

import json

import pytest

from app.scoring import aliases, init_release, runtime_state, validator
from app.scoring.control_db import table_names
from app.scoring.contracts import FACTOR_NAMES
from fixtures.scoring.build_fixtures import build_factor_so, build_score_pyz

needs_validator = pytest.mark.skipif(
    not __import__("pathlib").Path(
        str(validator.find_validator_binary())
    ).exists(),
    reason="qsg-factor-validate 未构建",
)


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("QSG_SCORING_RUNTIME_DIR", str(tmp_path / "runtime"))


def _factors_dir(tmp_path):
    directory = tmp_path / "factors"
    directory.mkdir(exist_ok=True)
    for name in FACTOR_NAMES:
        build_factor_so(
            directory / f"lib{name}_signal.so",
            name,
            abi_symbols=True,
            hlib_abi_version=1,
        )
    return directory


def _pyz(tmp_path):
    return build_score_pyz(tmp_path / "limit_up.pyz", mode="ok")


def _init(control_conn, tmp_path, **kwargs):
    return init_release.init_initial_release(
        control_conn,
        factors_dir=_factors_dir(tmp_path),
        pyz_path=_pyz(tmp_path),
        created_by="ops",
        **kwargs,
    )


@needs_validator
def test_happy_path(control_conn, tmp_path):
    result = _init(control_conn, tmp_path)
    state = runtime_state.get_runtime_state(control_conn)
    assert state.actual_release_id == result.release_id
    assert state.active_factor_segment == init_release.FACTOR_SEGMENT_INITIAL
    assert state.active_score_segment == init_release.SCORE_SEGMENT_INITIAL
    assert state.activation_seq == 1
    row = control_conn.execute(
        "SELECT * FROM releases WHERE release_id = ?", (result.release_id,)
    ).fetchone()
    assert row["created_by"] == "ops"
    assert len(aliases.list_aliases(control_conn)) == len(FACTOR_NAMES)
    assert len(result.aliases) == len(FACTOR_NAMES)


@needs_validator
def test_second_run_requires_force(control_conn, tmp_path):
    _init(control_conn, tmp_path)
    with pytest.raises(init_release.InitReleaseError):
        _init(control_conn, tmp_path)
    again = _init(control_conn, tmp_path, force=True)
    assert runtime_state.get_runtime_state(control_conn).actual_release_id == again.release_id
    assert len(control_conn.execute("SELECT * FROM releases").fetchall()) == 2


@needs_validator
def test_dry_run_writes_nothing(control_conn, tmp_path):
    result = _init(control_conn, tmp_path, dry_run=True)
    assert result.dry_run is True
    assert control_conn.execute("SELECT COUNT(*) c FROM releases").fetchone()["c"] == 0
    assert runtime_state.get_runtime_state(control_conn).actual_release_id is None
    # 别名是幂等补种，dry-run 也会补齐（但不建 release、不写 runtime_state）
    assert len(aliases.list_aliases(control_conn)) == len(FACTOR_NAMES)


@needs_validator
def test_missing_factor_file(control_conn, tmp_path):
    directory = _factors_dir(tmp_path)
    (directory / f"lib{FACTOR_NAMES[0]}_signal.so").unlink()
    with pytest.raises(init_release.InitReleaseError) as exc:
        init_release.init_initial_release(
            control_conn, factors_dir=directory, pyz_path=_pyz(tmp_path), created_by="ops"
        )
    assert "缺少因子文件" in str(exc.value)


@needs_validator
def test_invalid_so_rejected(control_conn, tmp_path):
    directory = _factors_dir(tmp_path)
    build_factor_so(directory / f"lib{FACTOR_NAMES[0]}_signal.so", FACTOR_NAMES[0])
    with pytest.raises(init_release.InitReleaseError) as exc:
        init_release.init_initial_release(
            control_conn, factors_dir=directory, pyz_path=_pyz(tmp_path), created_by="ops"
        )
    assert "校验失败" in str(exc.value)


@needs_validator
def test_invalid_pyz_rejected(control_conn, tmp_path):
    pyz_path = build_score_pyz(tmp_path / "limit_up.pyz", mode="empty")
    with pytest.raises(init_release.InitReleaseError) as exc:
        init_release.init_initial_release(
            control_conn,
            factors_dir=_factors_dir(tmp_path),
            pyz_path=pyz_path,
            created_by="ops",
        )
    assert "`.pyz` 校验失败" in str(exc.value)


@needs_validator
def test_unknown_factor_file_rejected(control_conn, tmp_path):
    directory = _factors_dir(tmp_path)
    build_factor_so(directory / "random.so", "random", abi_symbols=True)
    with pytest.raises(init_release.InitReleaseError) as exc:
        init_release.init_initial_release(
            control_conn, factors_dir=directory, pyz_path=_pyz(tmp_path), created_by="ops"
        )
    assert "未登记" in str(exc.value)


@needs_validator
def test_cli_dry_run(control_conn, tmp_path, capsys):
    factors = _factors_dir(tmp_path)
    pyz_path = _pyz(tmp_path)
    code = init_release.main(
        [
            "--factors-dir",
            str(factors),
            "--pyz",
            str(pyz_path),
            "--created-by",
            "ops",
            "--dry-run",
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    assert table_names(control_conn)
