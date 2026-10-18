"""共享内存段管理（P3-02，决策 D10：只有 supervisor 可建/删段）。

两类段：

- **因子段**：覆盖式槽位表，表头与 Rust `factor_table.rs` 完全一致
  （`FSA1 | version=1 | slot_count | slot_size`，16B，小端）。
  写 flink 文件 `<dev_shm>/<name>`，内容为段名（hlib 读端据此打开）。
- **分数段**：追加帧，布局见 :mod:`app.scoring.segments`。

命名（§12.3）：`qsg_factors_<role>_<task_id>`、`qsg_score_<role>_<task_id>_<seq>`。

测试可用 `QSG_SHM_DIR` 指向临时目录；生产固定 `/dev/shm`。
"""

from __future__ import annotations

import logging
import mmap
import os
import re
import sqlite3
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from ..scoring import layout, segments

logger = logging.getLogger(__name__)

SHM_DIR_ENV = "QSG_SHM_DIR"
DEFAULT_SHM_DIR = "/dev/shm"

FACTOR_MAGIC = 0x46534131  # "FSA1"
FACTOR_VERSION = 1
FACTOR_HEADER_SIZE = 16
DEFAULT_SLOT_COUNT = 65536
DEFAULT_SLOT_SIZE = 1600

MAX_SEGMENT_BYTES = 8 * 1024 * 1024 * 1024  # 8GB 硬上限，防止误配置撑爆 /dev/shm

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_ROLES = ("main", "candidate")


class SegmentError(RuntimeError):
    """段创建/删除失败。"""


@dataclass(frozen=True)
class FactorSegment:
    name: str
    path: Path
    flink_path: Path
    size: int
    slot_count: int
    slot_size: int


@dataclass(frozen=True)
class ScoreSegment:
    name: str
    path: Path
    size: int
    capacity: int
    base_seq: int
    release_id: str


def shm_dir() -> Path:
    return Path(os.getenv(SHM_DIR_ENV, "").strip() or DEFAULT_SHM_DIR)


def _validate_name(name: str) -> str:
    if not _NAME_RE.match(name):
        raise SegmentError(f"非法段名：{name!r}")
    return name


def _validate_role(role: str) -> str:
    if role not in _ROLES:
        raise SegmentError(f"role 必须是 {_ROLES} 之一：{role!r}")
    return role


def factor_segment_name(role: str, task_id: str) -> str:
    return _validate_name(f"qsg_factors_{_validate_role(role)}_{task_id}")


def score_segment_name(role: str, task_id: str, seq: int) -> str:
    if seq < 1:
        raise SegmentError(f"seq 必须 >=1：{seq}")
    return _validate_name(f"qsg_score_{_validate_role(role)}_{task_id}_{seq}")


def _create_file(name: str, size: int) -> Path:
    if size <= 0 or size > MAX_SEGMENT_BYTES:
        raise SegmentError(f"段大小非法：{size}")
    base = shm_dir()
    base.mkdir(parents=True, exist_ok=True)
    path = base / name
    try:
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o666)
    except FileExistsError as exc:
        raise SegmentError(f"段已存在（拒绝覆盖）：{name}") from exc
    try:
        os.ftruncate(fd, size)
    except BaseException:
        os.close(fd)
        path.unlink(missing_ok=True)
        raise
    os.close(fd)
    return path


def create_factor_segment(
    *,
    role: str,
    task_id: str,
    slot_count: int = DEFAULT_SLOT_COUNT,
    slot_size: int = DEFAULT_SLOT_SIZE,
) -> FactorSegment:
    """创建因子段并初始化表头（调用方保证 task 已登记为候选/正式）。"""
    if slot_size <= 80 + 8:
        raise SegmentError(f"slot_size 过小：{slot_size}")
    name = factor_segment_name(role, task_id)
    size = FACTOR_HEADER_SIZE + slot_count * slot_size
    path = _create_file(name, size)
    with open(path, "r+b") as fh:
        with mmap.mmap(fh.fileno(), size) as mm:
            struct.pack_into("<IIII", mm, 0, FACTOR_MAGIC, FACTOR_VERSION, slot_count, slot_size)
            mm.flush()
    # flink 必须与段文件分开：hlib 读端从 flink 内容拿段 id，再打开 /dev/shm/<id>
    flink = layout.segment_metadata_dir() / f"{name}.flink"
    layout.write_json(
        layout.segment_metadata_dir() / f"{name}.json",
        {"name": name, "path": str(path), "size": size, "kind": "factor"},
    )
    flink.parent.mkdir(parents=True, exist_ok=True)
    flink.write_text(name, encoding="utf-8")
    return FactorSegment(
        name=name,
        path=path,
        flink_path=flink,
        size=size,
        slot_count=slot_count,
        slot_size=slot_size,
    )


