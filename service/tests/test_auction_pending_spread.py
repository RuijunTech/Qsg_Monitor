"""测试集合竞价挂单强弱指标（#49）"""

import pytest
from app.quote.models import QuoteTick
from app.market.snapshot import TickSnapshotCache


class TestAuctionPendingSpread:
    """集合竞价状态下的挂单量差和金额差计算"""

    def test_pending_vol_spread_buy_side_stronger(self):
        """买二量 > 卖二量 → 买方更强（正值）"""
        cache = TickSnapshotCache()
        tick = QuoteTick(
            code="000001",  # 深圳股票，无需除100
            time="09:20:00.000",
            price=10.0,
            pre_close=10.0,
            open=10.0,
            high=10.0,
            low=10.0,
            upper_limit=11.0,
            lower_limit=9.0,
            recv_idx=1,
            bid_p1=11.0,  # 涨停价
            bid_v1=500000,  # 买一（50 万股）
            bid_v2=1000000,  # 买二（100 万股）← 买方更强
            ask_p1=11.0,  # 涨停价
            ask_v1=300000,  # 卖一（30 万股）
            ask_v2=200000,  # 卖二（20 万股）
        )
        
        snap = cache.update(tick)
        
        # 买二量 - 卖二量 = 100万 - 20万 = 80万（正值，买方强）
        assert snap.pending_vol_spread == 800000
        # (100万 - 20万) * 11 = 80万股 * 11元 = 880万元
        assert snap.pending_amt_spread == pytest.approx(880.0, rel=1e-2)

    def test_pending_vol_spread_sell_side_stronger(self):
        """卖二量 > 买二量 → 卖方更强（负值）"""
        cache = TickSnapshotCache()
        tick = QuoteTick(
            code="000001",
            time="09:22:00.000",
            price=10.0,
            pre_close=10.0,
            open=10.0,
            high=10.0,
            low=10.0,
            upper_limit=11.0,
            lower_limit=9.0,
            recv_idx=1,
            bid_p1=11.0,
            bid_v1=200000,
            bid_v2=100000,  # 买二（10 万股）
            ask_p1=11.0,
            ask_v1=150000,
            ask_v2=500000,  # 卖二（50 万股）← 卖方更强
        )
        
        snap = cache.update(tick)
        
        # 买二量 - 卖二量 = 10万 - 50万 = -40万（负值，卖方强）
        assert snap.pending_vol_spread == -400000
        # -40万股 * 11元 = -440万元
        assert snap.pending_amt_spread == pytest.approx(-440.0, rel=1e-2)

    def test_pending_spread_zero_when_balanced(self):
        """买二量 = 卖二量 → 均衡（零值）"""
        cache = TickSnapshotCache()
        tick = QuoteTick(
            code="300001",
            time="09:23:00.000",
            price=20.0,
            pre_close=20.0,
            open=20.0,
            high=20.0,
            low=20.0,
            upper_limit=22.0,
            lower_limit=18.0,
            recv_idx=1,
            bid_p1=22.0,
            bid_v1=300000,
            bid_v2=500000,  # 买二 = 50 万
            ask_p1=22.0,
            ask_v1=200000,
            ask_v2=500000,  # 卖二 = 50 万（均衡）
        )
        
        snap = cache.update(tick)
        
        assert snap.pending_vol_spread == 0
        assert snap.pending_amt_spread == 0.0

    def test_pending_spread_only_for_auction_status(self):
        """挂单差只在 auction_status=true 时计算"""
        cache = TickSnapshotCache()
        
        # 非集合竞价状态（连续竞价）
        tick = QuoteTick(
            code="600000",
            time="10:00:00.000",
            price=15.0,
            pre_close=14.0,
            open=14.5,
            high=15.5,
            low=14.3,
            upper_limit=15.4,
            lower_limit=12.6,
            recv_idx=1,
            bid_p1=15.0,
            bid_v1=100000,
            bid_v2=200000,
            ask_p1=15.1,
            ask_v1=150000,
            ask_v2=100000,
        )
        
        snap = cache.update(tick)
        
        # 连续竞价时不计算挂单差（或为 None）
        assert snap.pending_vol_spread is None or snap.pending_vol_spread == 0
        assert snap.pending_amt_spread is None or snap.pending_amt_spread == 0.0

    def test_auction_validation_rules(self):
        """集合竞价涨停的验证规则"""
        cache = TickSnapshotCache()
        tick = QuoteTick(
            code="688001",
            time="09:24:00.000",
            price=50.0,
            pre_close=50.0,
            open=50.0,
            high=50.0,
            low=50.0,
            upper_limit=60.0,
            lower_limit=40.0,
            recv_idx=1,
            bid_p1=60.0,  # 涨停价
            bid_v1=1000000,
            bid_v2=800000,
            ask_p1=60.0,  # 涨停价
            ask_v1=500000,
            ask_v2=200000,
        )
        
        snap = cache.update(tick)
        
        # 验证规则：买一 = 卖一 = 涨停价
        assert snap.bid_p1 == snap.ask_p1 == snap.upper_limit
        # 买一 + 卖一有量
        assert snap.bid_v1 + snap.ask_v1 > 0
        # 买二或卖二至少一方有量
        assert snap.bid_v2 > 0 or snap.ask_v2 > 0
