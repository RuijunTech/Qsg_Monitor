"""把 `/board/limit-up-log` 页面的 `<main>` 内容渲染成邮件 HTML。

页面是客户端渲染（Next.js），后端无法直接抓 DOM；这里用同一数据源
（``board.first_log.log_rows``）按页面口径重排一份**视觉一致**的表格。

交互控件（返回看板 / 刷新 / 日期下拉 / 封板概率输入 / 每票一行 / 自动刷新）
在邮件里既不可用也不该出现，故剔除；标题、日期、汇总与数据表保留。
样式全部内联（邮件客户端不认 Tailwind class），颜色/字号/间距对照页面逐项还原。
"""

from __future__ import annotations

import html
import logging

from ..board import first_log

logger = logging.getLogger(__name__)

# 与页面默认门槛一致（页面 hardcode 0.837383；看板 BOARD_INTRADAY_MIN_SEAL_PROB 同口径）。
DEFAULT_MIN_SEAL_PROB = 0.837383

# 对照页面 Tailwind 色板
_C_BG = "#f1f5f9"          # bg-slate-100
_C_TEXT = "#0f172a"        # text-slate-900
_C_MUTED = "#64748b"       # text-slate-500
_C_CHIP = "#475569"        # text-slate-600
_C_BORDER = "#e2e8f0"      # border-slate-200
_C_HEAD_BG = "#f8fafc"     # bg-slate-50
_C_ROW_LINE = "#f1f5f9"    # border-slate-100
_C_ROW_HOVER = "#f8fafc"   # hover:bg-slate-50
_C_CODE = "#334155"        # text-slate-700
_C_NAME = "#1e293b"        # text-slate-800
_C_UP = "#dc2626"          # text-red-600
_C_DOWN = "#059669"        # text-emerald-600
_C_EMPTY = "#94a3b8"       # text-slate-400


def _num(value):
    try:
        if value is None:
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _fmt_price(value) -> str:
    n = _num(value)
    return "-" if n is None else f"{n:.2f}"


def _fmt_pct(value) -> str:
    n = _num(value)
    if n is None:
        return "-"
    return f"{'+' if n > 0 else ''}{n:.2f}%"


def _fmt_prob(value) -> str:
    n = _num(value)
    return "-" if n is None else f"{n * 100:.2f}%"


def _fmt_date(value) -> str:
    s = str(value or "")
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return "-"


def _esc(value) -> str:
    return html.escape(str(value if value is not None else ""))


def _th(label: str, align: str = "left") -> str:
    return (
        f'<th style="padding:6px 8px;text-align:{align};font-weight:normal;'
        f'white-space:nowrap;color:{_C_MUTED};">{_esc(label)}</th>'
    )


