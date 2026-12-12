# 每日看板邮件（首次触板/炸板日志）

> 2026-12-11 新增。每天按**多个可配置时间点**自动把 `/board/limit-up-log` 页面
> `<main>` 区域的日志表格发给各自配置的收件人；并提供 `/admin/notify` 页面编辑
> 发件邮箱 / 授权码 / 各时间点与收件人，以及手动测试发送按钮。

## 1. 口径

| 项 | 口径 |
|---|---|
| 调度方式 | FastAPI 进程内**常驻后台任务**（lifespan 里 `asyncio.create_task`），与是否有用户访问页面无关；只要后端进程在跑就按计划触发 |
| 发送时间 | `schedules` 列表，每项 = `time`（HH:MM，Asia/Shanghai）+ `recipients` + `enabled` + `label`；支持一天多段，如 14:30 先发自己自查、15:00 再正式发客户 |
| 发送日期 | **只在交易日发**：非交易日（周末/节假日）当天所有计划都不发，排到次日再判定。判据依次为 `quote.trade_calendar` 缓存判定 → Tushare `trade_cal`（`is_trading_day`）→ **查询失败时按星期兜底**：周一~周五发、周六周日不发（2026-12-12 产品口径）。**手动测试发送不受此限制**（周末也可直发） |
| 邮件内容 | `/board/limit-up-log` 页面 `<main>` 的**数据内容**（标题、交易日、汇总、表格），**去掉**左上角「返回看板」与右上角「刷新」等交互控件 |
| 样式 | 全内联 CSS（邮件客户端不认 Tailwind class）；颜色/字号/间距对照页面逐项还原 |
| 数据口径 | 与页面一致：`collapse=True`（每票一行）+ `min_seal_prob=0.837383`，按首次时间升序 |
| 授权码 | **不落明文、不回显**：Fernet 加密落盘（密钥由 `QSG_NOTIFY_SECRET` 或 `JWT_SECRET` 派生）；`GET` 只返回 `has_password`；更新时 `password` 空 = 保留旧值 |
| 手动测试 | `POST /admin/notify/test-send`，收件人按 `recipients` > `schedule_id` > 所有计划并集 的优先级取；**不要求**计划启用 |

## 2. 端点

| 端点 | 作用 |
|---|---|
| `GET /admin/notify/settings` | 读取配置（含 `schedules`）；**不含授权码明文**，仅 `has_password` |
| `PUT /admin/notify/settings` | 更新配置；`schedules` 为 `[{id?,time,recipients,enabled,label}]`，新增项 `id` 可省略；`password` 空 = 保留旧授权码 |
| `POST /admin/notify/test-send` | 手动发送一次当日（或指定日）看板；body `{date?, schedule_id?, recipients?}`；SMTP 失败返回 `200 + {sent:false, error}`，缺配置返回 400 |

鉴权沿用 `require_admin`（与 `/admin/scoring` 同口径）。

## 3. 实现

- `service/app/notify/settings.py`：持久化设置 + 授权码加解密 + `schedules` 规范化（默认文件 `<IMMUTABLE_DB 同目录>/notify_settings.json`，可用 `QSG_NOTIFY_SETTINGS` 覆盖；自动迁移旧单计划字段）。
- `service/app/notify/mailer.py`：`smtplib` 发送 HTML（465 → SMTP_SSL，其它 → SMTP + STARTTLS）；失败时若发件邮箱域名与 SMTP 服务器明显不匹配（如 163 邮箱配 smtp.qq.com）会附加换服提示。
- `service/app/notify/trading_day.py`：**发送日期门槛**——`should_send()` 优先用 `quote.trade_calendar` 的缓存判定（live 启动时已判定，零成本），否则现查 Tushare `trade_cal`；查询失败按星期兜底（周一~周五发、周六周日不发）。确定结论按日期记忆，失败不记忆（下轮重试）。
- `service/app/notify/render.py`：复用 `board.first_log.log_rows` 渲染页面同款表格。
- `service/app/notify/scheduler.py`：常驻调度循环，取所有「启用且带收件人」计划的最近一个时刻，睡到点后发送该时刻的全部计划，再排下一轮；进程在计划时刻之后启动则该计划顺延到次日（避免补发）。
- `service/app/notify/router.py`：`/admin/notify` 端点。
- 前端：`frontend/app/admin/notify/page.tsx` + `frontend/lib/notifyApi.ts`，入口在 `/admin`；发件邮箱输入按域名自动补全 SMTP 服务器/端口。

## 4. 不做的事

- 不做 SSE/实时推送（按需手动 + 定时即可）；
- 不改 `limit_up_first_log` 表结构与写入口径；
- 不做邮件失败重试队列（失败只写日志，次日重新触发）；
- 非交易日不发（手动测试发送除外）；节假日不区分调休调班（日历查询失败时才看星期）。
