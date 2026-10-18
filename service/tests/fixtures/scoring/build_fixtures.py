"""打分链路测试夹具（任务 P2-01）：构造可控的因子 `.so` 与算法 `.pyz`。

用途：阶段二~四的失败路径测试（ABI 不兼容、哈希不符、入口错误、输出为空、
预测崩溃）需要**确定性**的二进制件，不能依赖真实 `limit_up.pyz`。

两个构造函数的产物都是确定性的（同样的入参 → 同样的字节 → 同样的 SHA-256），
因此可以直接在断言里比较哈希。

注意：这里生成的 `.so` 只是 ABI 探针替身（导出 `qsg_abi_version` /
`qsg_factor_name` / `qsg_fixture_output`），**不是**真实 hlib Signal 插件；
真实 ABI 校验由 P2-04 的 Rust 校验 bin 负责。
"""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import zipfile
from pathlib import Path

#: `.pyz` 夹具的行为模式。
SCORE_MODES = ("ok", "empty", "crash", "bad_entry", "no_model")

_CC = ("cc", "gcc", "clang")

_FACTOR_SO_TEMPLATE = """\
/* 测试夹具：因子 ABI 探针替身（由 build_fixtures.py 生成） */
#include <stdint.h>

const char *qsg_abi_version(void) {{ return "{abi}"; }}
const char *qsg_factor_name(void) {{ return "{name}"; }}
double qsg_fixture_output(void) {{ return {value}; }}
"""

#: 真实 hlib C ABI 4 函数的替身（P2-04 校验 bin 用）。
_ABI_SO_TEMPLATE = """\
/* 测试夹具：hlib Signal C ABI 替身（由 build_fixtures.py 生成） */
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

static int g_alive = 0;

const char *create_signal_factory(const char *params_json) {{
    (void)params_json;
    g_alive = 1;
    return "fixture-factory";
}}

void *factory_create_signal(const char *factory) {{
    (void)factory;
    return malloc(8);
}}

void destroy_signal_factory(const char *factory) {{
    (void)factory;
    g_alive = 0;
}}

void destroy_signal(void *signal) {{
    free(signal);
}}
{abi_function}"""

_ABI_FUNCTION = """\
uint32_t hlib_signal_abi_version(void) {{
    return {abi};
}}
"""

# 包入口按 mode 生成：坏入口模式故意不定义 load_model。
_SCORE_PKG_TEMPLATE = '''\
"""打分夹具包（mode={mode}）。"""

import pandas as pd

MODE = {mode!r}
OUTPUT_COLUMNS = ["prob_limit_close", "next_open_to_limit_rank"]


class FixtureModel:
    def __init__(self, model_path):
        self.model_path = model_path

    def contract(self):
        return {{
            "input_schema_version": 4,
            "output_schema_version": 1,
            "entry": "limit_up:load_model",
            "model_path": self.model_path,
            "outputs": list(OUTPUT_COLUMNS),
        }}

    def predict(self, factors, skip_invalid=False, return_fold_probs=False):
        if MODE == "crash":
            raise RuntimeError("fixture predict crash")
        if MODE == "empty":
            return pd.DataFrame({{c: [] for c in OUTPUT_COLUMNS}})
        rows = len(factors) if hasattr(factors, "__len__") else 0
        return pd.DataFrame(
            {{
                "prob_limit_close": [0.5 + 0.01 * i for i in range(rows)],
                "next_open_to_limit_rank": [float(i + 1) for i in range(rows)],
            }}
        )


{load_model_def}
'''

_LOAD_MODEL_DEF = '''\
def load_model(model_path):
    if MODE == "no_model":
        raise FileNotFoundError(f"fixture: 缺少模型目录 {{model_path}}")
    return FixtureModel(model_path)
'''

_SCORE_MAIN_TEMPLATE = '''\
"""夹具 `.pyz` 入口：python fixture.pyz [--validate-only] [--demo-rows N]。"""

import argparse
import json

import limit_up


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--validate-only", action="store_true")
    parser.add_argument("--demo-rows", type=int, default=2)
    args = parser.parse_args()

    model = limit_up.load_model("model")
    if args.validate_only:
        print(json.dumps({"ok": True, "contract": model.contract()}, sort_keys=True))
        return
    frame = model.predict([{}] * args.demo_rows, skip_invalid=True)
    print(
        json.dumps(
            {
                "rows": len(frame),
                "columns": list(frame.columns),
                "scores": [float(v) for v in frame["prob_limit_close"]],
            },
            sort_keys=True,
        )
    )


main()
'''

_MODEL_MANIFEST = '{"version": 1, "note": "test fixture model"}\n'


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_deterministic_zip(dest: Path, files: dict[str, str]) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in sorted(files):
            info = zipfile.ZipInfo(name, date_time=(2020, 1, 1, 0, 0, 0))
            info.external_attr = 0o644 << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, files[name])


def build_factor_so(
    dest: str | Path,
    factor_name: str,
    *,
    abi_version: int = 1,
    value: float = 0.5,
    abi_symbols: bool = False,
    hlib_abi_version: int | None = 1,
) -> Path:
    """编译一个因子 `.so` 夹具，返回产物路径。

    - `abi_symbols=False`（默认）：探针替身，导出 `qsg_abi_version` 等自定义符号，
      只能验证"文件是合法 `.so`"，不能通过校验 bin 的符号检查；
    - `abi_symbols=True`：导出真实 hlib C ABI 4 函数（+ `hlib_signal_abi_version`），
      用于 P2-04 校验 bin 的正向用例；`hlib_abi_version=None` 时省略 ABI 导出。

    需要本机有 C 编译器（`cc` / `gcc` / `clang`），否则抛 `RuntimeError`。
    """
    compiler = next((c for c in _CC if shutil.which(c)), None)
    if compiler is None:
        raise RuntimeError("构造因子夹具需要 C 编译器（cc/gcc/clang）")

    target = Path(dest)
    target.parent.mkdir(parents=True, exist_ok=True)
    source = target.with_suffix(".c")
    if abi_symbols:
        abi_function = "" if hlib_abi_version is None else _ABI_FUNCTION.format(abi=hlib_abi_version)
        source.write_text(_ABI_SO_TEMPLATE.format(abi_function=abi_function), encoding="utf-8")
    else:
        source.write_text(
            _FACTOR_SO_TEMPLATE.format(abi=abi_version, name=factor_name, value=value),
            encoding="utf-8",
        )
    try:
        subprocess.run(
            [
                compiler,
                "-shared",
                "-fPIC",
                "-O1",
                "-o",
                str(target),
                str(source),
            ],
            check=True,
            capture_output=True,
        )
    finally:
        source.unlink(missing_ok=True)
    return target


def build_score_pyz(
    dest: str | Path,
    *,
    mode: str = "ok",
    with_model_dir: bool = True,
) -> Path:
    """构造确定性 `.pyz`（zipapp），返回产物路径。

    `mode` 见 :data:`SCORE_MODES`；`bad_entry` 时包内不定义 `load_model`。
    """
    if mode not in SCORE_MODES:
        raise ValueError(f"未知夹具模式：{mode}（可选 {SCORE_MODES}）")

    files: dict[str, str] = {
        "limit_up/__init__.py": _SCORE_PKG_TEMPLATE.format(
            mode=mode,
            load_model_def="" if mode == "bad_entry" else _LOAD_MODEL_DEF,
        ),
        "__main__.py": _SCORE_MAIN_TEMPLATE,
    }
    if with_model_dir:
        files["model/manifest.json"] = _MODEL_MANIFEST

    target = Path(dest)
    _write_deterministic_zip(target, files)
    return target
