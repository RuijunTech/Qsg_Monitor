"""邮件通知持久化设置：发件邮箱 / SMTP / 授权码 / 每日发送计划列表。

- 授权码（SMTP password）**不以明文落盘，也不在接口返回**：落盘用 Fernet 加密
  （密钥由 ``QSG_NOTIFY_SECRET`` 或 ``JWT_SECRET`` 经 SHA-256 派生）；
  ``GET`` 只返回 ``has_password``；更新时 ``password`` 传空 = 保留旧值。
- 每日发送计划 ``schedules``：每项 = 时间 + 收件人 + 是否启用 + 备注，可配多个
  （例如 14:30 先发自己自查、15:00 再正式发客户）。
- 兼容旧配置：单 ``schedule_time/recipients/enabled`` 格式读入时自动迁移成一条计划。
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import threading
import uuid
from pathlib import Path

from cryptography.fernet import Fernet

logger = logging.getLogger(__name__)

SETTINGS_ENV = "QSG_NOTIFY_SETTINGS"
DEFAULT_SMTP_HOST = "smtp.qq.com"
DEFAULT_SMTP_PORT = 465
DEFAULT_SCHEDULE_TIME = "15:00"

_lock = threading.Lock()


def settings_path() -> Path:
    """设置文件路径：``QSG_NOTIFY_SETTINGS`` 显式覆盖，否则落在 immutable 库同目录。"""
    explicit = os.getenv(SETTINGS_ENV, "").strip()
    if explicit:
        return Path(explicit)
    immutable = os.getenv("IMMUTABLE_DB", "/nas/qsg_monitor/state/immutable.db")
    return Path(immutable).parent / "notify_settings.json"


def _fernet() -> Fernet:
    secret = os.getenv("QSG_NOTIFY_SECRET", "").strip() or os.getenv("JWT_SECRET", "change-me")
    key = hashlib.sha256(secret.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def _read_raw() -> dict:
    path = settings_path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return _migrate(data if isinstance(data, dict) else {})
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("notify: 读取设置失败 %s: %s", path, exc)
        return {}


def _write_raw(data: dict) -> None:
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    logger.info("notify: 设置已写入 %s", path)


def _decrypt(token: str) -> str:
    if not token:
        return ""
    try:
        return _fernet().decrypt(token.encode("utf-8")).decode("utf-8")
    except Exception as exc:  # noqa: BLE001 - 密钥不匹配/密文损坏时降级为空
        logger.warning("notify: 授权码解密失败: %s", exc)
        return ""


def _encrypt(value: str) -> str:
    if not value:
        return ""
    return _fernet().encrypt(value.encode("utf-8")).decode("utf-8")


def _migrate(raw: dict) -> dict:
    """把旧单计划字段迁移成 ``schedules`` 列表（幂等）。"""
    if "schedules" in raw:
        return raw
    recipients = raw.get("recipients") or []
    if isinstance(recipients, str):
        recipients = [x.strip() for x in recipients.split(",") if x.strip()]
    recipients = [str(x) for x in recipients]
    raw["schedules"] = (
        [
            {
                "id": "legacy",
                "time": raw.get("schedule_time") or DEFAULT_SCHEDULE_TIME,
                "recipients": recipients,
                "enabled": bool(raw.get("enabled", False)),
                "label": "",
            }
        ]
        if recipients
        else []
    )
    return raw


def normalize_schedules(items: list[dict]) -> list[dict]:
    """规范化计划列表：补 id、去重、按时间排序；保留调用方传入的稳定 id。"""
    result: list[dict] = []
    seen: set[str] = set()
    for item in items or []:
        time = str(item.get("time") or "").strip()
        if not time:
            continue
        recipients = item.get("recipients") or []
        if isinstance(recipients, str):
            recipients = [x.strip() for x in recipients.split(",") if x.strip()]
        recipients = [str(x).strip() for x in recipients if str(x).strip()]
        sched_id = str(item.get("id") or "").strip()
        if not sched_id or sched_id in seen:
            sched_id = uuid.uuid4().hex[:8]
        seen.add(sched_id)
        result.append(
            {
                "id": sched_id,
                "time": time,
                "recipients": recipients,
                "enabled": bool(item.get("enabled", True)),
                "label": str(item.get("label") or "").strip(),
            }
        )
    result.sort(key=lambda s: s["time"])
    return result


def load() -> dict:
    """公开视图（接口返回用）：不含授权码明文，仅 ``has_password``。"""
    raw = _read_raw()
    schedules = normalize_schedules(raw.get("schedules") or [])
    return {
        "sender_email": raw.get("sender_email") or "",
        "smtp_host": raw.get("smtp_host") or DEFAULT_SMTP_HOST,
        "smtp_port": int(raw.get("smtp_port") or DEFAULT_SMTP_PORT),
        "has_password": bool(raw.get("smtp_password_enc")),
        "schedules": schedules,
    }


def load_secret() -> dict:
    """内部视图：额外携带解密后的授权码 ``password``（仅发送邮件时用）。"""
    raw = _read_raw()
    data = load()
    data["password"] = _decrypt(raw.get("smtp_password_enc") or "")
    return data


def save(
    *,
    sender_email: str,
    smtp_host: str,
    smtp_port: int,
    schedules: list[dict],
    password: str | None,
) -> dict:
    with _lock:
        raw = _read_raw()
        raw["sender_email"] = (sender_email or "").strip()
        raw["smtp_host"] = (smtp_host or "").strip() or DEFAULT_SMTP_HOST
        raw["smtp_port"] = int(smtp_port)
        raw["schedules"] = normalize_schedules(schedules)
        if password is not None and password.strip():
            raw["smtp_password_enc"] = _encrypt(password.strip())
        _write_raw(raw)
    return load()
