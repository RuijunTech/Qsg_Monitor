#!/usr/bin/env python3
"""
从 MDBX 落库直接提取指定标的（或涨停标的）的 tick/order 数据，输出小 CSV。

用法：
  python3 extract_limit_ticks.py /tmp/q0910 --out /nas/qsg_monitor/csv/live-quote/20260910
  python3 extract_limit_ticks.py /tmp/q0910 --codes 000523,000019 --out /tmp/out

原理：
  MDBX key=RecvIdx(u64 LE), value=StockTickData(260B) 或 StepData(96B)
  直接用 mmap 顺序读 MDBX page，跳过非数据 page，解码 record。
  比全量 quote_export 快很多，因为只写感兴趣的标的。

注意：MDBX 格式是内部格式，此脚本依赖 page size=4096 和 B-tree 结构，
      仅适用于 libmdbx 生成的库，且写入端停止后读取更稳定。
"""

# ── 思路调整 ──────────────────────────────────────────────────────────
# 直接解 MDBX B-tree 太复杂且不稳定。
# 更可靠的方案：
#   1. 用 quote_export 全量导出到临时文件（通过 subprocess）
#   2. 流式过滤（不全部读入内存）
#   3. 删除临时全量文件，只保留过滤后的小文件
# 
# 但全量 3.7G 已证明太慢。
#
# 最终方案：用 quote_query --range 分批读，用 Rust 示例程序的输出解析。
# quote_query 输出格式：
#   tick Code=000523 Time=10:47:03.000 Price=4.360 Vol=... UpLim=4.360 ...
# 用这个方式可以流式处理，不需要写完整 CSV，直接在内存里过滤。
#
# 实际最优方案：用 Python struct 直接读 MDBX raw pages。
# MDBX leaf page 格式固定，可以直接扫描。

import argparse
import os
import struct
import sys
from pathlib import Path

# ── StockTickData 解码 ───────────────────────────────────────────────
# #pragma pack(1) 结构体，260 字节
TICK_FMT = '<8sI f q q I f f f f f f 10f 10i 10f 10i q q Q Q Q'
TICK_SIZE = struct.calcsize(TICK_FMT)  # 260

# StepData (order) 解码，96 字节
# char SecurityID[8], unsigned int TickTime, char Type, char BSFlag[7],
# float Price, unsigned int Qty,
# u64 BidSeqNum, AskSeqNum, SeqNum, u32 Channel, u64 SeqNo, BizIndex, SendIdx, RecvIdx, LocalTime
ORDER_FMT = '<8sI c 7s f I Q Q Q I Q Q Q Q Q'
ORDER_SIZE = struct.calcsize(ORDER_FMT)  # 96


def decode_tick(data: bytes) -> dict | None:
    if len(data) < TICK_SIZE:
        return None
    f = struct.unpack_from(TICK_FMT, data)
    code = f[0].rstrip(b'\x00').decode('ascii', 'replace').strip()
    if not code:
        return None
    t = f[1]
    time_str = f'{t // 10000000:02d}:{(t // 100000) % 100:02d}:{(t // 1000) % 100:02d}.{t % 1000:03d}'
    return {
        'code': code, 'time': time_str,
        'price': f[2], 'pre_close': f[6], 'open': f[7],
        'high': f[8], 'low': f[9],
        'upper_limit': f[10], 'lower_limit': f[11],
        'bid_p1': f[12], 'bid_v1': f[22],
        'ask_p1': f[32], 'ask_v1': f[42],
        'recv_idx': f[49],
    }


def decode_order(data: bytes) -> dict | None:
    if len(data) < ORDER_SIZE:
        return None
    f = struct.unpack_from(ORDER_FMT, data)
    code = f[0].rstrip(b'\x00').decode('ascii', 'replace').strip()
    if not code:
        return None
    t = f[1]
    time_str = f'{t // 10000000:02d}:{(t // 100000) % 100:02d}:{(t // 1000) % 100:02d}.{t % 1000:03d}'
    bs = f[3].rstrip(b'\x00').decode('ascii', 'replace').strip()
    return {
        'code': code, 'time': time_str,
        'type': ord(f[2]) if f[2] else 0,
        'bs_flag': bs, 'price': f[4], 'qty': f[5],
        'recv_idx': f[13],
    }


# ── MDBX 顺序扫描 ─────────────────────────────────────────────────────
PAGE_SIZE = 4096
MP_LEAF   = 0x0002   # leaf page flag
MP_LEAF2  = 0x0020   # leaf2 (fixed-size) page flag
MDBX_MAGIC = 0xBEEFC0DE

