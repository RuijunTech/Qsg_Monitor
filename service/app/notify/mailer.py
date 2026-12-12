"""SMTP 邮件发送（HTML）。

所有 SMTP 服务器返回内容都会打到 ``app.notify.mailer`` 日志（INFO）：
每行 ``smtp <- <code> <server response>``。只记录服务器响应，不记录客户端发出的
AUTH 命令，避免授权码出现在日志里。
"""

from __future__ import annotations

import logging
import smtplib
from email.message import EmailMessage

logger = logging.getLogger(__name__)

#: 常见邮箱域名后缀 → 推荐 SMTP（用于失败时提示用户改 SMTP 服务器）。
SMTP_FOR_DOMAIN: tuple[tuple[tuple[str, ...], str, int], ...] = (
    (("@qq.com", "@vip.qq.com", "@foxmail.com"), "smtp.qq.com", 465),
    (("@163.com", "@126.com", "@yeah.net"), "smtp.163.com", 465),
    (("@gmail.com",), "smtp.gmail.com", 587),
    (("@sina.com", "@sina.cn"), "smtp.sina.com", 465),
    (("@aliyun.com",), "smtp.aliyun.com", 465),
)


def smtp_hint(sender: str, host: str, port: int) -> str:
    """发件邮箱域名与 SMTP 服务器明显不匹配时，给出可读提示。"""
    sender_lower = (sender or "").lower()
    for domains, suggested_host, suggested_port in SMTP_FOR_DOMAIN:
        if any(sender_lower.endswith(domain) for domain in domains):
            if host.strip().lower() != suggested_host:
                return (
                    f"发件邮箱是 {domains[0]} 后缀，通常应使用 SMTP "
                    f"{suggested_host}:{suggested_port}（当前配置 {host}:{port}）"
                )
            break
    return ""


class _ReplyLoggingMixin:
    """覆写 ``getreply``：把 SMTP 服务器每个响应打到日志（不记录命令侧）。"""

    _log = None

    def getreply(self):
        code, resp = super().getreply()
        if self._log is not None:
            text = resp.decode("utf-8", "replace") if isinstance(resp, bytes) else str(resp)
            text = text.replace("\n", " | ")
            self._log.info("smtp <- %s %s", code, text)
        return code, resp


class _LoggingSMTP(_ReplyLoggingMixin, smtplib.SMTP):
    pass


class _LoggingSMTP_SSL(_ReplyLoggingMixin, smtplib.SMTP_SSL):
    pass


def send_html(subject: str, html: str, cfg: dict) -> tuple[bool, str]:
    """按配置发送一封 HTML 邮件；返回 ``(是否成功, 错误信息)``。

    ``cfg`` 为 ``settings.load_secret()`` 的结果（含解密后的 ``password``）。
    465 走 SMTP_SSL，其它端口走 SMTP + STARTTLS。
    """
    sender = (cfg.get("sender_email") or "").strip()
    recipients = [str(r).strip() for r in (cfg.get("recipients") or []) if str(r).strip()]
    password = cfg.get("password") or ""
    host = (cfg.get("smtp_host") or "smtp.qq.com").strip()
    port = int(cfg.get("smtp_port") or 465)

    if not sender:
        return False, "未配置发件邮箱"
    if not recipients:
        return False, "未配置收件人"
    if not password:
        return False, "未配置授权码"

    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = sender
    message["To"] = ", ".join(recipients)
    message.set_content("请使用支持 HTML 的邮件客户端查看此邮件。")
    message.add_alternative(html, subtype="html")

    logger.info("notify: 开始发送 host=%s:%s -> %s", host, port, recipients)
    try:
        if port == 465:
            server = _LoggingSMTP_SSL(host, port, timeout=30)
        else:
            server = _LoggingSMTP(host, port, timeout=30)
        server._log = logger
        with server:
            server.login(sender, password)
            refused = server.send_message(message)
    except Exception as exc:  # noqa: BLE001 - 网络/认证失败都不该打挂调用方
        logger.warning(
            "notify: 发送邮件失败 host=%s:%s -> %s: %s", host, port, recipients, exc, exc_info=True
        )
        detail = str(exc) or exc.__class__.__name__
        hint = smtp_hint(sender, host, port)
        if hint:
            detail = f"{detail}；{hint}"
        return False, detail

    # ``send_message`` 对**部分收件人被拒收**不抛异常，而是返回
    # ``{收件人: (code, msg)}``；全部被拒才会抛 SMTPRecipientsRefused。
    # 必须显式检查，否则会把"部分拒收"误报成"发送成功"。
    if refused:
        parts = []
        for address, (code, resp) in refused.items():
            text = resp.decode("utf-8", "replace") if isinstance(resp, bytes) else str(resp)
            parts.append(f"{address}: {code} {text}")
        detail = "收件人被拒收：" + "；".join(parts)
        logger.warning("notify: %s", detail)
        return False, detail
    logger.info("notify: 邮件已发送 -> %s", recipients)
    return True, "ok"
