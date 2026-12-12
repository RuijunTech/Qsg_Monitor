"""邮件通知管理端点（`/admin/notify`）：配置 + 手动测试发送。

授权码：`GET` 只返回 ``has_password``；`PUT` 的 ``password`` 传空 = 保留旧值。
每日发送计划：``schedules`` 列表，每项 = 时间 + 收件人 + 启用开关 + 备注。
所有端点沿用 ``require_admin``（与 `/admin/scoring` 同口径）。
"""

from __future__ import annotations

import re

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..auth.schemas import TokenPayload
from ..board.sources import today as board_today
from ..scoring.auth import require_admin
from . import mailer, render, scheduler, settings

router = APIRouter(prefix="/admin/notify", tags=["notify"])

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def _clean_recipients(recipients: list[str]) -> list[str]:
    cleaned = [str(r).strip() for r in (recipients or []) if str(r).strip()]
    invalid = [r for r in cleaned if not _EMAIL_RE.match(r)]
    if invalid:
        raise HTTPException(status_code=400, detail=f"收件人邮箱格式错误：{', '.join(invalid)}")
    return cleaned


class ScheduleIn(BaseModel):
    id: str | None = None  # 服务端已有计划带 id；新增计划可省略
    time: str = "15:00"
    recipients: list[str] = Field(default_factory=list)
    enabled: bool = True
    label: str = ""


class SettingsUpdate(BaseModel):
    sender_email: str = ""
    smtp_host: str = "smtp.qq.com"
    smtp_port: int = 465
    schedules: list[ScheduleIn] = Field(default_factory=list)
    password: str | None = None  # 空 = 保留旧授权码


class TestSendRequest(BaseModel):
    date: str | None = None  # 缺省 = 今天（Asia/Shanghai）
    schedule_id: str | None = None  # 发给某个已保存计划
    recipients: list[str] | None = None  # 或直接给收件人列表（表单里的行）


@router.get("/settings")
def get_settings(user: TokenPayload = Depends(require_admin)) -> dict:
    """读取通知配置；**不含授权码明文**，只返回 ``has_password``。"""
    return settings.load()


@router.put("/settings")
def update_settings(
    req: SettingsUpdate, user: TokenPayload = Depends(require_admin)
) -> dict:
    """更新通知配置；``password`` 为空时保留旧授权码。"""
    sender = (req.sender_email or "").strip()
    if sender and not _EMAIL_RE.match(sender):
        raise HTTPException(status_code=400, detail="发件邮箱格式错误")
    if not 0 < req.smtp_port < 65536:
        raise HTTPException(status_code=400, detail="SMTP 端口非法")

    schedules: list[dict] = []
    for item in req.schedules:
        if not _TIME_RE.match(item.time or ""):
            raise HTTPException(status_code=400, detail=f"发送时间格式错误：{item.time}（需为 HH:MM）")
        schedules.append(
            {
                "id": item.id,
                "time": item.time,
                "recipients": _clean_recipients(item.recipients),
                "enabled": item.enabled,
                "label": item.label,
            }
        )

    saved = settings.save(
        sender_email=sender,
        smtp_host=(req.smtp_host or "").strip(),
        smtp_port=req.smtp_port,
        schedules=schedules,
        password=req.password,
    )
    # 计划列表可能变了：唤醒调度循环，立即重读并重算下一个发送时刻。
    scheduler.wake_scheduler()
    return saved


@router.post("/test-send")
def test_send(
    req: TestSendRequest, user: TokenPayload = Depends(require_admin)
) -> dict:
    """手动发送一次当日（或指定日）看板邮件，用于测试。

    收件人按优先级取：``recipients`` > ``schedule_id`` > 所有已保存计划的并集。
    不要求 ``enabled=True``（测试通常发生在启用前）；但发件邮箱/授权码必须已配置。
    """
    date = (req.date or "").strip() or board_today()
    if not (len(date) == 8 and date.isdigit()):
        raise HTTPException(status_code=400, detail="date 需为 YYYYMMDD")

    cfg = settings.load_secret()
    if not cfg.get("sender_email"):
        raise HTTPException(status_code=400, detail="请先配置发件邮箱")
    if not cfg.get("password"):
        raise HTTPException(status_code=400, detail="请先配置授权码")

    if req.recipients is not None:
        recipients = _clean_recipients(req.recipients)
    elif req.schedule_id:
        schedule = next(
            (s for s in cfg.get("schedules") or [] if s.get("id") == req.schedule_id),
            None,
        )
        if schedule is None:
            raise HTTPException(status_code=404, detail="发送计划不存在")
        recipients = schedule.get("recipients") or []
    else:
        seen: list[str] = []
        for schedule in cfg.get("schedules") or []:
            for recipient in schedule.get("recipients") or []:
                if recipient not in seen:
                    seen.append(recipient)
        recipients = seen

    if not recipients:
        raise HTTPException(status_code=400, detail="未配置收件人")

    cfg["recipients"] = recipients
    subject = f"首次触板/炸板日志 {date[:4]}-{date[4:6]}-{date[6:8]}"
    html_content = render.render_limit_up_log_html(date)
    ok, err = mailer.send_html(subject, html_content, cfg)
    if not ok:
        # SMTP 失败返回 200 + sent=false：不是网关错误，前端直接展示具体原因。
        return {
            "sent": False,
            "date": date,
            "recipients": recipients,
            "error": err,
        }
    return {"sent": True, "date": date, "recipients": recipients}
