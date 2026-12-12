"""邮件通知：设置 / 渲染 / 路由 / 调度唤醒（不触网）。"""

import asyncio
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.auth.jwt import create_access_token
from app.auth.schemas import TokenPayload
from app.notify import render, scheduler, settings, trading_day


@pytest.fixture()
def notify_app(tmp_path, monkeypatch):
    monkeypatch.setenv("QSG_NOTIFY_SETTINGS", str(tmp_path / "notify_settings.json"))
    monkeypatch.setenv("QSG_NOTIFY_SECRET", "test-secret")
    from app.notify.router import router

    app = FastAPI()
    app.include_router(router)
    return app


def _token() -> str:
    return create_access_token(
        TokenPayload(user_id="admin_demo", tenant_id="tenant_demo", roles=["user", "admin"])
    )


def _headers() -> dict:
    return {"Authorization": f"Bearer {_token()}"}


def _payload(**overrides) -> dict:
    data = {
        "sender_email": "sender@163.com",
        "smtp_host": "smtp.163.com",
        "smtp_port": 465,
        "password": "AUTH123",
        "schedules": [
            {"time": "14:30", "recipients": ["me@163.com"], "enabled": True, "label": "提前自查"},
            {"time": "15:00", "recipients": ["a@163.com", "b@163.com"], "enabled": True, "label": "正式发送"},
        ],
    }
    data.update(overrides)
    return data


def test_settings_roundtrip_and_password_not_exposed(notify_app, tmp_path):
    client = TestClient(notify_app)
    resp = client.put("/admin/notify/settings", json=_payload(), headers=_headers())
    assert resp.status_code == 200
    body = resp.json()
    assert body["has_password"] is True
    assert "password" not in body
    assert "AUTH123" not in json.dumps(body)
    assert [s["time"] for s in body["schedules"]] == ["14:30", "15:00"]
    assert body["schedules"][0]["id"] and body["schedules"][0]["id"] != "legacy"

    raw = json.loads((tmp_path / "notify_settings.json").read_text(encoding="utf-8"))
    assert "AUTH123" not in raw["smtp_password_enc"]

    # 空密码 = 保留旧授权码
    resp2 = client.put(
        "/admin/notify/settings",
        json=_payload(password=None, schedules=body["schedules"]),
        headers=_headers(),
    )
    assert resp2.status_code == 200
    assert settings.load_secret()["password"] == "AUTH123"


def test_settings_migrates_legacy_single_schedule(tmp_path, monkeypatch):
    monkeypatch.setenv("QSG_NOTIFY_SETTINGS", str(tmp_path / "notify_settings.json"))
    path = tmp_path / "notify_settings.json"
    path.write_text(
        json.dumps(
            {
                "sender_email": "sender@163.com",
                "smtp_host": "smtp.163.com",
                "smtp_port": 465,
                "smtp_password_enc": "",
                "recipients": ["a@163.com", "b@163.com"],
                "enabled": True,
                "schedule_time": "15:00",
            }
        ),
        encoding="utf-8",
    )
    loaded = settings.load()
    assert len(loaded["schedules"]) == 1
    assert loaded["schedules"][0]["time"] == "15:00"
    assert loaded["schedules"][0]["recipients"] == ["a@163.com", "b@163.com"]


def test_update_validation(notify_app):
    client = TestClient(notify_app)
    assert client.get("/admin/notify/settings").status_code == 401

    resp = client.put(
        "/admin/notify/settings",
        json=_payload(schedules=[{"time": "15:00", "recipients": ["bad"], "enabled": True}]),
        headers=_headers(),
    )
    assert resp.status_code == 400

    resp = client.put(
        "/admin/notify/settings",
        json=_payload(schedules=[{"time": "25:00", "recipients": ["a@163.com"], "enabled": True}]),
        headers=_headers(),
    )
    assert resp.status_code == 400