def iter_mdbx_records(mdbx_path: str, record_size: int):
    """
    顺序扫描 MDBX 文件，提取 leaf page 里 value 长度等于 record_size 的记录。
    流式分块读取，不全量载入内存。
    yield raw bytes of each value。
    """
    BATCH = 256  # 每次读多少个 page
    file_size = os.path.getsize(mdbx_path)
    page_count = file_size // PAGE_SIZE

    with open(mdbx_path, 'rb') as f:
        for batch_start in range(2, page_count, BATCH):
            batch_end = min(batch_start + BATCH, page_count)
            f.seek(batch_start * PAGE_SIZE)
            chunk = f.read((batch_end - batch_start) * PAGE_SIZE)

            for bi in range(batch_end - batch_start):
                off = bi * PAGE_SIZE
                if off + PAGE_SIZE > len(chunk):
                    break
                page = chunk[off: off + PAGE_SIZE]

                try:
                    page_flags = struct.unpack_from('<H', page, 20)[0]
                except Exception:
                    continue

                if not (page_flags & (MP_LEAF | MP_LEAF2)):
                    continue

                lower = struct.unpack_from('<H', page, 8)[0]
                upper = struct.unpack_from('<H', page, 10)[0]

                if lower < 32 or upper > PAGE_SIZE:
                    continue

                num_keys = (lower - 32) // 2
                for k in range(num_keys):
                    node_off_rel = struct.unpack_from('<H', page, 32 + k * 2)[0]
                    if node_off_rel < 32 or node_off_rel + 8 > PAGE_SIZE:
                        continue
                    node = page[node_off_rel:]
                    try:
                        mn_lo, mn_hi, mn_flags, ksize = struct.unpack_from('<HHHH', node)
                    except Exception:
                        continue
                    vsize = (mn_hi << 16) | mn_lo
                    if vsize != record_size:
                        continue
                    if ksize + 8 + vsize > len(node):
                        continue
                    value = node[8 + ksize: 8 + ksize + vsize]
                    if len(value) == record_size:
                        yield value


def scan_limit_codes(mdbx_path: str) -> set[str]:
    """扫描 tick，找出今日触及涨停价的股票代码集合。"""
    codes = set()
    for raw in iter_mdbx_records(mdbx_path, TICK_SIZE):
        r = decode_tick(raw)
        if r and r['upper_limit'] > 0 and r['price'] >= r['upper_limit']:
            codes.add(r['code'])
    return codes


def write_tick_csv(mdbx_path: str, codes: set[str], out_path: str) -> int:
    header = 'code,time,price,pre_close,open,high,low,upper_limit,lower_limit,bid_p1,bid_v1,ask_p1,ask_v1,recv_idx\n'
    count = 0
    with open(out_path, 'w', encoding='utf-8') as out:
        out.write(header)
        for raw in iter_mdbx_records(mdbx_path, TICK_SIZE):
            r = decode_tick(raw)
            if r and r['code'] in codes:
                out.write(f"{r['code']},{r['time']},{r['price']},{r['pre_close']},"
                          f"{r['open']},{r['high']},{r['low']},"
                          f"{r['upper_limit']},{r['lower_limit']},"
                          f"{r['bid_p1']},{r['bid_v1']},"
                          f"{r['ask_p1']},{r['ask_v1']},{r['recv_idx']}\n")
                count += 1
    return count


def write_order_csv(mdbx_path: str, codes: set[str], out_path: str) -> int:
    header = 'code,time,type,bs_flag,price,qty,recv_idx\n'
    count = 0
    with open(out_path, 'w', encoding='utf-8') as out:
        out.write(header)
        for raw in iter_mdbx_records(mdbx_path, ORDER_SIZE):
            r = decode_order(raw)
            if r and r['code'] in codes:
                out.write(f"{r['code']},{r['time']},{r['type']},{r['bs_flag']},"
                          f"{r['price']},{r['qty']},{r['recv_idx']}\n")
                count += 1
    return count


def main():
    parser = argparse.ArgumentParser(description='从 MDBX 提取涨停标的 tick/order')
    parser.add_argument('dbdir', help='MDBX 目录（含 mdbx.dat）')
    parser.add_argument('--out', default='.', help='输出目录')
    parser.add_argument('--codes', help='指定代码列表（逗号分隔），不指定则自动找涨停标的')
    args = parser.parse_args()

    mdbx = os.path.join(args.dbdir, 'mdbx.dat')
    if not os.path.exists(mdbx):
        print(f'错误：{mdbx} 不存在', file=sys.stderr)
        sys.exit(1)

    os.makedirs(args.out, exist_ok=True)

    if args.codes:
        codes = set(args.codes.split(','))
        print(f'指定代码 {len(codes)} 只：{sorted(codes)[:10]}')
    else:
        print('第一遍扫描：找出今日触及涨停的标的...')
        codes = scan_limit_codes(mdbx)
        print(f'  找到 {len(codes)} 只涨停标的：{sorted(codes)[:10]} ...')

    if not codes:
        print('未找到涨停标的，退出')
        sys.exit(0)

    tick_out = os.path.join(args.out, 'limit_tick.csv')
    order_out = os.path.join(args.out, 'limit_order.csv')

    print(f'第二遍扫描：提取 tick → {tick_out}')
    n_tick = write_tick_csv(mdbx, codes, tick_out)
    print(f'  写入 {n_tick:,} 条 tick')

    print(f'第三遍扫描：提取 order → {order_out}')
    n_order = write_order_csv(mdbx, codes, order_out)
    print(f'  写入 {n_order:,} 条 order')

    print(f'\n完成。')
    os.system(f'ls -lh {args.out}/limit_*.csv')


if __name__ == '__main__':
    main()
