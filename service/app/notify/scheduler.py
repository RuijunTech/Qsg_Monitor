"""每日定时发送当日看板邮件（可配多个时间点，Asia/Shanghai）。

作为 FastAPI lifespan 的后台 asyncio 任务**常驻运行**：只要后端进程在跑就会按
计划触发，与是否有用户访问页面无关。

- 每轮取所有「启用且带收件人」的计划，睡到最近一个计划时刻，到点后发送该时刻
  的全部计划，再排下一轮。
- **只在交易日发**：非交易日（周末/节假日）当天所有计划都不发，排到次日再判定
  （见 :mod:`app.notify.trading_day`）；日历查询失败时按星期兜底（周一~周五发、
  周六周日不发）。手动测试发送不受此限制。
- **设置变更时会被唤醒**（``wake_scheduler``）：否则保存新计划后，循环还在旧的
  长 sleep 里，会漏掉当天刚加的时间点（例如 17:20 加 17:30 的计划）。
- 进程在计划时刻之后启动则该计划顺延到次日（避免补发/重复）。
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from ..board.sources import today as board_today
from . import mailer, render, settings, trading_day

logger = logging.getLogger(__name__)

TZ = ZoneInfo("Asia/Shanghai")

#: 供 ``wake_scheduler`` 唤醒正在 sleep 的调度循环（线程安全：经 call_soon_threadsafe）。
_loop: asyncio.AbstractEventLoop | None = None
_wake: asyncio.Event | None = None


def _parse_hhmm(value: str) -> tuple[int, int]:
    try:
        hour, minute = value.split(":")
        return int(hour), int(minute)
    except (ValueError, AttributeError):
        return 15, 0


def next_run_at(schedule_time: str, now: datetime | None = None) -> datetime:
    """下一个计划时刻（严格晚于 now，含跨日）。"""
    now = now or datetime.now(TZ)
    hour, minute = _parse_hhmm(schedule_time)
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return target


def wake_scheduler() -> None:
    """设置变更后调用：唤醒正在 sleep 的调度循环（线程安全，幂等）。"""
    if _loop is not None and _wake is not None and _loop.is_running():
        _loop.call_soon_threadsafe(_wake.set)


def _send_schedule(schedule: dict) -> None:
    cfg = settings.load_secret()
    if not cfg.get("sender_email"):
        logger.error("notify: 发件邮箱未配置，跳过计划 %s", schedule)
        return
    if not cfg.get("password"):
        logger.error("notify: 授权码未配置，跳过计划 %s", schedule)
        return
    recipients = schedule.get("recipients") or []
    if not recipients:
        logger.info("notify: 计划 %s 无收件人，跳过", schedule)
        return

    date = board_today()
    subject = f"首次触板/炸板日志 {date[:4]}-{date[4:6]}-{date[6:8]}"
    cfg["recipients"] = recipients
    try:
        html_content = render.render_limit_up_log_html(date)
        ok, err = mailer.send_html(subject, html_content, cfg)
        if not ok:
            logger.error("notify: 计划 %s 发送失败：%s", schedule, err)
        else:
            logger.info(
                "notify: 计划已发送（time=%s label=%r -> %s）",
                schedule.get("time"), schedule.get("label"), recipients,
            )
    except Exception:  # noqa: BLE001 - 渲染/发送异常不影响调度继续
        logger.exception("notify: 计划 %s 发送异常", schedule)


async def run_forever() -> None:
    """常驻调度循环；被取消时正常退出。"""
    global _loop, _wake
    _loop = asyncio.get_running_loop()
    _wake = asyncio.Event()

    while True:
        _wake.clear()
        now = datetime.now(TZ)
        schedules = [
            s for s in settings.load().get("schedules") or []
            if s.get("enabled") and s.get("recipients")
        ]
        if not schedules:
            # 没有可用计划：睡 5 分钟（或被设置变更唤醒）后再检查。
            logger.info("notify: 无启用的发送计划，5 分钟后重查")
            try:
                await asyncio.wait_for(_wake.wait(), timeout=300)
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                logger.info("notify: 每日邮件调度已停止")
                raise
            continue

        targets = [(next_run_at(s["time"], now), s) for s in schedules]
        # 非交易日：当天全部计划不发（手动测试发送不受影响），排到次日再判定。
        allowed, reason = await asyncio.to_thread(trading_day.should_send, board_today())
        if not allowed:
            logger.info("notify: 今日不发送邮件（%s），当天全部计划跳过", reason)
            targets = [
                (t + timedelta(days=1) if t.date() == now.date() else t, s)
                for t, s in targets
            ]
        target, _ = min(targets, key=lambda item: item[0])
        due = [s for t, s in targets if t == target]
        wait = max(0.0, (target - now).total_seconds())
        logger.info(
            "notify: 下次%s %s（%d 个计划，等待 %.0f 秒）",
            "发送" if allowed else "判定",
            target.strftime("%Y-%m-%d %H:%M"), len(due), wait,
        )
        fired = False
        try:
            await asyncio.wait_for(_wake.wait(), timeout=wait)
        except asyncio.TimeoutError:
            # 真正到点。
            fired = True
        except asyncio.CancelledError:
            logger.info("notify: 每日邮件调度已停止")
            raise
        if fired:
            # 交易日门槛再确认一次：长 sleep 可能跨过午夜（缓存命中时零成本）。
            allowed, reason = await asyncio.to_thread(trading_day.should_send, board_today())
            if not allowed:
                logger.info("notify: 今日不发送邮件（%s），跳过本轮", reason)
                continue
            for schedule in due:
                await asyncio.to_thread(_send_schedule, schedule)
        # 否则：被设置变更唤醒，回到循环顶部重读计划并重算下一个时间点。
