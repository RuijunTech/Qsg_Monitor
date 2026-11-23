"""市场快照模块状态：TickSnapshotCache 单例 + 昨日涨停数据 + 股票名称字典。"""
from __future__ import annotations

from .snapshot import TickSnapshotCache

# 服务端常驻快照缓存（由 main.py lifespan 驱动）
tick_cache = TickSnapshotCache()

# 昨日涨停 / 跌停（由 main.py lifespan 加载，{ts_code: {limit_times, limit, name, close}}）
prev_limit_up:   dict[str, dict] = {}   # ts_code → row  (limit='U')
prev_limit_down: dict[str, dict] = {}   # ts_code → row  (limit='D')
# 首板/连板判定用的二值状态（最近实际交易日是否涨停）：
#   {ts_code: 1 | 0 | None}；None=未知（数据未就绪/超长停牌等）。
# live 由 main.py 从 stock_last_limit 装载；replay 由 load_for_trade_date 从昨日涨停集合派生。
prev_limit_state: dict[str, int | None] = {}
# 上述 map 对应的“最近实际交易日”（YYYYMMDD）；空=未装载。
prev_limit_state_date: str = ""

# 全市场股票名称字典（由 main.py lifespan 加载，{ts_code: name}）
stock_names: dict[str, str] = {}        # ts_code → 中文名称

# 集合竞价涨停集合（09:15-09:25 有效，{ts_code: {bid_p, bid_v, upper_limit, time, ...}}）
auction_limit_up: dict[str, dict] = {}  # ts_code → 竞价涨停快照

# 09:25 竞价快照（每只股票一条：撮合价/涨幅/竞价成交额），供看板「竞价涨幅/竞价金额」列
# 产出 → 落库由 market.auction.flush_auction_snapshot 完成（写 immutable.db.auction_limit）
auction_snapshot: dict[str, dict] = {}  # ts_code → 竞价快照
