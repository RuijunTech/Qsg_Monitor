// ============================================================
// quote_live — 常驻行情 reader：从 MDBX 增量读 tick，输出 JSON Lines。
//
// 用于替代 socket(51567) 作为 Qsg_Monitor 的实时数据源（socket 缺 bid/ask）。
// 每行输出一条 tick 快照 JSON，字段名与 quote_export 的 CSV 表头一致(snake_case)，
// 保证 Qsg_Monitor 实时/回放两条消费路径字段一致。
//
// 用法:
//   quote_live <dbdir> [--start N] [--poll-ms N] [--catchup] [--max N]
//
//     dbdir     = 行情日期库目录(如 /srv/quote/data/20260914)
//     --start   = 起始 RecvIdx(默认 1)
//     --poll-ms = 追到末尾后的轮询间隔毫秒(默认 200)
//     --catchup = 追赶模式: 从 start 快速读到底后退出(不轮询)
//     --max     = 最多输出 N 条后退出(调试用)
//
// 输出协议: 每行一个 JSON tick(UTF-8, \n 结尾, 逐行 flush 保证实时)。
//   {"code":"600088","time":"09:31:00.000","price":13.4000,"acc_volume":100000,
//    "acc_turover":1340000,"match_item":100,"pre_close":12.1800,"open":12.2000,
//    "high":13.4000,"low":12.1000,"upper_limit":13.4000,"lower_limit":10.9600,
//    "bid_p1":13.3900,"bid_v1":50000,"bid_p2":13.3800,"bid_v2":30000,
//    "ask_p1":13.4000,"ask_v1":100,"ask_p2":13.4100,"ask_v2":200,
//    "ask_orders":100,"bid_orders":5000,"send_idx":123456,"recv_idx":8809149}
//
// 注意: bid_v*/ask_v* 是 i32(可能为负), 消费端需 & 0xFFFFFFFF 转 uint32
//       (与 CSV 导出/parse_tick_row 的口径一致)。
// ============================================================
use quotedb::records::{fmt_exch_time, StockTickData};
use quotedb::{Category, QuoteDb};
use std::io::Write;
use std::path::PathBuf;
use std::time::Duration;

fn usage() {
    eprintln!(
        "usage: quote_live <dbdir> [--start N] [--poll-ms N] [--catchup] [--max N] [--latest N]"
    );
}

/// 每批读取条数(避免 n=0 一次性把全库读进内存)。
const READ_BATCH: u64 = 2000;

fn f4(v: f32) -> String {
    format!("{:.4}", v)
}

fn tick_to_json(t: &StockTickData) -> String {
    // 前 2 档 bid/ask，字段名与 CSV 表头一致
    format!(
        "{{\"code\":\"{}\",\"time\":\"{}\",\"price\":{},\"acc_volume\":{},\"acc_turover\":{},\"match_item\":{},\
\"pre_close\":{},\"open\":{},\"high\":{},\"low\":{},\"upper_limit\":{},\"lower_limit\":{},\
\"bid_p1\":{},\"bid_v1\":{},\"bid_p2\":{},\"bid_v2\":{},\
\"ask_p1\":{},\"ask_v1\":{},\"ask_p2\":{},\"ask_v2\":{},\
\"ask_orders\":{},\"bid_orders\":{},\"send_idx\":{},\"recv_idx\":{}}}",
        t.code,
        fmt_exch_time(t.time),
        f4(t.price),
        t.acc_volume,
        t.acc_turover,
        t.match_item,
        f4(t.pre_close),
        f4(t.open),
        f4(t.high),
        f4(t.low),
        f4(t.upper_limit),
        f4(t.lower_limit),
        f4(t.bid_price[0]),
        t.bid_volume[0],
        f4(t.bid_price[1]),
        t.bid_volume[1],
        f4(t.ask_price[0]),
        t.ask_volume[0],
        f4(t.ask_price[1]),
        t.ask_volume[1],
        t.ask_orders,
        t.bid_orders,
        t.send_idx,
        t.recv_idx,
    )
}

