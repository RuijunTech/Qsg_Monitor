"""`runner-config.json` 读取与校验（设计 §5.3）。

配置文件由 supervisor 生成且**不可变**：Runner 只读，运行期不写回。
未知字段一律报错，避免 supervisor 与 Runner 版本漂移时静默忽略新配置。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROLES = ("main", "candidate")

REQUIRED_FIELDS = (
    "task_id",
    "release_id",
    "role",
    "algorithm_path",
    "expanded_path",
    "factor_shared_memory",
    "score_shared_memory",
    "score_segment_id",
    "input_schema_version",
    "output_schema_version",
    "log_path",
    "heartbeat_interval_seconds",
)
OPTIONAL_FIELDS = ("strategy_id", "score_capacity", "score_base_seq", "trade_date")
ALL_FIELDS = frozenset(REQUIRED_FIELDS + OPTIONAL_FIELDS)


class ConfigError(ValueError):
    """配置缺失/字段非法。"""


@dataclass(frozen=True)
class RunnerConfig:
    task_id: str
    release_id: str
    role: str
    algorithm_path: Path
    expanded_path: Path
    factor_shared_memory: str
    score_shared_memory: str
    score_segment_id: str
    input_schema_version: int
    output_schema_version: int
    log_path: Path
    heartbeat_interval_seconds: float
    strategy_id: str = "limit_up"
    score_capacity: int = 65536
    score_base_seq: int = 1
    trade_date: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "release_id": self.release_id,
            "role": self.role,
            "algorithm_path": str(self.algorithm_path),
            "expanded_path": str(self.expanded_path),
            "factor_shared_memory": self.factor_shared_memory,
            "score_shared_memory": self.score_shared_memory,
            "score_segment_id": self.score_segment_id,
            "input_schema_version": self.input_schema_version,
            "output_schema_version": self.output_schema_version,
            "log_path": str(self.log_path),
            "heartbeat_interval_seconds": self.heartbeat_interval_seconds,
            "strategy_id": self.strategy_id,
            "score_capacity": self.score_capacity,
            "score_base_seq": self.score_base_seq,
            "trade_date": self.trade_date,
        }


def _require_str(data: dict, key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{key} 必须是非空字符串")
    return value


def _require_int(data: dict, key: str, *, minimum: int = 0) -> int:
    value = data.get(key)
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise ConfigError(f"{key} 必须是 >= {minimum} 的整数")
    return value


def parse_config(data: Any) -> RunnerConfig:
    if not isinstance(data, dict):
        raise ConfigError("配置必须是 JSON 对象")
    unknown = set(data) - ALL_FIELDS
    if unknown:
        raise ConfigError(f"未知配置字段：{', '.join(sorted(unknown))}")
    missing = [k for k in REQUIRED_FIELDS if k not in data]
    if missing:
        raise ConfigError(f"缺少配置字段：{', '.join(missing)}")

    role = _require_str(data, "role")
    if role not in ROLES:
        raise ConfigError(f"role 必须是 {ROLES} 之一：{role!r}")
    heartbeat = data.get("heartbeat_interval_seconds")
    if not isinstance(heartbeat, (int, float)) or isinstance(heartbeat, bool) or heartbeat <= 0:
        raise ConfigError("heartbeat_interval_seconds 必须是正数")

    input_version = _require_int(data, "input_schema_version", minimum=1)
    output_version = _require_int(data, "output_schema_version", minimum=1)

    return RunnerConfig(
        task_id=_require_str(data, "task_id"),
        release_id=_require_str(data, "release_id"),
        role=role,
        algorithm_path=Path(_require_str(data, "algorithm_path")),
        expanded_path=Path(_require_str(data, "expanded_path")),
        factor_shared_memory=_require_str(data, "factor_shared_memory"),
        score_shared_memory=_require_str(data, "score_shared_memory"),
        score_segment_id=_require_str(data, "score_segment_id"),
        input_schema_version=input_version,
        output_schema_version=output_version,
        log_path=Path(_require_str(data, "log_path")),
        heartbeat_interval_seconds=float(heartbeat),
        strategy_id=str(data.get("strategy_id") or "limit_up"),
        score_capacity=_require_int(data, "score_capacity", minimum=1)
        if "score_capacity" in data
        else 65536,
        score_base_seq=_require_int(data, "score_base_seq", minimum=1)
        if "score_base_seq" in data
        else 1,
        trade_date=_require_int(data, "trade_date", minimum=0)
        if "trade_date" in data
        else 0,
    )


def load_config(path: str | Path) -> RunnerConfig:
    config_path = Path(path)
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"配置文件不存在：{config_path}") from exc
    except json.JSONDecodeError as exc:
        raise ConfigError(f"配置文件不是合法 JSON：{config_path}：{exc}") from exc
    return parse_config(raw)
