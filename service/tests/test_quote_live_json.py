from app.quote.live_json import parse_tick_line
from app.quote.models import QuoteTick

TICK_LINE = ('{"type":"tick","code":"002745","time":"10:55:45.000","price":11.12,'
             '"volume":17314106,"amount":192522933,"matchItems":16823,"preClose":11.00,'
             '"open":11.05,"high":11.22,"low":11.00,"upLimit":12.10,"downLimit":9.90,'
             '"sendIdx":223413010,"recvIdx":712728}')

ORDER_LINE = ('{"type":"order","code":"002945","time":"11:12:41.390","type":70,'
              '"bsFlag":"","price":14.79,"qty":300,"sendIdx":244550974,"recvIdx":30585245}')


def test_parse_tick_line_returns_quotetick():
    tick = parse_tick_line(TICK_LINE)
    assert isinstance(tick, QuoteTick)
    assert tick.code == "002745"
    assert tick.upper_limit == 12.10
    assert tick.pre_close == 11.00
    assert tick.recv_idx == 712728


def test_parse_tick_line_ignores_order_lines():
    # order 行有两个 type 键，绝不能被当成 tick
    assert parse_tick_line(ORDER_LINE) is None


def test_parse_tick_line_ignores_garbage():
    assert parse_tick_line("not json at all") is None