fn main() {
    let argv: Vec<String> = std::env::args().skip(1).collect();
    if argv.is_empty() || argv.iter().any(|a| a == "-h" || a == "--help") {
        usage();
        std::process::exit(if argv.is_empty() { 1 } else { 0 });
    }

    let dbdir = PathBuf::from(&argv[0]);
    let mut start: u64 = 1;
    let mut poll_ms: u64 = 200;
    let mut catchup = false;
    let mut max: u64 = u64::MAX;
    let mut latest: u64 = 0;

    let mut i = 1;
    while i < argv.len() {
        match argv[i].as_str() {
            "--start" => {
                i += 1;
                start = argv[i].parse().unwrap_or(1);
            }
            "--poll-ms" => {
                i += 1;
                poll_ms = argv[i].parse().unwrap_or(200);
            }
            "--catchup" => catchup = true,
            "--max" => {
                i += 1;
                max = argv[i].parse().unwrap_or(u64::MAX);
            }
            "--latest" => {
                i += 1;
                latest = argv[i].parse().unwrap_or(0);
            }
            _ => {
                eprintln!("unknown arg: {}", argv[i]);
                usage();
                std::process::exit(1);
            }
        }
        i += 1;
    }

    let db = match QuoteDb::open_auto_recover(&dbdir) {
        Ok(d) => d,
        Err(e) => {
            eprintln!("open db fail: {e}");
            std::process::exit(1);
        }
    };
    let total = db.count(Category::Tick).unwrap_or(0);
    eprintln!(
        "[quote_live] db={} tick_total={} start={} poll_ms={} catchup={} latest={}",
        dbdir.display(),
        total,
        start,
        poll_ms,
        catchup,
        latest
    );

    let stdout = std::io::stdout();
    let mut out = stdout.lock();
    let mut emitted: u64 = 0;

    // --latest 模式: 直接读最新 N 条后退出(调试/验证 bid/ask 用)
    if latest > 0 {
        let rows = db.latest(Category::Tick, latest).unwrap_or_default();
        // latest 返回 key 降序, 反转成升序便于观察
        for (_recv, bytes) in rows.iter().rev() {
            if let Some(t) = StockTickData::decode(bytes) {
                let line = tick_to_json(&t);
                if writeln!(out, "{}", line).is_err() {
                    std::process::exit(0);
                }
                emitted += 1;
            }
        }
        let _ = out.flush();
        eprintln!("[quote_live] latest done, emitted={}", emitted);
        return;
    }

    // 增量消费: 分批 read_range, 避免 n=0 一次性读全库
    let mut cursor = start;
    loop {
        let rows = match db.read_range(Category::Tick, cursor, READ_BATCH) {
            Ok(r) => r,
            Err(e) => {
                eprintln!("[quote_live] read_range fail: {e}");
                std::process::exit(1);
            }
        };

        if rows.is_empty() {
            if catchup {
                eprintln!("[quote_live] catchup done, emitted={}", emitted);
                break;
            }
            std::thread::sleep(Duration::from_millis(poll_ms));
            continue;
        }

        let got = rows.len() as u64;
        for (recv, bytes) in rows {
            if let Some(t) = StockTickData::decode(&bytes) {
                let line = tick_to_json(&t);
                if writeln!(out, "{}", line).is_err() {
                    // stdout 关闭(消费端退出)，正常结束
                    std::process::exit(0);
                }
                emitted += 1;
            }
            cursor = recv + 1;
            if emitted >= max {
                // 输出满 max 条，精确退出
                let _ = out.flush();
                eprintln!("[quote_live] max reached, emitted={}", emitted);
                return;
            }
        }
        // 逐批 flush，保证消费端能实时读到(管道默认全缓冲)
        let _ = out.flush();

        // 本批未读满 => 已追到当前末尾; catchup 退出, live 休眠后继续
        if got < READ_BATCH {
            if catchup {
                eprintln!("[quote_live] catchup done, emitted={}", emitted);
                break;
            }
            std::thread::sleep(Duration::from_millis(poll_ms));
        }
        // 读满整批 => 还有积压, 立即续读下一批(快速追赶)
    }
}