def create_score_segment(
    *,
    role: str,
    task_id: str,
    seq: int,
    release_id: str,
    capacity: int = segments.SCORE_DEFAULT_CAPACITY,
    base_seq: int = 1,
    layout: int = segments.SCORE_LAYOUT_SLOT,
    conn: Optional[sqlite3.Connection] = None,
) -> ScoreSegment:
    """创建分数段并（可选）登记 `score_segments`。

    默认按槽位布局（`SCORE_LAYOUT_SLOT`）：每只股票固定一个槽位，段不会回绕，
    因此不需要运行期轮转。传 `layout=SCORE_LAYOUT_APPEND` 可建历史追加段（兼容用）。
    """
    header = segments.new_header(
        capacity=capacity, base_seq=base_seq, release_id=release_id, layout=layout
    )
    name = score_segment_name(role, task_id, seq)
    size = header.size
    path = _create_file(name, size)
    with open(path, "r+b") as fh:
        with mmap.mmap(fh.fileno(), size) as mm:
            mm.write(segments.pack_header(header))
            mm.flush()

    if conn is not None:
        from ..scoring.control_db import transaction

        try:
            with transaction(conn):
                # 段名对同一任务/角色是确定的：删除后重建（如失败重试）要复用
                # 同一行（`delete_segment` 只置 DELETED），否则会撞
                # `score_segments.segment_id` 的 UNIQUE 约束。
                conn.execute(
                    """INSERT INTO score_segments
                       (segment_id, task_id, release_id, role, shared_memory_name,
                        start_seq, capacity, status, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, 'ACTIVE',
                               strftime('%Y-%m-%dT%H:%M:%fZ','now'))
                       ON CONFLICT(segment_id) DO UPDATE SET
                           release_id = excluded.release_id,
                           role = excluded.role,
                           shared_memory_name = excluded.shared_memory_name,
                           start_seq = excluded.start_seq,
                           capacity = excluded.capacity,
                           status = 'ACTIVE',
                           closed_at = NULL""",
                    (name, task_id, release_id, role, name, base_seq, capacity),
                )
        except BaseException:
            # 登记失败时不要把半成品段留在共享内存目录（否则下次重试会因
            # “段已存在”而失败，且库里没有对应的 ACTIVE 行）。
            path.unlink(missing_ok=True)
            raise
    return ScoreSegment(
        name=name,
        path=path,
        size=size,
        capacity=capacity,
        base_seq=base_seq,
        release_id=release_id,
    )


def next_score_seq(task_id: str, *, role: str) -> int:
    """扫描目录得到下一个可用 seq（不依赖 DB，重启后仍连续）。"""
    prefix = f"qsg_score_{role}_{task_id}_"
    seqs = []
    for child in shm_dir().glob(f"{prefix}*"):
        suffix = child.name[len(prefix):]
        if suffix.isdigit():
            seqs.append(int(suffix))
    return max(seqs, default=0) + 1


def _validate_segment_path(path: Path) -> Path:
    base = shm_dir().resolve()
    resolved = Path(path).resolve()
    if resolved.parent != base:
        raise SegmentError(f"段路径越界：{path}")
    return resolved


def delete_segment(name: str, *, conn: Optional[sqlite3.Connection] = None) -> bool:
    """删除段与 flink；返回是否真的删除了文件。"""
    _validate_name(name)
    path = _validate_segment_path(shm_dir() / name)
    removed = False
    try:
        path.unlink()
        removed = True
    except FileNotFoundError:
        pass
    except PermissionError as exc:
        raise SegmentError(f"删除段失败（权限）：{name}") from exc
    for extra in (
        layout.segment_metadata_dir() / f"{name}.flink",
        layout.segment_metadata_dir() / f"{name}.json",
    ):
        extra.unlink(missing_ok=True)
    if conn is not None:
        from ..scoring.control_db import transaction

        with transaction(conn):
            conn.execute(
                "UPDATE score_segments SET status = 'DELETED', "
                "closed_at = strftime('%Y-%m-%dT%H:%M:%fZ','now') "
                "WHERE shared_memory_name = ? AND status != 'DELETED'",
                (name,),
            )
    logger.info("已删除共享内存段 %s（removed=%s）", name, removed)
    return removed


def delete_task_segments(
    task_id: str, *, role: Optional[str] = None, conn: Optional[sqlite3.Connection] = None
) -> list[str]:
    """删除某任务的全部段（正式段由调用方确认后再删）。"""
    roles = [_validate_role(role)] if role else list(_ROLES)
    removed: list[str] = []
    for r in roles:
        for prefix in (f"qsg_factors_{r}_{task_id}", f"qsg_score_{r}_{task_id}_"):
            for child in sorted(shm_dir().glob(f"{prefix}*")):
                if delete_segment(child.name, conn=conn):
                    removed.append(child.name)
    return removed


def segment_metadata(segment: FactorSegment | ScoreSegment) -> dict:
    return {
        "name": segment.name,
        "path": str(segment.path),
        "size": segment.size,
    }


def write_metadata(segment: FactorSegment | ScoreSegment) -> Path:
    """在 runtime/segments/ 留一份元数据（审计用，段本身随后可能被删）。"""
    target = layout.segment_metadata_dir() / f"{segment.name}.json"
    layout.write_json(target, segment_metadata(segment))
    return target
