"""测试日内分钟 K 线聚合器（#34）"""

import pandas as pd
import pytest
from io import StringIO


class TestBarAggregator:
    """分钟 bar 聚合逻辑测试"""

    def test_aggregate_single_tick_minute(self):
        """单 tick 分钟：OHLC 相同"""
        from app.market.bar_aggregator import BarAggregator
        
        csv_data = """code,time,price,acc_volume,acc_turover,match_item,pre_close,open,high,low,upper_limit,lower_limit
000001,09:30:15.000,10.50,100000,1050000,0,10.00,10.50,10.50,10.50,11.00,9.00"""
        
        agg = BarAggregator()
        bars = agg.aggregate_1m_from_csv(StringIO(csv_data))
        
        assert len(bars) == 1
        bar = bars.iloc[0]
        assert bar['code'] == '000001'
        assert bar['time'] == '09:30:00'
        assert bar['open'] == 10.50
        assert bar['high'] == 10.50
        assert bar['low'] == 10.50
        assert bar['close'] == 10.50

    def test_aggregate_multiple_ticks_minute(self):
        """多 tick 分钟：OHLC 正确聚合"""
        from app.market.bar_aggregator import BarAggregator
        
        csv_data = """code,time,price,acc_volume,acc_turover,match_item,pre_close,open,high,low,upper_limit,lower_limit
000001,09:30:05.000,10.50,100000,1050000,0,10.00,10.50,10.50,10.50,11.00,9.00
000001,09:30:30.000,10.80,150000,1605000,0,10.00,10.50,10.80,10.50,11.00,9.00
000001,09:30:58.000,10.60,180000,1908000,0,10.00,10.50,10.80,10.50,11.00,9.00"""
        
        agg = BarAggregator()
        bars = agg.aggregate_1m_from_csv(StringIO(csv_data))
        
        assert len(bars) == 1
        bar = bars.iloc[0]
        assert bar['open'] == 10.50   # 首 tick
        assert bar['high'] == 10.80   # 最高
        assert bar['low'] == 10.50    # 最低（high/low 字段）
        assert bar['close'] == 10.60  # 末 tick
        assert bar['volume'] == 180000  # 累计量
        assert bar['amount'] == 1908000  # 累计额

    def test_aggregate_multiple_minutes(self):
        """跨分钟聚合：每分钟独立成 bar"""
        from app.market.bar_aggregator import BarAggregator
        
        csv_data = """code,time,price,acc_volume,acc_turover,match_item,pre_close,open,high,low,upper_limit,lower_limit
000001,09:30:30.000,10.50,100000,1050000,0,10.00,10.50,10.50,10.50,11.00,9.00
000001,09:31:30.000,10.60,150000,1590000,0,10.00,10.50,10.60,10.50,11.00,9.00
000001,09:32:30.000,10.70,200000,2140000,0,10.00,10.50,10.70,10.50,11.00,9.00"""
        
        agg = BarAggregator()
        bars = agg.aggregate_1m_from_csv(StringIO(csv_data))
        
        assert len(bars) == 3
        assert bars.iloc[0]['time'] == '09:30:00'
        assert bars.iloc[1]['time'] == '09:31:00'
        assert bars.iloc[2]['time'] == '09:32:00'

    def test_volume_amount_increment(self):
        """Volume/Amount 计算增量（非累计值）"""
        from app.market.bar_aggregator import BarAggregator
        
        csv_data = """code,time,price,acc_volume,acc_turover,match_item,pre_close,open,high,low,upper_limit,lower_limit
000001,09:30:15.000,10.50,100000,1050000,0,10.00,10.50,10.50,10.50,11.00,9.00
000001,09:30:45.000,10.60,150000,1590000,0,10.00,10.50,10.60,10.50,11.00,9.00
000001,09:31:15.000,10.70,180000,1926000,0,10.00,10.50,10.70,10.50,11.00,9.00"""
        
        agg = BarAggregator()
        bars = agg.aggregate_1m_from_csv(StringIO(csv_data))
        
        # 09:30 分钟增量 = 150000 - 0（首 tick 无前值，用当前值）
        bar1 = bars.iloc[0]
        assert bar1['volume'] == 150000
        assert bar1['amount'] == 1590000
        
        # 09:31 分钟增量 = 180000 - 150000
        bar2 = bars.iloc[1]
        assert bar2['volume'] == 30000
        assert bar2['amount'] == 336000

    def test_empty_minute(self):
        """空分钟（无 tick）不生成 bar"""
        from app.market.bar_aggregator import BarAggregator
        
        csv_data = """code,time,price,acc_volume,acc_turover,match_item,pre_close,open,high,low,upper_limit,lower_limit
000001,09:30:30.000,10.50,100000,1050000,0,10.00,10.50,10.50,10.50,11.00,9.00
000001,09:35:30.000,10.60,150000,1590000,0,10.00,10.50,10.60,10.50,11.00,9.00"""
        
        agg = BarAggregator()
        bars = agg.aggregate_1m_from_csv(StringIO(csv_data))
        
        # 只有 09:30 和 09:35，中间空分钟不生成 bar
        assert len(bars) == 2
        assert bars.iloc[0]['time'] == '09:30:00'
        assert bars.iloc[1]['time'] == '09:35:00'

    def test_auction_period(self):
        """集合竞价 tick 与连续竞价 tick 一样按分钟成 bar（当前聚合口径）"""
        from app.market.bar_aggregator import BarAggregator
        
        csv_data = """code,time,price,acc_volume,acc_turover,match_item,pre_close,open,high,low,upper_limit,lower_limit
000001,09:20:00.000,10.50,0,0,0,10.00,0,0,0,11.00,9.00
000001,09:24:59.000,10.60,0,0,0,10.00,0,0,0,11.00,9.00
000001,09:30:30.000,10.55,100000,1055000,0,10.00,10.55,10.55,10.55,11.00,9.00"""
        
        agg = BarAggregator()
        bars = agg.aggregate_1m_from_csv(StringIO(csv_data))
        
        # 按 HH:MM 分组：集合竞价两个 tick 分属不同分钟，各自成 bar
        assert len(bars) == 3
        assert list(bars['time']) == ['09:20:00', '09:24:00', '09:30:00']
        # 竞价 bar 的 close 取该分钟末 tick 价
        assert bars.iloc[0]['close'] == pytest.approx(10.50)
        assert bars.iloc[1]['close'] == pytest.approx(10.60)

    def test_multiple_codes(self):
        """多只股票：按 code 分组聚合"""
        from app.market.bar_aggregator import BarAggregator
        
        csv_data = """code,time,price,acc_volume,acc_turover,match_item,pre_close,open,high,low,upper_limit,lower_limit
000001,09:30:30.000,10.50,100000,1050000,0,10.00,10.50,10.50,10.50,11.00,9.00
000002,09:30:30.000,20.50,200000,4100000,0,20.00,20.50,20.50,20.50,22.00,18.00
000001,09:31:30.000,10.60,150000,1590000,0,10.00,10.50,10.60,10.50,11.00,9.00"""
        
        agg = BarAggregator()
        bars = agg.aggregate_1m_from_csv(StringIO(csv_data))
        
        # 000001: 2 根 bar (09:30, 09:31)
        # 000002: 1 根 bar (09:30)
        assert len(bars) == 3
        assert set(bars['code'].unique()) == {'000001', '000002'}
