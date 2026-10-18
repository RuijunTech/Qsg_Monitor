"""P2-03：上传文件名 → 因子名映射。"""

import pytest

from app.scoring import aliases
from app.scoring.contracts import FACTOR_COUNT, FACTOR_NAMES


def test_initial_aliases_cover_all_factors(control_conn):
    for entry in aliases.initial_aliases():
        aliases.register_alias(control_conn, **entry)
    rows = aliases.list_aliases(control_conn)
    assert len(rows) == FACTOR_COUNT
    assert {r.factor_name for r in rows} == set(FACTOR_NAMES)
    assert aliases.resolve_alias(control_conn, "liblimit_up_time_signal.so").factor_name == "limit_up_time"


def test_unknown_filename_rejected(control_conn):
    with pytest.raises(aliases.UnknownUploadFile):
        aliases.resolve_alias(control_conn, "whatever.so")


def test_disabled_alias_rejected(control_conn):
    aliases.register_alias(control_conn, filename="a.so", factor_name=FACTOR_NAMES[0])
    aliases.set_alias_enabled(control_conn, "a.so", False)
    assert aliases.get_alias(control_conn, "a.so").enabled is False
    with pytest.raises(aliases.UnknownUploadFile):
        aliases.resolve_alias(control_conn, "a.so")
    assert aliases.list_aliases(control_conn, enabled_only=True) == []


def test_duplicate_factor_name_rejected(control_conn):
    aliases.register_alias(control_conn, filename="a.so", factor_name=FACTOR_NAMES[0])
    with pytest.raises(aliases.AliasError):
        aliases.register_alias(control_conn, filename="b.so", factor_name=FACTOR_NAMES[0])


def test_reregister_same_filename_updates(control_conn):
    aliases.register_alias(control_conn, filename="a.so", factor_name=FACTOR_NAMES[0])
    updated = aliases.register_alias(
        control_conn, filename="a.so", factor_name=FACTOR_NAMES[1], abi_version=2
    )
    assert updated.factor_name == FACTOR_NAMES[1]
    assert updated.abi_version == 2
    assert len(aliases.list_aliases(control_conn)) == 1


@pytest.mark.parametrize(
    "filename", ["", " dir/a.so", "dir/a.so", "a\\b.so", "..", "a.SO", "a.so.exe"]
)
def test_bad_filename_rejected(control_conn, filename):
    with pytest.raises(aliases.AliasError):
        aliases.register_alias(control_conn, filename=filename, factor_name=FACTOR_NAMES[0])


def test_unknown_factor_name_rejected(control_conn):
    with pytest.raises(aliases.AliasError):
        aliases.register_alias(control_conn, filename="a.so", factor_name="not_a_factor")


def test_bad_abi_version_rejected(control_conn):
    with pytest.raises(aliases.AliasError):
        aliases.register_alias(
            control_conn, filename="a.so", factor_name=FACTOR_NAMES[0], abi_version=0
        )


def test_delete_alias(control_conn):
    aliases.register_alias(control_conn, filename="a.so", factor_name=FACTOR_NAMES[0])
    aliases.delete_alias(control_conn, "a.so")
    assert aliases.get_alias(control_conn, "a.so") is None
