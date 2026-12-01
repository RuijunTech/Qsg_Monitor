"""因子信号目录扫描：`resolve_signal_paths` / `scan_signal_dir`。

约定（见 `app/quote/signal_ingest.py` 与 `service/signals/README.md`）：
- 配置是目录 → 扫 `*.so`；是逗号串 → 原样返回（兼容旧配置）。
- 扫描结果**有序**：先按 `FACTOR_NAMES` 顺序放契约因子，其余可插拔因子按文件名排序追加。
- `*_training.so` 永不进实时链路。
"""

from pathlib import Path

from app.quote.signal_ingest import (
    _signal_name_of,
    resolve_signal_paths,
    scan_signal_dir,
)

NAMES = ("limit_up_time", "limit_up_amount", "auction_metrics_0920")


def _touch(directory: Path, *names: str) -> None:
    for name in names:
        (directory / name).write_bytes(b"")


def _basenames(paths: list[str]) -> list[str]:
    return [Path(p).name for p in paths]


def test_name_parsing():
    assert _signal_name_of(Path("liblimit_up_cancel_signal.so")) == "limit_up_cancel"
    assert _signal_name_of(Path("libauction_metrics_0920_signal.so")) == "auction_metrics_0920"
    # 非 lib 前缀 / 非 _signal 后缀也能识别
    assert _signal_name_of(Path("libfoo.so")) == "foo"
    assert _signal_name_of(Path("libbar_signal.so")) == "bar"


def test_scan_orders_contract_factors_first_then_extras(tmp_path: Path):
    # 故意用乱序 + 一个可插拔因子 + 一个训练件
    _touch(
        tmp_path,
        "liblimit_up_cancel_count_signal.so",   # 可插拔（不在 NAMES）
        "libauction_metrics_0920_signal.so",
        "liblimit_up_amount_signal.so",
        "liblimit_up_time_signal.so",
        "liblimit_up_cancel_signal_training.so",
    )

    got = _basenames(scan_signal_dir(tmp_path, NAMES))

    assert got == [
        "liblimit_up_time_signal.so",              # 按 NAMES 顺序
        "liblimit_up_amount_signal.so",
        "libauction_metrics_0920_signal.so",
        "liblimit_up_cancel_count_signal.so",      # 可插拔排最后
    ]
    assert "liblimit_up_cancel_signal_training.so" not in got


def test_scan_ignores_non_so_and_dirs(tmp_path: Path):
    _touch(tmp_path, "liblimit_up_time_signal.so", "lib.rs", "README.md")
    (tmp_path / "sub.so").mkdir()

    assert _basenames(scan_signal_dir(tmp_path, NAMES)) == ["liblimit_up_time_signal.so"]


def test_scan_missing_dir_raises(tmp_path: Path):
    try:
        scan_signal_dir(tmp_path / "nope", NAMES)
    except FileNotFoundError as exc:
        assert "因子信号目录不存在" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("目录不存在时应抛 FileNotFoundError")


def test_resolve_dir_vs_comma_list(tmp_path: Path):
    _touch(tmp_path, "liblimit_up_time_signal.so", "liblimit_up_cancel_count_signal.so")

    # 目录 → 扫目录
    assert _basenames(resolve_signal_paths(str(tmp_path), factor_names=NAMES)) == [
        "liblimit_up_time_signal.so",
        "liblimit_up_cancel_count_signal.so",
    ]
    # 逗号串 → 原样（旧配置零迁移）
    raw = "/a/libx_signal.so,/b/liby_signal.so"
    assert resolve_signal_paths(raw, factor_names=NAMES) == raw.split(",")
    # 单个文件路径（不是目录）→ 原样
    single = str(tmp_path / "liblimit_up_time_signal.so")
    assert resolve_signal_paths(single, factor_names=NAMES) == [single]


def test_resolve_empty_uses_default_dir(tmp_path: Path):
    _touch(tmp_path, "liblimit_up_amount_signal.so")
    assert _basenames(
        resolve_signal_paths("", factor_names=NAMES, default_dir=tmp_path)
    ) == ["liblimit_up_amount_signal.so"]
    # 空配置且默认目录不存在 → 空列表（由调用方降级）
    assert resolve_signal_paths("", factor_names=NAMES, default_dir=tmp_path / "nope") == []


def test_repo_signals_dir_contains_all_contract_factors():
    """仓库信号目录必须能覆盖 8 个契约因子（防止漏拷 .so）。

    `score_so/` 下现在按批次分子目录（`train/`、`live/`、`1130/` …），
    所以递归扫子目录：只要**某个**构建目录能凑齐 8 支契约因子就算通过。
    """
    from app.quote.signal_ingest import _FACTOR_SIGNAL_NAMES, SIGNALS_DIR

    if not SIGNALS_DIR.is_dir():  # 交付机可能未放置 .so
        return
    per_dir: dict[Path, set[str]] = {}
    for path in SIGNALS_DIR.rglob("*.so"):
        per_dir.setdefault(path.parent, set()).add(_signal_name_of(path))
    if not per_dir:  # 目录在但还没拷 .so（开发机常见）：不判死
        return
    best = max(per_dir.values(), key=len)
    covered = [d for d, names in per_dir.items() if all(n in names for n in _FACTOR_SIGNAL_NAMES)]
    assert covered, (
        f"{SIGNALS_DIR} 下没有任何子目录能覆盖契约因子 .so"
        f"（现有目录/信号数：{ {str(p.relative_to(SIGNALS_DIR)): len(n) for p, n in sorted(per_dir.items())} }；"
        f"最多的一批缺 {[n for n in _FACTOR_SIGNAL_NAMES if n not in best]}）"
    )