def render_limit_up_log_html(trade_date: str) -> str:
    """渲染某个交易日的日志页 `<main>` 内容（去掉交互控件），返回完整 HTML 文档。

    取数与页面一致：``collapse=True`` + ``min_seal_prob=0.837383``，返回行已按
    首次时间升序（页面默认排序）。
    """
    payload = first_log.log_rows(
        trade_date, collapse=True, min_seal_prob=DEFAULT_MIN_SEAL_PROB
    )
    rows = payload.get("rows") or []
    summary = payload.get("summary") or {}

    date_text = _fmt_date(trade_date)
    total = int(summary.get("rows") or 0)
    first_touch = int(summary.get("first_touch") or 0)
    first_break = int(summary.get("first_break") or 0)

    header = (
        '<div style="padding:8px 0 8px 0;font-size:12px;">'
        f'<span style="font-size:16px;font-weight:600;line-height:24px;color:{_C_TEXT};">'
        "首次触板/炸板日志</span>"
        f'<span style="margin-left:12px;color:{_C_MUTED};">交易日：{_esc(date_text)}</span>'
        f'<span style="display:inline-block;margin-left:8px;background:#ffffff;'
        f'border-radius:4px;padding:2px 6px;font-size:11px;line-height:16px;'
        f'color:{_C_CHIP};box-shadow:0 1px 2px rgba(0,0,0,0.05);">'
        f"共 <b style=\"font-weight:normal;font-family:ui-monospace,Menlo,Consolas,monospace;\">"
        f"{total}</b> 只 · 触板 {first_touch} · 炸板 {first_break}</span>"
        "</div>"
    )

    if not rows:
        body = (
            '<div style="padding:40px 0;text-align:center;font-size:13px;'
            f'color:{_C_EMPTY};">{_esc("该交易日暂无首次触板/炸板日志")}</div>'
        )
    else:
        cells: list[str] = []
        for row in rows:
            pct = row.get("pct_chg")
            pct_color = _C_UP if (_num(pct) or 0) >= 0 else _C_DOWN
            cells.append(
                "<tr>"
                f'<td style="padding:4px 8px;white-space:nowrap;border-bottom:1px solid '
                f'{_C_ROW_LINE};font-family:ui-monospace,Menlo,Consolas,monospace;'
                f'color:{_C_CODE};">{_esc(row.get("tick_time") or "-")}</td>'
                f'<td style="padding:4px 8px;white-space:nowrap;border-bottom:1px solid '
                f'{_C_ROW_LINE};font-family:ui-monospace,Menlo,Consolas,monospace;'
                f'color:{_C_CODE};">{_esc(row.get("ts_code") or "-")}</td>'
                f'<td style="padding:4px 8px;white-space:nowrap;border-bottom:1px solid '
                f'{_C_ROW_LINE};color:{_C_NAME};">{_esc(row.get("name") or "-")}</td>'
                f'<td style="padding:4px 8px;white-space:nowrap;text-align:right;'
                f'border-bottom:1px solid {_C_ROW_LINE};font-family:ui-monospace,Menlo,'
                f'Consolas,monospace;font-variant-numeric:tabular-nums;color:{_C_CODE};">'
                f'{_fmt_price(row.get("price"))}</td>'
                f'<td style="padding:4px 8px;white-space:nowrap;text-align:right;'
                f'border-bottom:1px solid {_C_ROW_LINE};font-family:ui-monospace,Menlo,'
                f'Consolas,monospace;font-variant-numeric:tabular-nums;color:{pct_color};">'
                f'{_fmt_pct(pct)}</td>'
                f'<td style="padding:4px 8px;white-space:nowrap;text-align:right;'
                f'border-bottom:1px solid {_C_ROW_LINE};font-family:ui-monospace,Menlo,'
                f'Consolas,monospace;font-variant-numeric:tabular-nums;color:{_C_CODE};">'
                f'{_fmt_prob(row.get("seal_prob"))}</td>'
                "</tr>"
            )
        body = (
            '<table style="width:100%;border-collapse:collapse;font-size:11px;">'
            '<thead style="background:' + _C_HEAD_BG + ";box-shadow:inset 0 -1px 0 " + _C_BORDER + ';">'
            "<tr>"
            + _th("首次时间")
            + _th("代码")
            + _th("名称")
            + _th("现价", "right")
            + _th("涨幅", "right")
            + _th("模型分", "right")
            + "</tr></thead><tbody>"
            + "".join(cells)
            + "</tbody></table>"
        )

    card = (
        '<div style="overflow:hidden;border-radius:8px;border:1px solid '
        + _C_BORDER
        + ";background:#ffffff;box-shadow:0 1px 2px rgba(0,0,0,0.05);\">"
        '<div style="overflow-x:auto;">'
        + body
        + "</div></div>"
    )

    return (
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1"></head>'
        f'<body style="margin:0;padding:16px;background:{_C_BG};color:{_C_TEXT};'
        "font-family:system-ui,-apple-system,'Segoe UI',Roboto,sans-serif;\">"
        '<div style="max-width:1800px;margin:0 auto;">'
        + header
        + card
        + "</div></body></html>"
    )
