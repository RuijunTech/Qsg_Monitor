"""系统健康检查路由

提供系统各组件的健康状态检查：
- QuoteControl 状态
- Bar 聚合器状态
- 数据文件状态
- 内存使用
- 状态持久化
"""

from fastapi import APIRouter
from pathlib import Path

router = APIRouter(prefix="/system", tags=["system"])


@router.get("/health")
def get_system_health() -> dict:
    """系统健康检查

    Returns:
        {
            "overall": "healthy" | "degraded" | "error",
            "timestamp": "2026-09-14T00:45:00",
            "checks": [
                {
                    "component": "quote_control",
                    "status": "healthy",
                    "details": {...}
                },
                ...
            ]
        }
    """
    from datetime import datetime
    from .. import state as app_state

    checks = []

    # 1. QuoteControl 状态
    if app_state.quote_control:
        try:
            state_obj = app_state.quote_control.state
            mode_info = {
                'mode': state_obj.mode,
                'date': state_obj.date,
                'speed': state_obj.speed,
                'csv_path': state_obj.csv_path,
                'data_type': state_obj.data_type,
                'running': state_obj.running,
                'paused': state_obj.paused
            }

            # 检查数据文件
            file_status = "healthy"
            file_message = "No file (live mode)"

            if mode_info.get('csv_path'):
                csv_path = Path(mode_info['csv_path'])
                if csv_path.exists():
                    file_status = "healthy"
                    file_size_mb = csv_path.stat().st_size / 1024 / 1024
                    file_message = f"File exists ({file_size_mb:.1f}MB)"

                    # 降级警告
                    if mode_info.get('data_type') == 'limit_only':
                        file_status = "degraded"
                        file_message += " - 降级模式（仅涨停股票）"
                    elif mode_info.get('data_type') == 'test':
                        file_status = "degraded"
                        file_message += " - 测试数据"
                else:
                    file_status = "error"
                    file_message = f"File not found: {csv_path}"

            checks.append({
                "component": "quote_control",
                "status": "healthy" if mode_info.get('running') else "stopped",
                "message": f"Mode: {mode_info.get('mode')} | Running: {mode_info.get('running')}",
                "details": {
                    "mode": mode_info.get('mode'),
                    "date": mode_info.get('date'),
                    "running": mode_info.get('running'),
                    "paused": mode_info.get('paused'),
                    "data_type": mode_info.get('data_type'),
                    "file_status": file_status,
                    "file_message": file_message
                }
            })
        except Exception as e:
            checks.append({
                "component": "quote_control",
                "status": "error",
                "message": f"Failed to get status: {e}"
            })
    else:
        checks.append({
            "component": "quote_control",
            "status": "error",
            "message": "QuoteControl not initialized"
        })

    # 2. Bar 聚合器状态
    try:
        from ..market.async_bar_cache import async_bar_aggregator
        bar_health = async_bar_aggregator.get_health()

        checks.append({
            "component": "bar_aggregator",
            "status": "healthy" if bar_health['healthy'] else "degraded",
            "message": "Healthy" if bar_health['healthy'] else f"Issues: {', '.join(bar_health['issues'])}",
            "details": bar_health['stats']
        })
    except Exception as e:
        checks.append({
            "component": "bar_aggregator",
            "status": "error",
            "message": f"Failed to check: {e}"
        })

    # 3. 状态持久化
    try:
        from ..quote.state_store import quote_state_store
        store_stats = quote_state_store.get_stats()

        checks.append({
            "component": "state_persistence",
            "status": "healthy",
            "message": f"History: {store_stats['history_count']} records",
            "details": store_stats
        })
    except Exception as e:
        checks.append({
            "component": "state_persistence",
            "status": "error",
            "message": f"Failed to check: {e}"
        })

    # 4. 内存使用
    try:
        import psutil
        process = psutil.Process()
        memory_info = process.memory_info()
        rss_mb = memory_info.rss / 1024 / 1024

        memory_status = "healthy"
        if rss_mb > 2000:  # 2GB
            memory_status = "degraded"
        elif rss_mb > 4000:  # 4GB
            memory_status = "error"

        checks.append({
            "component": "memory",
            "status": memory_status,
            "message": f"RSS: {rss_mb:.1f}MB",
            "details": {
                "rss_mb": round(rss_mb, 1),
                "vms_mb": round(memory_info.vms / 1024 / 1024, 1),
                "percent": round(process.memory_percent(), 2)
            }
        })
    except Exception as e:
        checks.append({
            "component": "memory",
            "status": "error",
            "message": f"Failed to check: {e}"
        })

    # 5. 数据健康
    try:
        from ..market import state as market_state

        # 快照数据
        snapshot_count = len(market_state.tick_cache.get_all())
        snapshot_status = "healthy" if snapshot_count > 0 else "degraded"

        # 昨日涨停数据
        prev_limit_count = len(market_state.prev_limit_up)
        prev_limit_status = "healthy" if prev_limit_count > 0 else "degraded"

        checks.append({
            "component": "market_data",
            "status": snapshot_status,
            "message": f"Snapshot: {snapshot_count}, Prev limit: {prev_limit_count}",
            "details": {
                "snapshot_count": snapshot_count,
                "prev_limit_count": prev_limit_count
            }
        })
    except Exception as e:
        checks.append({
            "component": "market_data",
            "status": "error",
            "message": f"Failed to check: {e}"
        })

    # 计算总体状态
    status_priority = {"error": 3, "degraded": 2, "stopped": 1, "healthy": 0}
    overall_status = "healthy"

    # 多模型打分聚合布尔（D27）：消费者在跑且 Runner 无连续空轮告警。
    try:
        from ..scoring.multi_lifecycle import multi_score_ok
        from ..main import immutable_db_path

        multi_ok = multi_score_ok(immutable_db_path())
    except Exception:  # noqa: BLE001 - 健康检查自身不可报错
        multi_ok = True
    checks.append({
        "component": "multi_score",
        "status": "healthy" if multi_ok else "degraded",
        "details": {"multi_score_ok": multi_ok},
    })

    # 6. 看板排除名单（ST / 退市整理，按交易日作用域）
    try:
        from ..board import exclusion_refresh

        snap = exclusion_refresh.snapshot()
        if not snap.get("trade_date"):
            excl_status = "degraded"
            excl_message = "未加载（ST/退市整理不过滤）"
        elif snap.get("st_count", 0) or snap.get("delisting_count", 0):
            excl_status = "healthy"
            excl_message = (
                f"ST={snap['st_count']} 退市整理={snap['delisting_count']} "
                f"（{snap.get('trade_date')}，来源: {snap.get('source') or '-'}）"
            )
        elif "非交易日" in str(snap.get("source") or ""):
            excl_status = "healthy"
            excl_message = f"非交易日（{snap.get('trade_date')}），无需过滤"
        elif snap.get("ready"):
            excl_status = "degraded"
            excl_message = "名单为空"
        else:
            excl_status = "degraded"
            excl_message = "名单未就绪（09:35 前重试）"
        checks.append({
            "component": "board_exclusions",
            "status": excl_status,
            "message": excl_message,
            "details": snap,
        })
    except Exception as e:  # noqa: BLE001 - 健康检查自身不可报错
        checks.append({
            "component": "board_exclusions",
            "status": "error",
            "message": f"Failed to check: {e}",
        })

    for check in checks:
        check_status = check.get('status', 'unknown')
        if status_priority.get(check_status, 0) > status_priority.get(overall_status, 0):
            overall_status = check_status

    return {
        "overall": overall_status,
        "timestamp": datetime.now().isoformat(),
        "checks": checks
    }


@router.get("/state/history")
def get_state_history(limit: int = 50) -> dict:
    """获取状态变更历史

    Args:
        limit: 返回最近 N 条记录

    Returns:
        {
            "history": [
                {
                    "id": 123,
                    "mode": "replay",
                    "date": "20260911",
                    "action": "save",
                    "created_at": "2026-09-14T00:30:00"
                },
                ...
            ],
            "total": 156
        }
    """
    from ..quote.state_store import quote_state_store

    history = quote_state_store.get_history(limit=limit)

    return {
        "history": history,
        "total": len(history)
    }
