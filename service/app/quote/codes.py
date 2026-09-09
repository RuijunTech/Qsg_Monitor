"""股票代码归一：交易所落库用 6 位纯代码，Tushare 用带后缀 ts_code。"""


def to_ts_code(code: str) -> str:
    """6 位纯代码 → ts_code。6→.SH，0/3→.SZ，8/4→.BJ。"""
    if len(code) != 6 or not code.isdigit():
        raise ValueError(f"非法证券代码: {code!r}")
    head = code[0]
    if head == "6":
        return f"{code}.SH"
    if head in ("0", "3"):
        return f"{code}.SZ"
    if head in ("8", "4"):
        return f"{code}.BJ"
    raise ValueError(f"无法判定交易所: {code!r}")
