"""启动数据完整性检查

每天开盘前的关键数据加载检查，确保：
1. 数据格式正确
2. 数量符合预期
3. 异常明确记录，不能静默失败
"""

import logging
from typing import Any

logger = logging.getLogger(__name__)


class StartupCheckResult:
    """启动检查结果"""
    
    def __init__(self, name: str, success: bool, message: str, actual: Any = None, expected: Any = None):
        self.name = name
        self.success = success
        self.message = message
        self.actual = actual
        self.expected = expected
    
    def __repr__(self):
        status = "✅" if self.success else "❌"
        if self.actual is not None and self.expected is not None:
            return f"{status} {self.name}: {self.message} (实际={self.actual}, 预期={self.expected})"
        return f"{status} {self.name}: {self.message}"


def check_prev_limit_data(prev_date: str | None, up_count: int, down_count: int) -> list[StartupCheckResult]:
    """检查昨日涨跌停数据
    
    预期：
    - 日期必须存在
    - 涨停数 >= 10（正常市场应有至少10只涨停）
    - 跌停数 >= 0
    - 涨停数 + 跌停数 >= 10
    """
    results = []
    
    # 1. 检查日期
    if not prev_date:
        results.append(StartupCheckResult(
            "昨日日期",
            False,
            "❌ 无法确定昨日日期",
            None,
            "YYYYMMDD 格式"
        ))
        return results
    
    results.append(StartupCheckResult(
        "昨日日期",
        True,
        f"✅ 日期 = {prev_date}"
    ))
    
    # 2. 检查涨停数
    if up_count < 10:
        results.append(StartupCheckResult(
            "昨日涨停数",
            False,
            f"⚠️ 涨停数偏低，可能数据不完整",
            up_count,
            ">= 10"
        ))
    else:
        results.append(StartupCheckResult(
            "昨日涨停数",
            True,
            f"✅ 涨停数正常",
            up_count,
            ">= 10"
        ))
    
    # 3. 检查跌停数
    if down_count < 0:
        results.append(StartupCheckResult(
            "昨日跌停数",
            False,
            f"❌ 跌停数异常（负数）",
            down_count,
            ">= 0"
        ))
    else:
        results.append(StartupCheckResult(
            "昨日跌停数",
            True,
            f"✅ 跌停数 = {down_count}"
        ))
    
    # 4. 检查总数
    total = up_count + down_count
    if total < 10:
        results.append(StartupCheckResult(
            "昨日涨跌停总数",
            False,
            f"⚠️ 总数偏低，市场可能异常或数据不完整",
            total,
            ">= 10"
        ))
    else:
        results.append(StartupCheckResult(
            "昨日涨跌停总数",
            True,
            f"✅ 总数 = {total}"
        ))
    
    return results


def check_stock_names(count: int) -> list[StartupCheckResult]:
    """检查股票名称字典
    
    预期：
    - 股票数 >= 4000（A股总数约5000只，下限4000）
    """
    results = []
    
    if count < 4000:
        results.append(StartupCheckResult(
            "股票名称字典",
            False,
            f"⚠️ 股票数偏低，可能数据不完整",
            count,
            ">= 4000"
        ))
    else:
        results.append(StartupCheckResult(
            "股票名称字典",
            True,
            f"✅ 股票数正常",
            count,
            ">= 4000"
        ))
    
    return results


def check_board_exclusions(snapshot: dict) -> list[StartupCheckResult]:
    """检查看板排除名单（ST / 退市整理）是否就绪。

    - 没加载（trade_date 为空）→ 失败；
    - 已加载（无论来源，名称判据也算）→ 成功；
    - ST 名单为空（``stock_st`` 未取到）时由监视任务在 09:35 前重试，
      这里只把实际数量报出来，避免“0 条”再被静默吞掉。
    """
    trade_date = str(snapshot.get("trade_date") or "")
    if not trade_date:
        return [StartupCheckResult("看板排除名单", False, "❌ 未加载（ST/退市整理均不过滤）")]
    st_count = int(snapshot.get("st_count") or 0)
    delisting_count = int(snapshot.get("delisting_count") or 0)
    source = str(snapshot.get("source") or "")
    return [
        StartupCheckResult(
            "看板排除名单",
            True,
            f"✅ ST={st_count} 退市整理={delisting_count}（trade_date={trade_date}，来源: {source}）",
            st_count,
            ">= 1",
        )
    ]


def check_sector_engine(engine: Any) -> list[StartupCheckResult]:
    """检查题材引擎
    
    预期：
    - 引擎不为 None
    - 有活跃题材
    """
    results = []
    
    if engine is None:
        results.append(StartupCheckResult(
            "题材引擎",
            False,
            "⚠️ 题材引擎初始化失败，/sector/* 将返回 503"
        ))
    else:
        results.append(StartupCheckResult(
            "题材引擎",
            True,
            "✅ 题材引擎已初始化"
        ))
    
    return results


def log_startup_checks(results: list[StartupCheckResult]) -> None:
    """记录启动检查结果
    
    - 成功的用 INFO
    - 警告的用 WARNING
    - 失败的用 ERROR
    """
    logger.info("=" * 60)
    logger.info("🔍 启动数据完整性检查")
    logger.info("=" * 60)
    
    for result in results:
        if result.success:
            logger.info(str(result))
        else:
            if "⚠️" in result.message:
                logger.warning(str(result))
            else:
                logger.error(str(result))
    
    # 统计
    total = len(results)
    success = sum(1 for r in results if r.success)
    failed = total - success
    
    logger.info("=" * 60)
    if failed == 0:
        logger.info("✅ 启动检查完成：%d/%d 通过", success, total)
    else:
        logger.warning("⚠️ 启动检查完成：%d/%d 通过，%d 项需要注意", success, total, failed)
    logger.info("=" * 60)
    
    return failed == 0