def test_test_send_returns_sent_false_on_smtp_error(notify_app, monkeypatch):
    client = TestClient(notify_app)
    assert (
        client.put("/admin/notify/settings", json=_payload(), headers=_headers()).status_code
        == 200
    )

    from app.notify import mailer

    monkeypatch.setattr(
        mailer, "send_html", lambda *a, **k: (False, "Connection unexpectedly closed")
    )
    # 指定 recipients 优先
    resp = client.post(
        "/admin/notify/test-send",
        json={"recipients": ["me@163.com"]},
        headers=_headers(),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["sent"] is False
    assert "Connection unexpectedly closed" in body["error"]
    assert body["recipients"] == ["me@163.com"]


def test_test_send_requires_config(notify_app):
    client = TestClient(notify_app)
    resp = client.post("/admin/notify/test-send", json={}, headers=_headers())
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_scheduler_wakes_on_settings_change(monkeypatch):
    """保存新计划后应唤醒调度循环重读（否则会漏掉当天新加的时间点）。"""
    tz = ZoneInfo("Asia/Shanghai")
    future = (datetime.now(tz) + timedelta(hours=2)).strftime("%H:%M")
    calls = {"n": 0}

    def fake_load():
        calls["n"] += 1
        return {
            "schedules": [
                {"time": future, "recipients": ["a@b.com"], "enabled": True, "label": ""}
            ]
        }

    monkeypatch.setattr(scheduler.settings, "load", fake_load)
    monkeypatch.setattr(scheduler, "_send_schedule", lambda schedule: None)

    task = asyncio.create_task(scheduler.run_forever())
    await asyncio.sleep(0.15)
    assert calls["n"] >= 1

    before = calls["n"]
    scheduler.wake_scheduler()
    await asyncio.sleep(0.15)
    assert calls["n"] > before  # 被唤醒后重新读取了计划

    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


def test_render_no_controls_and_inline_styles(monkeypatch):
    fake = {
        "date": "20261211",
        "rows": [
            {
                "trade_date": "20261211",
                "ts_code": "000001.SZ",
                "event_type": "first_touch",
                "name": "平安银行",
                "tick_time": "09:31:02",
                "price": 12.34,
                "pct_chg": 2.83,
                "seal_prob": 0.9,
            }
        ],
        "summary": {
            "rows": 1,
            "raw_rows": 1,
            "first_touch": 1,
            "first_break": 0,
            "merged": 0,
            "filtered_out": 0,
            "min_seal_prob": 0.837383,
        },
    }
    monkeypatch.setattr(render.first_log, "log_rows", lambda *a, **k: fake)

    html = render.render_limit_up_log_html("20261211")
    assert "返回看板" not in html
    assert "刷新" not in html
    assert "首次触板/炸板日志" in html
    assert "平安银行" in html
    assert "+2.83%" in html
    assert "90.00%" in html
    assert "style=" in html  # 内联样式（邮件客户端不认 Tailwind class）



# ── 交易日门槛：只在交易日自动发送 ─────────────────────────────────────────


def test_trading_day_uses_cached_verdict(monkeypatch):
    trading_day.reset_cache()
    monkeypatch.setattr(trading_day.trade_calendar, "cached_verdict", lambda _d: False)
    assert trading_day.should_send("20261212") == (False, "交易日历（启动时已判定）")


def test_trading_day_queries_calendar_and_caches(monkeypatch):
    trading_day.reset_cache()
    monkeypatch.setattr(trading_day.trade_calendar, "cached_verdict", lambda _d: None)
    calls = {"n": 0}

    def fake_is_trading_day(_date):
        calls["n"] += 1
        return True

    monkeypatch.setattr(trading_day.trade_calendar, "is_trading_day", fake_is_trading_day)
    assert trading_day.should_send("20261211") == (True, "trade_cal")
    assert trading_day.should_send("20261211") == (True, "trade_cal")
    assert calls["n"] == 1  # 确定结论按日期记忆


@pytest.mark.parametrize(
    "date,expected",
    [
        ("20261211", True),  # 周五
        ("20261212", False),  # 周六
        ("20261213", False),  # 周日
        ("20261214", True),  # 周一
    ],
)
def test_trading_day_weekday_fallback(monkeypatch, date, expected):
    trading_day.reset_cache()
    monkeypatch.setattr(trading_day.trade_calendar, "cached_verdict", lambda _d: None)

    def boom(_date):
        raise RuntimeError("trade_cal down")

    monkeypatch.setattr(trading_day.trade_calendar, "is_trading_day", boom)
    verdict, reason = trading_day.should_send(date)
    assert verdict is expected
    assert "按星期兜底" in reason


def test_trading_day_fallback_not_cached(monkeypatch):
    """日历失败时的兜底结论不记忆：下一轮还会重试网络。"""
    trading_day.reset_cache()
    monkeypatch.setattr(trading_day.trade_calendar, "cached_verdict", lambda _d: None)
    calls = {"n": 0}

    def flaky(_date):
        calls["n"] += 1
        raise RuntimeError("trade_cal down")

    monkeypatch.setattr(trading_day.trade_calendar, "is_trading_day", flaky)
    assert trading_day.should_send("20261211")[0] is True
    assert trading_day.should_send("20261211")[0] is True
    assert calls["n"] == 2


@pytest.mark.asyncio
async def test_scheduler_skips_non_trading_day(monkeypatch):
    """非交易日：到点也不发（手动测试发送不走调度，不受影响）。"""
    tz = ZoneInfo("Asia/Shanghai")
    schedule = {
        "id": "s1",
        "time": "15:00",
        "recipients": ["a@b.com"],
        "enabled": True,
        "label": "",
    }
    monkeypatch.setattr(scheduler.settings, "load", lambda: {"schedules": [schedule]})
    monkeypatch.setattr(scheduler, "next_run_at", lambda _t, _now=None: datetime.now(tz))
    monkeypatch.setattr(scheduler.trading_day, "should_send", lambda _d=None: (False, "周末"))
    sent: list[dict] = []
    monkeypatch.setattr(scheduler, "_send_schedule", lambda s: sent.append(s))

    task = asyncio.create_task(scheduler.run_forever())
    await asyncio.sleep(0.2)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)

    assert sent == []


@pytest.mark.asyncio
async def test_scheduler_sends_on_trading_day(monkeypatch):
    tz = ZoneInfo("Asia/Shanghai")
    schedule = {
        "id": "s1",
        "time": "15:00",
        "recipients": ["a@b.com"],
        "enabled": True,
        "label": "",
    }
    monkeypatch.setattr(scheduler.settings, "load", lambda: {"schedules": [schedule]})
    calls = {"n": 0}

    def fake_next_run(_time, _now=None):
        calls["n"] += 1
        return datetime.now(tz) if calls["n"] == 1 else datetime.now(tz) + timedelta(days=1)

    monkeypatch.setattr(scheduler, "next_run_at", fake_next_run)
    monkeypatch.setattr(scheduler.trading_day, "should_send", lambda _d=None: (True, "trade_cal"))
    sent: list[dict] = []
    monkeypatch.setattr(scheduler, "_send_schedule", lambda s: sent.append(s))

    task = asyncio.create_task(scheduler.run_forever())
    for _ in range(100):
        if sent:
            break
        await asyncio.sleep(0.02)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)

    assert [s["id"] for s in sent] == ["s1"]
