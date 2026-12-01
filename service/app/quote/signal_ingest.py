"""SignalIngestManager：管理两条 Rust 子进程链路 + 共享内存轮询。

**链路一（既有）**：`quote-ingest`（qsg-aggregation）——MDBX tick → kline/seal 信号
→ `/dev/shm/qsg_aggregation`；本管理器轮询读回更新内存快照并落 SQLite。

**链路二（单进程合并后）**：`qsg-signal-live`（qsg-aggregation，包名 factor-live）
——单进程内 MDBX tick+order 直读 → 归并/timer → 驱动 8 个因子 `.so` → 每
`QSG_FACTOR_FLUSH_MS` 写 `/dev/shm/qsg_factors`；本管理器轮询读回进
`factor_store`（`(name, symbol)` 最新值表）。见 qsg-aggregation
`docs/plan_factor_chain_single_process.md`。

**链路三（进程内打分）**：`factor_store` 最新因子 → 本地解压的 `limit_up` 模型
→ `strategy_score`。不再启动独立打分进程，也不再使用历史 zipapp 发布件。

**tick 出口（原 `quote_live` 进程）**：因子宿主读线程按 `quote_live` 的 JSONL
协议把原始 tick 写到 stdout，本管理器抽到有界队列供 `QuoteControl` 消费（取代
此前"quote_live 与因子链各读一遍 MDBX"）。见
`docs/plan_merge_quote_live_into_host.md`。

前两条子进程链路彼此独立降级；打分只依赖第二条的 `factor_store` 与本地模型，
也可独立降级。支持 live（实时跟随）与 replay（回放后退出）两种模式。
"""

import asyncio
import logging
import os
import signal
import time
from pathlib import Path

from ..market.factor_store import clear as clear_factors
from ..market.factor_store import factors_snapshot, update_factors
from ..market.signal_update import apply_signals
from ..persistence.factor_table_reader import FactorTableReader
from ..persistence.persist_signals import persist_signals
from ..persistence.shm_reader import ShmSignalReader
from ..score.engine import ScoreEngine, build_default_score_engine
from . import trade_calendar
from .gate import (
    CLEAN,
    GATE_RETRY_INTERVAL,
    GAVE_UP,
    NOT_READY,
    OPEN,
    RESTART_BACKOFF,
    RESTART_MAX,
    RESTART_WINDOW,
    RetryBudget,
    StderrTail,
    classify_exit,
    db_dir,
    gate_status,
    mdbx_gate,
)

logger = logging.getLogger(__name__)

# ── 链路一：quote-ingest（既有）─────────────────────────────────────────────
# 注：K 线信号已停用（Step 1）；封板判定已内置进 quote-ingest，不再加载任何 .so（Step 2）。
QUOTE_INGEST_BIN = os.getenv(
    "QUOTE_INGEST_BIN",
    "/home/huajun/ai_projects/qsg-aggregation/target/release/quote-ingest",
)
QUOTE_INGEST_SEGMENT = os.getenv("QUOTE_INGEST_SEGMENT", "/dev/shm/qsg_aggregation")
# 是否由本服务自动拉起 quote-ingest（默认 1=拉起）。
# 置 0 = 进程由外部/运维单独管理（快照段与 seal 事件段需由外部写入方提供）。
QUOTE_INGEST_AUTOSTART = os.getenv("QUOTE_INGEST_AUTOSTART", "1").strip().lower() not in {
    "0",
    "false",
    "no",
    "off",
}
MDBX_ROOT = os.getenv("QUOTE_MDBX_ROOT", "/srv/quote/data")
# quote-ingest 的 MDBX 消费游标目录（对应 Rust quote-ingest 的 CURSOR_DIR）
QUOTE_INGEST_CURSOR_DIR = os.getenv(
    "QUOTE_INGEST_CURSOR_DIR", "/nas/qsg_monitor/state/quote_ingest_cursor"
)
# 信号轮询间隔（秒）
POLL_INTERVAL = float(os.getenv("QUOTE_INGEST_POLL", "0.5"))

# 看板 6 张快照表的落库周期（秒）。展示值由 board/value_cache 实时供给（tick 级），
# 这里只决定「多久持久化一次」：5s 一拍，落库成功后清空缓存（下一拍 miss 回落库值）。
QSG_BOARD_WRITE_S = float(os.getenv("BOARD_SNAPSHOT_WRITE_S", "5"))

# 注：K 线信号（`kline_1min` / `kline_bar` 落库）已停用，见 docs/plan_remove_quote_ingest.md Step 1。

# ── 链路二：qsg-signal-live（单进程因子链路，见 qsg-aggregation
#    docs/plan_factor_chain_single_process.md）───────────────────────────────
# 交付物二进制名沿用 qsg-signal-live，但改由 qsg-aggregation 构建（包名 factor-live）：
# MDBX 直读 + 归并/timer/因子引擎同进程，无子进程、无管道。
QSG_SIGNAL_LIVE_BIN = os.getenv(
    "QSG_SIGNAL_LIVE_BIN",
    "/home/huajun/ai_projects/qsg-aggregation/target/release/qsg-signal-live",
)
# 8 个因子信号 .so（逗号分隔；默认按 hlib 构建目录拼）
_FACTOR_SIGNAL_NAMES = (
    "limit_up_time",
    "limit_up_cancel_v4",
    "limit_up_strength",
    "limit_up_jump",
    "limit_up_momentum",
    "auction_cancel",
    "f5_probe",
    "f6_auction",
)
# 因子信号 `.so` 目录：默认 `service/signals/`，**启动时扫目录加载**（无需逐个登记）。
# 目录内 `lib<factor>_signal.so` 会被加载；顺序见 `resolve_signal_paths`：
# 先按 `_FACTOR_SIGNAL_NAMES` 顺序排既有 8 个，其余（可插拔因子）按文件名排序追加。
SIGNALS_DIR = Path(
    os.getenv("QSG_SIGNALS_DIR", "").strip()
    # 84 特征模型的信号集放在仓库根的 `score_so/`（旧的 8 支仍在 service/signals/）
    or Path(__file__).resolve().parents[3] / "score_so"
)
SIGNAL_FILE_SUFFIX = ".so"
# 训练用信号（``*_training.so``）绝不进实时链路，扫目录时跳过。
SIGNAL_TRAINING_MARK = "_training.so"


def _signal_name_of(path: Path) -> str:
    """`liblimit_up_cancel_signal.so` → `limit_up_cancel`。"""
    stem = path.name
    if stem.startswith("lib"):
        stem = stem[3:]
    if stem.endswith(SIGNAL_FILE_SUFFIX):
        stem = stem[: -len(SIGNAL_FILE_SUFFIX)]
    if stem.endswith("_signal"):
        stem = stem[: -len("_signal")]
    return stem


def scan_signal_dir(
    directory: str | Path,
    factor_names: tuple[str, ...] = _FACTOR_SIGNAL_NAMES,
) -> list[str]:
    """扫目录取 `.so`，返回**有序**加载列表。

    顺序有语义：前 N 个按 `factor_names` 固定（因子段/输入列按此对齐），
    其余可插拔因子按文件名排序追加到尾部。`*_training.so` 直接忽略。
    """
    root = Path(directory)
    if not root.is_dir():
        raise FileNotFoundError(f"因子信号目录不存在：{root}")
    files = sorted(
        (p for p in root.iterdir() if p.is_file() and p.name.endswith(SIGNAL_FILE_SUFFIX)),
        key=lambda p: p.name,
    )
    files = [p for p in files if not p.name.endswith(SIGNAL_TRAINING_MARK)]
    by_name: dict[str, list[Path]] = {}
    for path in files:
        by_name.setdefault(_signal_name_of(path), []).append(path)
    ordered: list[str] = []
    seen: set[Path] = set()
    for name in factor_names:
        for path in by_name.get(name, []):
            ordered.append(str(path))
            seen.add(path)
    for path in files:  # 可插拔因子：排在契约因子之后
        if path not in seen:
            ordered.append(str(path))
    return ordered


def resolve_signal_paths(
    raw: str,
    *,
    factor_names: tuple[str, ...] = _FACTOR_SIGNAL_NAMES,
    default_dir: str | Path | None = None,
) -> list[str]:
    """把配置解析成 `.so` 路径列表：**目录 → 扫目录**；逗号串 → 原样（兼容旧配置）。"""
    items = [item.strip() for item in (raw or "").split(",") if item.strip()]
    if len(items) == 1 and Path(items[0]).is_dir():
        return scan_signal_dir(items[0], factor_names)
    if not items and default_dir is not None and Path(default_dir).is_dir():
        return scan_signal_dir(default_dir, factor_names)
    return items


QSG_SIGNAL_LIVE_SIGNALS = os.getenv("QSG_SIGNAL_LIVE_SIGNALS", str(SIGNALS_DIR))
QSG_FACTOR_SEGMENT = os.getenv("QSG_FACTOR_SEGMENT", "/dev/shm/qsg_factors")
QSG_FACTOR_FLUSH_MS = int(os.getenv("QSG_FACTOR_FLUSH_MS", "2000"))
# 因子快照表槽位（透传宿主 `--slots` / `--slot-size`；0 = 不传，用宿主默认 65536×1600）。
# **换信号集就要重算**：单槽可写 payload = slot_size - 80（key 区）。84 特征那 8 支的
# 单信号 payload 都 < 1.5KB，1600 够；249 特征那 11 支里有三支远超：
# snap_depth_book 43 字段 ≈2.7KB、snap_volatility 65 字段 ≈2.9KB、
# snap_ma_momentum 67 字段 ≈3.1KB —— 不调大到 >=4096，宿主会逐条报
# `payload 超槽`，这几个信号整段写不进去（其它信号照写，表现是「部分列永远 NaN」）。
QSG_FACTOR_SLOTS = int(os.getenv("QSG_FACTOR_SLOTS", "0"))
QSG_FACTOR_SLOT_SIZE = int(os.getenv("QSG_FACTOR_SLOT_SIZE", "0"))
# 第二条因子链的槽位（两套信号集的 payload 体量差很远，不共用一个值）。
QSG_FACTOR_SLOTS_LIVE = int(os.getenv("QSG_FACTOR_SLOTS_LIVE", "0"))
QSG_FACTOR_SLOT_SIZE_LIVE = int(os.getenv("QSG_FACTOR_SLOT_SIZE_LIVE", "0"))

# ── tick 出口（原 quote_live 进程，现由因子宿主 stdout 提供）───────────────
# 见 docs/plan_merge_quote_live_into_host.md。哪个因子链负责输出：
#   auto     = 有第二因子链（live 11 支）就用它，否则用主链
#   primary  = 主链（QSG_SIGNAL_LIVE_SIGNALS / QSG_FACTOR_SEGMENT）
#   live     = 第二因子链（QSG_SIGNAL_LIVE_SIGNALS_LIVE / QSG_FACTOR_SEGMENT_LIVE）
QSG_TICK_CHAIN = (os.getenv("QSG_TICK_CHAIN", "auto").strip().lower() or "auto")
# tick 行队列容量（行）。满 = 反压到宿主读线程（不丢 tick）。
QSG_TICK_QUEUE_MAX = int(os.getenv("QSG_TICK_QUEUE_MAX", "20000"))
# 是否续读 tick 游标（默认关 = 决策 2 的全天快进；打开后盘中重启跳过历史）。
QSG_TICK_RESUME = os.getenv("QSG_TICK_RESUME", "").strip().lower() in (
    "1", "true", "yes", "on",
)


def _slot_args(slots: int, slot_size: int) -> list[str]:
    """因子表的槽位参数（`--slots` / `--slot-size`）；未配置时返回空（用宿主默认）。"""
    args: list[str] = []
    if slots > 0:
        args += ["--slots", str(slots)]
    if slot_size > 0:
        args += ["--slot-size", str(slot_size)]
    return args
# 因子宿主内存围栏：单进程合并后不再用 RLIMIT_AS（与 MDBX mmap 的数十 GB
# 虚拟地址空间冲突），改由进程内 RSS 看门狗承担（宿主 --watchdog-anon-mb）。
# 看门狗阈值（MB，透传宿主；0=关闭）。
QSG_SIGNAL_LIVE_WATCHDOG_MB = int(
    os.getenv("QSG_SIGNAL_LIVE_WATCHDOG_MB", "4096")
)
# 盘后/联调：不做墙钟收盘收尾（否则当日 15:05 之后宿主一启动就退出→被反复重启）
QSG_SIGNAL_LIVE_NO_CLOSE_CHECK = os.getenv(
    "QSG_SIGNAL_LIVE_NO_CLOSE_CHECK", ""
).strip().lower() in ("1", "true", "yes", "on")
# 调试/联调灰度：只跑指定 6 位代码（逗号分隔；透传宿主）
QSG_SIGNAL_LIVE_SYMBOLS = os.getenv("QSG_SIGNAL_LIVE_SYMBOLS", "").strip()
# 归并模式灰度（透传宿主 `--merge-mode`）：watermark | independent。
# 空 = 按模式推导（live→independent，replay→watermark）。
QSG_SIGNAL_LIVE_MERGE_MODE = os.getenv("QSG_SIGNAL_LIVE_MERGE_MODE", "").strip()
# 读纪律每轮每类最多读的批数（透传宿主 `--round-batches`；空 = 宿主默认 8，0=不限）
QSG_SIGNAL_LIVE_ROUND_BATCHES = os.getenv(
    "QSG_SIGNAL_LIVE_ROUND_BATCHES", ""
).strip()
# 每轮每类时间预算毫秒（透传宿主 `--round-span-ms`；空 = 宿主默认 0=不限）
QSG_SIGNAL_LIVE_ROUND_SPAN_MS = os.getenv(
    "QSG_SIGNAL_LIVE_ROUND_SPAN_MS", ""
).strip()
# 起始读位置（透传宿主 `--start-tick` / `--start-order`）：空 = 从当日第一条读。
# 用途：盘中重启跳过历史。宿主没有断点续传（读位置不落盘），所以想「不重放」
# 时由外部把当前读到的 ticks/orders 填进来；信号状态会从该点冷启动。
QSG_SIGNAL_LIVE_START_TICK = os.getenv("QSG_SIGNAL_LIVE_START_TICK", "").strip()
QSG_SIGNAL_LIVE_START_ORDER = os.getenv("QSG_SIGNAL_LIVE_START_ORDER", "").strip()
# 回放起始 RecvIdx（空 = 从 1）：用于「直接从 09:15 开始」这类跳段回放。
# 同时作用于 quote-ingest（快照表来源）与 qsg-signal-live（因子链）；
# 只影响 replay，live 仍走上面的续跑起点/游标。
QSG_REPLAY_START_RECV_IDX = os.getenv("QSG_REPLAY_START_RECV_IDX", "").strip()
QSG_REPLAY_START_ORDER_RECV_IDX = os.getenv(
    "QSG_REPLAY_START_ORDER_RECV_IDX", ""
).strip()
# 配速（透传宿主 `--speed`）：空 = 全速。给 1 = 按 1 倍实时节奏睡，压 CPU 用。
QSG_SIGNAL_LIVE_SPEED = os.getenv("QSG_SIGNAL_LIVE_SPEED", "").strip()
# 交易所时间截断（透传 qsg-signal-live 的 `--close-tick-time HH:MM:SS`）：只喂
# <= 该时刻的事件，读完 EOF 收尾退出 → **精确定点**，落点与墙钟/机器快慢无关。
# 只对 qsg-signal-live 生效：老链路 `quote-ingest` 不支持该参数（传了会 rc=1 退出），
# 它的定点靠"因子链收尾后立即 SIGSTOP 快照链"（见 tools/ 里的回放脚本说明）。
QSG_CLOSE_TICK_TIME = os.getenv("QSG_CLOSE_TICK_TIME", "").strip()
QSG_CLOSE_GRACE_MS = os.getenv("QSG_CLOSE_GRACE_MS", "").strip()

# 第二条因子链（可选）：同一宿主二进制、另一套 `.so`、另一个因子段。
# 用途：新旧两套因子并行出分（如 live 10s 网格版 vs 旧版），Runner 按模型映射段。
# 空 `QSG_FACTOR_SEGMENT_LIVE` = 不启用。
QSG_FACTOR_SEGMENT_LIVE = os.getenv("QSG_FACTOR_SEGMENT_LIVE", "").strip()
QSG_SIGNAL_LIVE_SIGNALS_LIVE = os.getenv("QSG_SIGNAL_LIVE_SIGNALS_LIVE", "").strip()
QSG_SIGNAL_LIVE_START_TICK_LIVE = os.getenv("QSG_SIGNAL_LIVE_START_TICK_LIVE", "").strip()
QSG_SIGNAL_LIVE_START_ORDER_LIVE = os.getenv("QSG_SIGNAL_LIVE_START_ORDER_LIVE", "").strip()
# 当前交易日提示文件：signal_ingest 启动（live/replay）时写入，供独立进程
# （MultiRunner）判断该给哪个 trade_date 出分，不依赖看板池表的 MAX(date)。
# 原因：竞价入池改为「分数驱动」后，池表可能暂时没有当日行，Runner 若取
# MAX(date) 会回落到昨日，形成「没池→不出分→没池」的死循环。
QSG_TRADE_DATE_FILE = os.getenv("QSG_TRADE_DATE_FILE", "/dev/shm/qsg_trade_date")

# ── 链路三：进程内打分（factor_store → limit_up 模型 → strategy_score）────────
# 灰度开关（P4-07）：runner = 旧进程内打分关闭，正式输出由 supervisor/Runner 负责；
# in_process = 保持旧链路（默认，双跑/回退期）。切换只改环境变量，不改代码。
def resolve_scoring_runtime(
    runtime: str | None, score_enabled: str | None
) -> tuple[str, bool]:
    """解析灰度模式（纯函数，便于测试）：返回 `(runtime, legacy_enabled)`。

    `runner` 强制关闭旧进程内打分（即使 `QSG_SCORE_ENABLED=1`）；
    未知取值按 `in_process` 处理。
    """
    mode = (runtime or "in_process").strip().lower()
    if mode not in ("runner", "in_process"):
        logger.warning(
            "signal ingest: 未知 QSG_SCORING_RUNTIME=%s，按 in_process 处理", runtime
        )
        mode = "in_process"
    enabled = (score_enabled or "1").strip().lower() in ("1", "true", "yes", "on")
    return mode, mode != "runner" and enabled


QSG_SCORING_RUNTIME, QSG_SCORE_ENABLED = resolve_scoring_runtime(
    os.getenv("QSG_SCORING_RUNTIME"), os.getenv("QSG_SCORE_ENABLED")
)
_SCORE_PACKAGE_DIR = Path(__file__).resolve().parents[1] / "score"
QSG_SCORE_MODEL_DIR = os.getenv(
    "QSG_SCORE_MODEL_DIR",
    str(_SCORE_PACKAGE_DIR / "model"),
)
QSG_SCORE_INTERVAL = float(os.getenv("QSG_SCORE_INTERVAL", "5"))
QSG_SCORE_DB = os.getenv(
    "QSG_SCORE_DB", os.getenv("IMMUTABLE_DB", "/nas/qsg_monitor/state/immutable.db")
)


def _resolve_factor_poll() -> bool:
    """因子表轮询开关：``auto`` = 跟随进程内打分开关。

    ``factor_store`` 的唯一消费者是链路三（进程内打分，见 ``_run_score``）。打分关闭时
    整条链路无人读，轮询（65k 槽扫描 + 每拍解码十几 MB JSON）纯属白工——回放期间还会
    把 0.5s 心跳卡住几百毫秒。``QSG_FACTOR_POLL=1`` 可强制开启（排查因子落地时用）。
    """
    raw = (os.getenv("QSG_FACTOR_POLL") or "auto").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return QSG_SCORE_ENABLED


QSG_FACTOR_POLL = _resolve_factor_poll()

# 宿主崩溃自动重启：退避序列（秒）/ 计数窗口 / 窗口内最大次数。
# 口径与 gate.RESTART_* 一致（决定 4）：链路一（quote-ingest）用同一套预算。
_FACTOR_RESTART_BACKOFF = RESTART_BACKOFF
_FACTOR_RESTART_WINDOW = RESTART_WINDOW
_FACTOR_RESTART_MAX = RESTART_MAX


class SignalIngestManager:
    """管理 quote-ingest / qsg-signal-live 两条子进程链路与共享内存轮询。"""

    def __init__(self) -> None:
        self._proc: asyncio.subprocess.Process | None = None
        self._factor_proc: asyncio.subprocess.Process | None = None
        self._poll_task: asyncio.Task | None = None
        self._reader = ShmSignalReader(QUOTE_INGEST_SEGMENT)
        self._factor_reader = FactorTableReader(QSG_FACTOR_SEGMENT)
        self._score_engine: ScoreEngine | None = None
        self._model_load_task: asyncio.Task | None = None
        self._score_model_ready = False
        self._score_model_error = ""
        self._score_failed_count = 0
        self._score_last_success_at: float | None = None
        # 因子信号：目录 → 启动时扫目录（无位置依赖）；兼容旧的逗号串配置。
        try:
            self._factor_signals = resolve_signal_paths(
                QSG_SIGNAL_LIVE_SIGNALS, default_dir=SIGNALS_DIR
            )
        except FileNotFoundError as exc:
            self._factor_signals = []
            logger.error("signal ingest: %s", exc)
        self._mode = "live"  # 当前模式（供前端查询）
        self._date = ""      # 当前交易日（落 SQLite 用）
        self._last_board_tick = -1  # 上次看板快照写入时的 tick_count（不变=无新行情）
        self._last_board_write = 0.0  # 上次看板落库时刻（monotonic，按 QSG_BOARD_WRITE_S 节流）
        self._speed = 0.0    # 回放倍速（0=极速；仅链路一支持）
        self._paused = False  # 暂停状态（SIGSTOP/SIGCONT）
        self._degraded = ""   # 非空 = 链路一降级原因（如二进制缺失）
        self._factor_degraded = ""  # 非空 = 链路二降级原因
        self._active = False  # 是否已启动（轮询循环存活条件）
        self._factor_closed = False  # 宿主已正常收盘退出（非降级，不再重启）
        self._score_degraded = ""    # 非空 = 进程内打分降级/跳过原因
        self._score_last_run = 0.0
        self._score_signature: int | None = None
        self._score_pool: set[str] | None = None
        self._factor_sync_ok = False
        self._score_factor_generation: int | None = None
        self._factor_restarts: list[float] = []  # 宿主重启时间戳（monotonic）
        self._factor_next_retry = 0.0
        # 准入模型封板概率快照（盘中表「分数驱动」入池用；1s TTL，避免 0.5s 轮询打库）
        self._seal_probs: dict[str, float] = {}
        self._seal_probs_at = 0.0
        # 门闩（决定 2/3）：等待任务与 generation
        self._startup_task: asyncio.Task | None = None
        self._gate_gen = 0
        # 链路一监督（决定 4/5）：stderr 尾部 + 退避预算 + 正常退出标记
        self._proc_tail = StderrTail()
        self._proc_budget = RetryBudget()
        self._proc_next_retry = 0.0
        self._proc_closed = False
        self._factor_tail = StderrTail()
        # ── 第二条因子链（可选）──
        self._factor_live = bool(QSG_FACTOR_SEGMENT_LIVE and QSG_SIGNAL_LIVE_SIGNALS_LIVE)
        self._factor_live_signals: list[str] = []
        if self._factor_live:
            try:
                self._factor_live_signals = resolve_signal_paths(
                    QSG_SIGNAL_LIVE_SIGNALS_LIVE
                )
            except FileNotFoundError as exc:
                self._factor_live_signals = []
                logger.error("signal ingest: 第二因子链 %s", exc)
        self._factor_live_proc: asyncio.subprocess.Process | None = None
        self._factor_live_degraded = ""
        self._factor_live_closed = False
        self._factor_live_restarts: list[float] = []
        self._factor_live_next_retry = 0.0
        self._factor_live_tail = StderrTail()
        # ── tick 出口（quote_live 协议；见 docs/plan_merge_quote_live_into_host.md）──
        self._tick_queue: asyncio.Queue | None = None
        self._tick_drain: asyncio.Task | None = None
        self._tick_owner = ""          # "primary" | "live" | ""（本期由哪条链输出）
        self._tick_out_enabled = True  # CSV 回放等场景不需要 stdout tick 流

    # ── 对外状态 ────────────────────────────────────────────────
    @property
    def mode(self) -> str:
        return self._mode

    @property
    def date(self) -> str:
        return self._date

    @property
    def running(self) -> bool:
        """链路一（quote-ingest）是否在跑。"""
        return self._proc is not None and self._proc.returncode is None

    @property
    def factor_running(self) -> bool:
        """链路二（qsg-signal-live）是否在跑。"""
        return self._factor_proc is not None and self._factor_proc.returncode is None

    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def speed(self) -> float:
        return self._speed

    @property
    def degraded(self) -> str:
        """链路一降级原因；空串表示未降级。"""
        return self._degraded

    @property
    def factor_degraded(self) -> str:
        """链路二降级原因；空串表示未降级。"""
        return self._factor_degraded

    @property
    def factor_live_running(self) -> bool:
        """第二条因子链（live 因子集）是否在跑。"""
        return (
            self._factor_live_proc is not None
            and self._factor_live_proc.returncode is None
        )

    @property
    def factor_live_degraded(self) -> str:
        """第二条因子链降级原因；空串表示未降级/未启用。"""
        return self._factor_live_degraded

    @property
    def factor_closed(self) -> bool:
        """宿主是否已正常收盘退出（非降级、不再自动重启）。"""
        return self._factor_closed

    @property
    def score_running(self) -> bool:
        """链路三（进程内打分引擎）是否已启用。"""
        return self._score_engine is not None

    @property
    def score_degraded(self) -> str:
        """链路三跳过/降级原因；空串表示正常。"""
        return self._score_degraded

    # ── tick 出口（quote_live 协议）────────────────────────────
    # 见 docs/plan_merge_quote_live_into_host.md：因子宿主读线程把原始 tick 按
    # quote_live 的 JSONL 协议写到 stdout；本管理器抽到有界队列，供 QuoteControl
    # 单一订阅者消费（满 = 反压到读线程，不丢 tick）。

    def _new_tick_queue(self) -> asyncio.Queue:
        return asyncio.Queue(maxsize=QSG_TICK_QUEUE_MAX)

    def _reset_tick_feed(self) -> None:
        """换模式/停止：唤醒旧订阅者（None），并换一个新队列。

        旧队列里残留的行不能泄漏到新模式（例如 live→replay 时旧 tick 混进来）。
        """
        old = self._tick_queue
        self._tick_queue = self._new_tick_queue()
        if old is not None:
            try:
                old.put_nowait(None)
            except asyncio.QueueFull:
                pass

    async def subscribe_ticks(self):
        """订阅宿主 stdout 的 tick JSONL（单订阅者：QuoteControl）。

        换模式/停止时队列被换新 → 旧订阅者收到 None 结束；宿主崩溃重启时
        队列不变，订阅自动续上（重启后从当日第一条重放，见决策 2）。
        """
        q = self._tick_queue
        if q is None:
            q = self._new_tick_queue()
            self._tick_queue = q
        while True:
            line = await q.get()
            if line is None:
                return
            yield line

    async def _drain_tick_stdout(self, proc: asyncio.subprocess.Process, tag: str) -> None:
        """把宿主 stdout 的 tick 行抽进队列；队列满则等待（背压 → 宿主停读）。"""
        q = self._tick_queue
        if q is None or proc.stdout is None:
            return
        n = 0
        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                if not line.strip():
                    continue
                while True:
                    try:
                        q.put_nowait(line)
                        break
                    except asyncio.QueueFull:
                        # 背压：等消费者。停止/换模式由 stop() 取消本任务，
                        # 不能按 _active 提前返回（启动窗口里 _active 还是 False）。
                        await asyncio.sleep(0.005)
                n += 1
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("signal ingest: tick 出口读取失败(%s): %s", tag, exc)
        finally:
            logger.info("signal ingest: tick 出口结束（%s，%d 行）", tag, n)

    def _start_tick_drain(self, proc: asyncio.subprocess.Process, tag: str) -> None:
        if self._tick_drain is not None and not self._tick_drain.done():
            self._tick_drain.cancel()
        self._tick_drain = asyncio.create_task(self._drain_tick_stdout(proc, tag))

    def _resolve_tick_owner(self) -> str:
        """本期由哪条因子链输出 tick：explicit > 有第二链用第二链 > 主链。"""
        if QSG_TICK_CHAIN in ("primary", "live"):
            return QSG_TICK_CHAIN
        return "live" if (self._factor_live and self._factor_live_ready()) else "primary"

    def _tick_out_args(self, chain: str) -> list[str]:
        """给指定链拼 `--tick-out` 参数（仅当它被选为 tick 出口）。"""
        if not self._tick_out_enabled or self._tick_owner != chain:
            return []
        args = ["--tick-out"]
        if QSG_TICK_RESUME:
            # 兜底开关：盘中重启跳过历史（默认走决策 2 的全天快进）。
            try:
                from .mdbx_source import MdbxCursorStore

                start = MdbxCursorStore().load(self._date)
            except Exception:  # noqa: BLE001
                start = 1
            args += ["--tick-out-start", str(max(1, start))]
        return args

    # ── 就绪检查 ────────────────────────────────────────────────
    def _log_factor_signals(self) -> None:
        """启动时打印实际加载的因子信号清单（含目录来源、缺失契因子、跳过项）。"""
        paths = self._factor_signals
        logger.info(
            "signal ingest: 因子信号 %d 支（来源=%s）：%s",
            len(paths),
            QSG_SIGNAL_LIVE_SIGNALS,
            ", ".join(_signal_name_of(Path(p)) for p in paths) or "（空）",
        )
        loaded = {_signal_name_of(Path(p)) for p in paths}
        missing = [n for n in _FACTOR_SIGNAL_NAMES if n not in loaded]
        if missing:
            logger.warning("signal ingest: 缺少契约因子信号 %s（因子段将缺这几列）", missing)
        extra = sorted(loaded - set(_FACTOR_SIGNAL_NAMES))
        if extra:
            logger.info("signal ingest: 可插拔因子 %s（不在 FACTOR_NAMES 契约内，仅入因子段）", extra)
        if not paths:
            self._factor_degraded = f"因子信号目录为空：{QSG_SIGNAL_LIVE_SIGNALS}"
            logger.error("signal ingest: %s", self._factor_degraded)

    def _log_factor_live_signals(self) -> None:
        """打印第二条因子链实际加载的 .so 清单。"""
        if not self._factor_live:
            return
        paths = self._factor_live_signals
        logger.info(
            "signal ingest: 第二因子链 %d 支（来源=%s）：%s",
            len(paths),
            QSG_SIGNAL_LIVE_SIGNALS_LIVE,
            ", ".join(_signal_name_of(Path(p)) for p in paths) or "（空）",
        )
        if not paths:
            self._factor_live_degraded = (
                f"第二因子链信号目录为空：{QSG_SIGNAL_LIVE_SIGNALS_LIVE}"
            )
            logger.error("signal ingest: %s", self._factor_live_degraded)

    @staticmethod
    def _binary_ready() -> bool:
        """quote-ingest 二进制是否可用（本机可能没有 Rust 工具链）。"""
        return os.path.isfile(QUOTE_INGEST_BIN) and os.access(QUOTE_INGEST_BIN, os.X_OK)

    @staticmethod
    def _factor_binary_ready() -> bool:
        """链路二所需二进制/信号是否齐备。"""
        return (
            os.path.isfile(QSG_SIGNAL_LIVE_BIN)
            and os.access(QSG_SIGNAL_LIVE_BIN, os.X_OK)
            and bool(QSG_SIGNAL_LIVE_SIGNALS.strip())
        )

    def _factor_live_ready(self) -> bool:
        """第二条因子链是否具备静态启动条件（未配置时恒 False）。"""
        return (
            self._factor_live
            and os.path.isfile(QSG_SIGNAL_LIVE_BIN)
            and os.access(QSG_SIGNAL_LIVE_BIN, os.X_OK)
            and bool(self._factor_live_signals)
            and bool(QSG_FACTOR_SEGMENT_LIVE)
        )

    @staticmethod
    def _score_ready() -> bool:
        """链路三是否具备静态启动条件。"""
        manifest = Path(QSG_SCORE_MODEL_DIR) / "manifest.json"
        predict = _SCORE_PACKAGE_DIR / "limit_up" / "predict.py"
        return QSG_SCORE_ENABLED and manifest.is_file() and predict.is_file()

    @staticmethod
    def _write_trade_date_hint(date: str) -> None:
        """把当前 trade_date 写到共享提示文件（原子替换；失败不影响启动）。"""
        if not date:
            return
        path = Path(QSG_TRADE_DATE_FILE)
        try:
            tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
            tmp.write_text(date, encoding="utf-8")
            os.replace(tmp, path)
        except OSError as exc:  # pragma: no cover - /dev/shm 异常
            logger.warning("signal ingest: 写 trade_date 提示失败 %s: %s", path, exc)

    @staticmethod
    def _today() -> str:
        # 与 QUOTE_TRADE_DATE 注入点保持一致（交易日历用同一个「今天」概念）
        return trade_calendar.today_str()

    # ── 命令构造 ────────────────────────────────────────────────
    def _build_cmd(self, mode: str, date: str, speed: float = 0.0) -> list[str]:
        """构建 quote-ingest 启动命令。"""
        db_dir = os.path.join(MDBX_ROOT, date or self._today())
        cmd = [QUOTE_INGEST_BIN, db_dir, "--segment", QUOTE_INGEST_SEGMENT]
        if mode == "replay":
            # 回放可用 QSG_REPLAY_START_RECV_IDX 跳段（如直接从 09:15 开始）；
            # 空值 = 从当日第一条。
            start = QSG_REPLAY_START_RECV_IDX or "1"
            cmd += ["--start", start, "--catchup"]
            if speed > 0:
                cmd += ["--speed", str(speed)]
            # 注意：`quote-ingest`（老链路）**不支持** --close-tick-time，
            # 传进去会让它打印 usage 后 rc=1 退出（实测 crash 循环）。
            # 交易所时间截断只给 qsg-signal-live；链路一的定点见 QSG 文档说明。
        return cmd

    def _build_factor_cmd(self, mode: str) -> list[str]:
        """构建 qsg-signal-live（单进程因子链路）启动命令。"""
        cmd = [
            QSG_SIGNAL_LIVE_BIN,
            "--db-root", MDBX_ROOT,
            "--date", self._date,
            "--segment", QSG_FACTOR_SEGMENT,
            "--flush-interval-ms", str(QSG_FACTOR_FLUSH_MS),
            "--watchdog-anon-mb", str(QSG_SIGNAL_LIVE_WATCHDOG_MB),
        ]
        cmd += _slot_args(QSG_FACTOR_SLOTS, QSG_FACTOR_SLOT_SIZE)
        for so in self._factor_signals:
            cmd += ["--signal", so]
        if mode == "replay":
            cmd.append("--catchup")
        if QSG_SIGNAL_LIVE_MERGE_MODE:
            cmd += ["--merge-mode", QSG_SIGNAL_LIVE_MERGE_MODE]
        if QSG_SIGNAL_LIVE_ROUND_BATCHES:
            cmd += ["--round-batches", QSG_SIGNAL_LIVE_ROUND_BATCHES]
        if QSG_SIGNAL_LIVE_ROUND_SPAN_MS:
            cmd += ["--round-span-ms", QSG_SIGNAL_LIVE_ROUND_SPAN_MS]
        # 配速：replay 用调用方传入的倍速（与 quote-ingest 同节奏）；live 用
        # QSG_SIGNAL_LIVE_SPEED（通常空=全速，给 1 = 按 1 倍实时跟随）。
        # 宿主只在 --catchup 下生效；replay 已经带了 --catchup。
        if mode == "replay":
            if self._speed > 0:
                cmd += ["--speed", str(self._speed)]
        elif QSG_SIGNAL_LIVE_SPEED:
            cmd += ["--speed", QSG_SIGNAL_LIVE_SPEED]
        # 起始读位置：live 用续跑位置（盘中重启跳过历史）；replay 用可选的
        # QSG_REPLAY_START_* 跳段，未配置时从当日第一条开始。
        if mode == "replay":
            if QSG_REPLAY_START_RECV_IDX:
                cmd += ["--start-tick", QSG_REPLAY_START_RECV_IDX]
            if QSG_REPLAY_START_ORDER_RECV_IDX:
                cmd += ["--start-order", QSG_REPLAY_START_ORDER_RECV_IDX]
        else:
            if QSG_SIGNAL_LIVE_START_TICK:
                cmd += ["--start-tick", QSG_SIGNAL_LIVE_START_TICK]
            if QSG_SIGNAL_LIVE_START_ORDER:
                cmd += ["--start-order", QSG_SIGNAL_LIVE_START_ORDER]
        if QSG_CLOSE_TICK_TIME:
            cmd += ["--close-tick-time", QSG_CLOSE_TICK_TIME]
            if QSG_CLOSE_GRACE_MS:
                cmd += ["--close-grace-ms", QSG_CLOSE_GRACE_MS]
        if QSG_SIGNAL_LIVE_NO_CLOSE_CHECK:
            cmd.append("--no-close-check")
        if QSG_SIGNAL_LIVE_SYMBOLS:
            cmd += ["--symbols", QSG_SIGNAL_LIVE_SYMBOLS]
        cmd += self._tick_out_args("primary")
        return cmd

    def _build_factor_cmd_live(self, mode: str) -> list[str]:
        """构建第二条因子链（live 因子集）启动命令。"""
        cmd = [
            QSG_SIGNAL_LIVE_BIN,
            "--db-root", MDBX_ROOT,
            "--date", self._date,
            "--segment", QSG_FACTOR_SEGMENT_LIVE,
            "--flush-interval-ms", str(QSG_FACTOR_FLUSH_MS),
            "--watchdog-anon-mb", str(QSG_SIGNAL_LIVE_WATCHDOG_MB),
        ]
        cmd += _slot_args(QSG_FACTOR_SLOTS_LIVE, QSG_FACTOR_SLOT_SIZE_LIVE)
        for so in self._factor_live_signals:
            cmd += ["--signal", so]
        if mode == "replay":
            cmd.append("--catchup")
        if QSG_SIGNAL_LIVE_MERGE_MODE:
            cmd += ["--merge-mode", QSG_SIGNAL_LIVE_MERGE_MODE]
        if QSG_SIGNAL_LIVE_ROUND_BATCHES:
            cmd += ["--round-batches", QSG_SIGNAL_LIVE_ROUND_BATCHES]
        if QSG_SIGNAL_LIVE_ROUND_SPAN_MS:
            cmd += ["--round-span-ms", QSG_SIGNAL_LIVE_ROUND_SPAN_MS]
        if mode == "replay":
            if self._speed > 0:
                cmd += ["--speed", str(self._speed)]
        elif QSG_SIGNAL_LIVE_SPEED:
            cmd += ["--speed", QSG_SIGNAL_LIVE_SPEED]
        if mode == "replay":
            if QSG_REPLAY_START_RECV_IDX:
                cmd += ["--start-tick", QSG_REPLAY_START_RECV_IDX]
            if QSG_REPLAY_START_ORDER_RECV_IDX:
                cmd += ["--start-order", QSG_REPLAY_START_ORDER_RECV_IDX]
        else:
            if QSG_SIGNAL_LIVE_START_TICK_LIVE:
                cmd += ["--start-tick", QSG_SIGNAL_LIVE_START_TICK_LIVE]
            if QSG_SIGNAL_LIVE_START_ORDER_LIVE:
                cmd += ["--start-order", QSG_SIGNAL_LIVE_START_ORDER_LIVE]
        if QSG_CLOSE_TICK_TIME:
            cmd += ["--close-tick-time", QSG_CLOSE_TICK_TIME]
            if QSG_CLOSE_GRACE_MS:
                cmd += ["--close-grace-ms", QSG_CLOSE_GRACE_MS]
        if QSG_SIGNAL_LIVE_NO_CLOSE_CHECK:
            cmd.append("--no-close-check")
        if QSG_SIGNAL_LIVE_SYMBOLS:
            cmd += ["--symbols", QSG_SIGNAL_LIVE_SYMBOLS]
        cmd += self._tick_out_args("live")
        return cmd

    # ── 游标 / 段清理 ──────────────────────────────────────────
    def _resolve_start(self, mode: str, date: str) -> int:
        """解析 quote-ingest 实际使用的起始 RecvIdx。

        - replay 模式：总是 1（从头重放）
        - live 模式：读 quote-ingest 游标文件（无则 1）

        用于判断是否「从头重放」——若是，需重置 shm_reader 游标，
        否则 send_seq 重新从 1 开始，而 shm_reader 游标残留会读不到新信号。
        """
        if mode == "replay":
            return 1
        cursor_file = os.path.join(QUOTE_INGEST_CURSOR_DIR, f"{date or self._today()}.txt")
        try:
            with open(cursor_file) as f:
                return int(f.read().strip())
        except (FileNotFoundError, ValueError):
            return 1

    @staticmethod
    def _reset_segment(segment: str) -> None:
        """删除旧共享内存段（flink + shmem），让写端重新创建空段。

        避免模式切换/重启时信号累积爆满：重放会向旧段追加，
        多次切换后超过段容量（payload too large）。
        """
        try:
            with open(segment, "r") as f:
                unique_id = f.read().strip()
            shmem_path = "/dev/shm/" + unique_id.lstrip("/")
            if os.path.exists(shmem_path):
                os.remove(shmem_path)
        except (FileNotFoundError, OSError):
            pass
        try:
            os.remove(segment)
        except (FileNotFoundError, OSError):
            pass

    # ── 启动 / 停止 ────────────────────────────────────────────
    async def start(
        self,
        mode: str,
        date: str = "",
        speed: float = 0.0,
        tick_out: bool = True,
    ) -> None:
        """启动两条链路（各自独立降级）+ 共享内存轮询。

        ``tick_out``：是否让因子宿主输出 tick JSONL（CSV 回放等不需要 tick 流的
        场景置 False，避免 stdout 无人读取把宿主读线程堵住）。
        """
        await self.stop()
        self._mode = mode
        self._date = date or self._today()
        self._tick_out_enabled = tick_out
        # 新会话：换新队列，结束上一会话的订阅者（旧 tick 不泄漏到新模式）。
        self._reset_tick_feed()
        self._write_trade_date_hint(self._date)
        self._speed = speed
        self._paused = False
        self._degraded = ""
        self._factor_degraded = ""
        self._factor_closed = False
        self._score_degraded = ""
        self._score_engine = None
        self._model_load_task = None
        self._score_model_ready = False
        self._score_model_error = ""
        self._score_failed_count = 0
        self._score_last_success_at = None
        self._score_last_run = 0.0
        self._score_signature = None
        self._score_pool = None
        self._factor_sync_ok = False
        self._score_factor_generation = None
        self._factor_restarts = []
        self._factor_next_retry = 0.0
        self._gate_gen = 0
        self._startup_task = None
        self._proc_tail = StderrTail()
        self._proc_budget = RetryBudget()
        self._proc_next_retry = 0.0
        self._proc_closed = False
        self._factor_tail = StderrTail()
        # ── 第二条因子链（可选）──
        self._factor_live = bool(QSG_FACTOR_SEGMENT_LIVE and QSG_SIGNAL_LIVE_SIGNALS_LIVE)
        self._factor_live_signals: list[str] = []
        if self._factor_live:
            try:
                self._factor_live_signals = resolve_signal_paths(
                    QSG_SIGNAL_LIVE_SIGNALS_LIVE
                )
            except FileNotFoundError as exc:
                self._factor_live_signals = []
                logger.error("signal ingest: 第二因子链 %s", exc)
        self._factor_live_proc: asyncio.subprocess.Process | None = None
        self._factor_live_degraded = ""
        self._factor_live_closed = False
        self._factor_live_restarts: list[float] = []
        self._factor_live_next_retry = 0.0
        self._factor_live_tail = StderrTail()

        # 每次启链路都重扫目录：新丢进来的 .so 在本次启动即生效（依然算「启动时加载」）。
        try:
            self._factor_signals = resolve_signal_paths(
                QSG_SIGNAL_LIVE_SIGNALS, default_dir=SIGNALS_DIR
            )
        except FileNotFoundError as exc:
            self._factor_signals = []
            logger.error("signal ingest: %s", exc)
        self._log_factor_signals()
        self._log_factor_live_signals()

        # 回放切换：清空当日 6 张看板快照表——后端初始 live 阶段（续传游标、全速）会先写入
        # 一批盘中行，不清理会让回放页面残留 live 时点的旧数据。
        if mode == "replay":
            from ..board.sources import reset_board_snapshots, reset_score_snapshots

            await asyncio.to_thread(reset_board_snapshots, self._date)
            # 分数也清空：否则 09:20 入池会读到实盘/上次回放的收盘分数（lookahead）。
            await asyncio.to_thread(reset_score_snapshots, self._date)

        # 当日 MDBX 库 09:15 才由 quote_server 创建（后端 09:00 启动）：
        #   - 决定 1：非交易日不进入等待（日历判定见 trade_calendar）
        #   - 决定 2/3：交易日先挂门闩，打开后再统一启动三条链路
        # 注意：只在「确实有链路要跑」时才等门闩；全部静态不可用则立即降级返回。
        if mode == "live" and (self._binary_ready() or self._factor_binary_ready()):
            # strict=False：日历不可用时保守按交易日处理（等待门闩）。
            # Q1 甲的「报错退出」由 QuoteControl 的 live 路径（strict=True）负责，
            # 两条路径共享同一份判定缓存，谁先跑都不会漏掉退出语义。
            trade_date = trade_calendar.resolve_trade_date(strict=False)
            if trade_date is None:
                self._active = False
                logger.info("signal ingest: %s 非交易日，两条 Rust 链路不启动", self._date)
                return
            self._date = trade_date
            self._mark_unavailable_links()
            # 链路三（进程内打分）不依赖当日 MDBX：立即启用，把模型预加载放在等待期里做
            self._enable_score_link()
            self._gate_gen = mdbx_gate.arm(self._date)
            self._startup_task = asyncio.create_task(
                self._after_gate(self._gate_gen, mode, self._date, speed),
                name="signal-ingest-gate",
            )
            logger.info(
                "signal ingest: 等待当日 MDBX 门闩（date=%s db=%s），打开后启动两条 Rust 链路",
                self._date, db_dir(self._date),
            )
            return

        await self._launch(mode, date, speed)

    def _mark_unavailable_links(self) -> None:
        """门闩等待期间先把「静态不可用」的链路标出来（与 _launch 口径一致）。"""
        if QUOTE_INGEST_AUTOSTART and not self._binary_ready():
            self._degraded = f"quote-ingest 不可用: {QUOTE_INGEST_BIN}"
            logger.warning("signal ingest: %s，封板/K线链路降级", self._degraded)
        if not self._factor_binary_ready():
            self._factor_degraded = (
                f"qsg-signal-live 不可用: {QSG_SIGNAL_LIVE_BIN} / "
                f"信号: {QSG_SIGNAL_LIVE_SIGNALS}"
            )
            logger.warning("signal ingest: %s，因子链路降级", self._factor_degraded)
        if self._factor_live and not self._factor_live_ready():
            self._factor_live_degraded = (
                f"第二因子链不可用: {QSG_SIGNAL_LIVE_BIN} / "
                f"信号: {QSG_SIGNAL_LIVE_SIGNALS_LIVE}"
            )
            logger.warning("signal ingest: %s", self._factor_live_degraded)

    def _enable_score_link(self) -> bool:
        """链路三：进程内打分引擎 + 模型预加载（幂等）。

        不依赖当日 MDBX，所以不等门闩 —— 09:00 就把模型预热好，09:15 数据一
        到就能出分。
        """
        if self._score_engine is not None:
            return True
        if self._score_ready():
            self._score_engine = build_default_score_engine(
                QSG_SCORE_MODEL_DIR or None,
                QSG_SCORE_DB,
            )
            self._model_load_task = asyncio.create_task(self._load_score_model())
            logger.info(
                "signal ingest: 进程内打分引擎已启用 trade_date=%s "
                "model_dir=%s interval=%ss",
                self._date,
                QSG_SCORE_MODEL_DIR,
                QSG_SCORE_INTERVAL,
            )
            return True
        if QSG_SCORING_RUNTIME == "runner":
            self._score_degraded = "进程内打分已关闭（QSG_SCORING_RUNTIME=runner）"
        elif not QSG_SCORE_ENABLED:
            self._score_degraded = "进程内打分已关闭（QSG_SCORE_ENABLED=0）"
        else:
            self._score_degraded = (
                f"进程内打分不可用（model_dir={QSG_SCORE_MODEL_DIR}）"
            )
        logger.info("signal ingest: %s，打分链路跳过", self._score_degraded)
        return False

    async def _after_gate(self, gen: int, mode: str, date: str, speed: float) -> None:
        """门闩打开后统一启动三条链路（决定 3）。"""
        outcome = await mdbx_gate.wait(gen)
        if outcome != OPEN:
            logger.warning(
                "signal ingest: 门闩未打开（%s），两条 Rust 链路不启动 date=%s",
                outcome, self._date,
            )
            return
        logger.info("signal ingest: 门闩已打开，启动两条 Rust 链路 date=%s", self._date)
        await self._launch(mode, date, speed)

    async def _launch(self, mode: str, date: str, speed: float) -> None:
        """真正启动三条链路（各自独立降级）+ 共享内存轮询。"""
        started = False
        # 传进来的 date 可能是空（live 由日历解析）——统一落到已解析的 self._date，
        # 避免 cmd 里的 db 目录与 self._date 不一致（曾踩过：库里日期差一天）。
        date = date or self._date or self._today()
        # tick 出口归属（原 quote_live 的职责）：每次启动/切换重新解析。
        self._tick_owner = self._resolve_tick_owner() if self._tick_out_enabled else ""
        if self._tick_owner:
            logger.info("signal ingest: tick 出口由 %s 链提供（--tick-out）", self._tick_owner)
        else:
            logger.info("signal ingest: tick 出口关闭（本模式不需要 tick 流）")
        # Always clear process-local factor state. If the factor host is
        # unavailable, stale frames from the previous live/replay run must not
        # feed ScoreEngine.
        await asyncio.to_thread(clear_factors)

        # 链路一：quote-ingest（可用 QUOTE_INGEST_AUTOSTART=0 交给外部进程管理）
        if not QUOTE_INGEST_AUTOSTART:
            logger.info(
                "signal ingest: quote-ingest 自动启动已关闭（QUOTE_INGEST_AUTOSTART=0）；"
                "快照段 %s 与 seal 事件段 %s 需由外部进程写入",
                f"{QUOTE_INGEST_SEGMENT}_snapshot",
                QUOTE_INGEST_SEGMENT,
            )
        elif self._binary_ready():
            await self._spawn_quote_ingest(mode, date, speed)
            started = True
        else:
            self._degraded = f"quote-ingest 不可用: {QUOTE_INGEST_BIN}"
            logger.warning(
                "signal ingest: %s，封板/K线链路降级", self._degraded
            )

        # 链路二：qsg-signal-live（自己 spawn market-ingest）
        if self._factor_binary_ready():
            self._reset_segment(QSG_FACTOR_SEGMENT)
            await self._spawn_factor(mode)
            started = True
        else:
            self._factor_degraded = (
                f"qsg-signal-live 不可用: {QSG_SIGNAL_LIVE_BIN} / "
                f"信号: {QSG_SIGNAL_LIVE_SIGNALS}"
            )
            logger.warning(
                "signal ingest: %s，因子链路降级", self._factor_degraded
            )

        # 链路二（第二条，可选）：live 因子集 → 独立段
        if self._factor_live_ready():
            self._reset_segment(QSG_FACTOR_SEGMENT_LIVE)
            await self._spawn_factor_live(mode)
            started = True
        elif self._factor_live:
            self._factor_live_degraded = (
                f"第二因子链不可用: {QSG_SIGNAL_LIVE_BIN} / "
                f"信号: {QSG_SIGNAL_LIVE_SIGNALS_LIVE}"
            )
            logger.warning("signal ingest: %s", self._factor_live_degraded)

        # 链路三：进程内打分（只依赖 factor_store、本地模型包；独立跳过）。
        # Real model loading happens in a worker thread so a dependency or model
        # failure degrades only this link, not FastAPI startup.
        if self._enable_score_link():
            started = True

        self._active = started
        if started:
            self._poll_task = asyncio.create_task(self._poll_loop())

    async def _spawn_quote_ingest(self, mode: str, date: str, speed: float) -> None:
        """拉起链路一 quote-ingest（段与 shm 游标必须在 spawn 前重置）。"""
        date = date or self._date or self._today()
        self._reset_segment(QUOTE_INGEST_SEGMENT)
        # 段被删除后 quote-ingest 必然重建，send_seq 从 1 重新计数；因此
        # shm_reader 游标必须无条件重置（旧游标会超前 → 跳过新区间的信号）。
        self._reader.reset_cursor()
        self._proc_tail.clear()
        cmd = self._build_cmd(mode, date, speed)
        logger.info("signal ingest: 启动 quote-ingest mode=%s date=%s cmd=%s", mode, date, cmd)
        self._proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        asyncio.create_task(self._drain_stderr(self._proc, "quote-ingest", self._proc_tail))

    async def _spawn_factor(self, mode: str) -> None:
        """拉起 qsg-signal-live（单进程因子链路；独立会话，便于整组回收）。

        内存围栏由宿主进程内 RSS 看门狗承担（--watchdog-anon-mb），
        不再用 preexec 压 RLIMIT_AS（与 MDBX mmap 冲突，见设计文档 §6）。
        """
        cmd = self._build_factor_cmd(mode)
        logger.info(
            "signal ingest: 启动 qsg-signal-live mode=%s watchdog_mb=%s cmd=%s",
            mode, QSG_SIGNAL_LIVE_WATCHDOG_MB, cmd,
        )
        self._factor_proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,  # 独立会话，退出时整组回收
        )
        asyncio.create_task(self._drain_stderr(self._factor_proc, "qsg-signal-live", self._factor_tail))
        if self._tick_out_enabled and self._tick_owner == "primary":
            self._start_tick_drain(self._factor_proc, "qsg-signal-live")

    async def _spawn_factor_live(self, mode: str) -> None:
        """拉起第二条因子链（live 因子集，独立会话）。"""
        cmd = self._build_factor_cmd_live(mode)
        logger.info(
            "signal ingest: 启动 qsg-signal-live(live) mode=%s segment=%s cmd=%s",
            mode, QSG_FACTOR_SEGMENT_LIVE, cmd,
        )
        self._factor_live_proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        asyncio.create_task(
            self._drain_stderr(
                self._factor_live_proc, "qsg-signal-live(live)", self._factor_live_tail
            )
        )
        if self._tick_out_enabled and self._tick_owner == "live":
            self._start_tick_drain(self._factor_live_proc, "qsg-signal-live(live)")

    async def _load_score_model(self) -> None:
        """Background-load the model; failure degrades only link three."""
        engine = self._score_engine
        if engine is None:
            return
        try:
            await asyncio.to_thread(engine.preload)
            self._score_model_ready = True
            self._score_model_error = ""
            self._score_degraded = ""
            self._score_last_success_at = time.monotonic()
            logger.info("signal ingest: limit_up 模型预加载成功")
        except Exception as exc:  # noqa: BLE001
            self._score_model_ready = False
            self._score_model_error = str(exc)
            self._score_failed_count += 1
            self._score_degraded = f"模型加载失败: {exc}"
            logger.warning("signal ingest: %s", self._score_degraded)

    async def _drain_stderr(
        self, proc: asyncio.subprocess.Process, tag: str, tail: StderrTail | None = None
    ) -> None:
        """异步排空子进程 stderr（避免 pipe 满阻塞），转发日志 + 留尾部供退出归因（Q8）。"""
        if proc is None or proc.stderr is None:
            return
        try:
            while True:
                line = await proc.stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", "replace").strip()
                if text:
                    if tail is not None:
                        tail.add(text)
                    logger.info("[%s] %s", tag, text)
        except Exception:  # noqa: BLE001
            pass

    # ── 轮询循环 ────────────────────────────────────────────────
    async def _poll_loop(self) -> None:
        """定期读两条共享内存段：链路一更新快照/落库，链路二进 factor_store。"""
        try:
            # 等两条段就绪（各自独立，缺一条不阻塞另一条）
            await self._wait_open(self._reader, QUOTE_INGEST_SEGMENT, "quote-ingest")
            await self._wait_open(self._factor_reader, QSG_FACTOR_SEGMENT, "qsg-signal-live")
            if not QSG_FACTOR_POLL:
                logger.info(
                    "signal ingest: 因子表轮询已关闭（进程内打分未启用），"
                    "QSG_FACTOR_POLL=1 可强制开启"
                )

            while self._active:
                await self._maybe_restart_quote_ingest()
                await self._maybe_restart_factor()
                await self._maybe_restart_factor_live()
                await self._poll_quote_ingest()
                await self._poll_factors()
                await self._update_board_snapshots()
                await self._run_score()
                await asyncio.sleep(POLL_INTERVAL)

            # 退出前各读一次剩余
            await self._drain_quote_ingest_once()
            await self._drain_factors_once()
        finally:
            self._reader.close()
            self._factor_reader.close()

    async def _wait_open(self, reader: ShmSignalReader, segment: str, tag: str) -> None:
        """等共享内存段出现（最多 ~2s），超时记 warning 但不阻塞另一条链路。"""
        for _ in range(20):
            if reader.open():
                return
            await asyncio.sleep(0.1)
        logger.warning("signal ingest: %s 共享内存段未就绪（%s）", tag, segment)

    async def _poll_quote_ingest(self) -> None:
        try:
            signals = await asyncio.to_thread(self._reader.read_signals, 5000)
            if signals:
                stats = await asyncio.to_thread(
                    persist_signals, signals, self._date
                )
                apply_signals(signals)
                logger.info("signal ingest: 消费 %d 条信号 %s", len(signals), stats)
        except Exception as exc:  # noqa: BLE001
            logger.warning("signal ingest: 读信号失败 %s", exc)

    async def _poll_factors(self) -> None:
        if not QSG_FACTOR_POLL:
            return  # 无消费者（打分关闭）：不扫表、不解码
        self._factor_sync_ok = False
        try:
            # Merge changed slots into factor_store. That store retains the
            # complete latest-value universe needed for cross-sectional ranking.
            table = await asyncio.to_thread(self._factor_reader.read_changed)
            if table:
                signals = list(table.values())
                await asyncio.to_thread(update_factors, signals)
                # 样例（最多 3 条）便于在服务日志确认因子落地
                samples = []
                for sig in signals[:3]:
                    vals = {k: v for k, v in sig.get("values", [])}
                    samples.append(
                        f"{sig.get('name')}/{sig.get('symbol')} value={vals.get('value')}"
                    )
                logger.info(
                    "signal ingest: 因子快照 %d 条（去重键 %d），示例：%s",
                    len(signals), len(table), "; ".join(samples),
                )
            self._factor_sync_ok = True
        except Exception as exc:  # noqa: BLE001
            logger.warning("signal ingest: 读因子失败 %s", exc)

    async def _run_score(self) -> None:
        """Run in-process scoring at the configured interval."""
        engine = self._score_engine
        if engine is None or not self._date:
            return
        if not self._factor_sync_ok:
            return

        now = time.monotonic()
        if now - self._score_last_run < QSG_SCORE_INTERVAL:
            return
        self._score_last_run = now

        try:
            if not self._score_model_ready:
                await asyncio.to_thread(engine.preload)
                self._score_model_ready = True
                self._score_model_error = ""
                self._score_degraded = ""
                self._score_last_success_at = time.monotonic()
                return

            signature = await asyncio.to_thread(self._factor_reader.signature)
            if signature < 0:
                return

            pool = await asyncio.to_thread(
                engine.repository.board_pool,
                self._date,
            )
            frames, factor_generation = await asyncio.to_thread(factors_snapshot)
            if (
                not self._score_degraded
                and signature == self._score_signature
                and pool == self._score_pool
                and factor_generation == self._score_factor_generation
            ):
                return

            result = await asyncio.to_thread(
                engine.run_cycle,
                frames,
                self._date,
                pool=pool,
            )
            self._score_signature = signature
            self._score_pool = pool
            self._score_factor_generation = factor_generation
            self._score_model_error = ""
            self._score_degraded = ""
            self._score_failed_count = 0
            self._score_last_success_at = time.monotonic()

            if result.rows or result.incomplete:
                logger.info(
                    "signal ingest: 进程内打分 表内=%d 可打分=%d 不完整=%d "
                    "返回=%d 写入=%d 耗时=%.0fms",
                    len(frames),
                    result.rows,
                    result.incomplete,
                    len(result.predictions),
                    result.written,
                    result.elapsed_ms,
                )
        except Exception as exc:  # noqa: BLE001
            self._score_failed_count += 1
            self._score_model_error = str(exc)
            self._score_degraded = f"进程内打分失败: {exc}"
            logger.warning(
                "signal ingest: %s（failed_count=%d）",
                self._score_degraded,
                self._score_failed_count,
            )

    async def _drain_quote_ingest_once(self) -> None:
        try:
            signals = await asyncio.to_thread(self._reader.read_signals, 5000)
            if signals:
                await asyncio.to_thread(
                    persist_signals, signals, self._date
                )
                apply_signals(signals)
        except Exception:  # noqa: BLE001
            pass

    async def _drain_factors_once(self) -> None:
        if not QSG_FACTOR_POLL:
            return
        try:
            # 收尾同样用增量：未变化的槽已在 _latest 里，无需重读全表。
            table = await asyncio.to_thread(self._factor_reader.read_changed)
            if table:
                await asyncio.to_thread(update_factors, list(table.values()))
        except Exception:  # noqa: BLE001
            pass

    def _seal_prob_snapshot(self, trade_date: str) -> dict[str, float]:
        """准入主模型当前一轮的 ``{ts_code: seal_prob}``（1 秒 TTL）。

        用于盘中表的「分数驱动」入池（`BOARD_INTRADAY_ADMIT_SEAL_PROB`）。
        读不到（模型未出分 / 库不可用）→ 空 dict，则该通道当轮不生效。
        """
        import time as _time

        now = _time.monotonic()
        if self._seal_probs and now - self._seal_probs_at < 1.0:
            return self._seal_probs
        out: dict[str, float] = {}
        try:
            import sqlite3

            from ..board import sources as _sources

            admission = _sources.load_admission_output() or ""
            if "." not in admission:
                return self._seal_probs
            model_id, _, output = admission.partition(".")
            conn = sqlite3.connect(
                f"file:{_sources.immutable_db_path()}?mode=ro", uri=True, timeout=2
            )
            try:
                for code, value in conn.execute(
                    "SELECT ts_code, value FROM model_score_latest "
                    "WHERE trade_date = ? AND model_id = ? AND output_name = ?",
                    (trade_date, model_id, output),
                ):
                    if code and value is not None:
                        out[str(code)] = float(value)
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001 - 入池增强，失败只降级
            logger.debug("signal ingest: 读取封板概率失败（本轮不做分数入池）：%s", exc)
            return self._seal_probs
        self._seal_probs = out
        self._seal_probs_at = now
        return out

    async def _update_board_snapshots(self) -> None:
        """策略表快照：按 ``QSG_BOARD_WRITE_S``（默认 5s）读一次 shm 快照并落库。

        - 无新行情（tick_count 不变）→ 直接返回：不读快照、不写表；
        - 未到落库周期 → 只推进看板代次（帧重建），不读 shm/不写表；
        - 落库成功 → 清空 ``board.value_cache``，读侧下一次 miss 回落刚写入的库值。

        展示用的「最新价/涨幅/成交额」不走这些表（见 ``board/value_cache``），
        所以 5s 的落库周期只影响持久化粒度，不影响看板实时值。
        """
        try:
            from ..board import (
                capacity_mode,
                consecutive_auction,
                consecutive_intraday,
                first_board_auction,
                first_board_intraday,
                user_strategy,
                value_cache,
            )
            from ..board import state as board_state
            from ..board import sources as board_sources
            from ..board._snapshot_common import (
                AUCTION_END_NS,
                begin_batch,
                freeze_auction_tables,
                market_tick_count,
            )
            from ..market import state as market_state

            date = self._date
            tick = await asyncio.to_thread(market_tick_count)
            # shm 计数只是「Rust 摄入端有没有新行情」。回放时 Rust 会先把全天 tick 跑完，
            # 之后 tick_count 冻结、而 Python 消费端（tick_cache）仍在推进；此时只推进
            # 代次触发帧重建（不重写快照表），否则 prev_pool / 行内最新价会冻在最后一帧。
            board_state.bump_for_tick_cache(market_state.tick_cache.latest_tick_time)
            if date:
                value_cache.set_active_date(date)
            if tick >= 0 and tick == self._last_board_tick:
                return  # 无新行情：省掉读 shm + 6 张表 UPSERT
            now = time.monotonic()
            if now - self._last_board_write < QSG_BOARD_WRITE_S:
                return  # 未到落库周期：本轮只推代次，不读 shm、不写表
            if tick >= 0:
                self._last_board_tick = tick
            self._last_board_write = now

            updaters = (
                first_board_auction.update_snapshot,
                first_board_intraday.update_snapshot,
                consecutive_auction.update_snapshot,
                consecutive_intraday.update_snapshot,
                capacity_mode.update_snapshot,
                user_strategy.update_snapshot,
            )
            probs = await asyncio.to_thread(self._seal_prob_snapshot, date)

            def _update_tables() -> tuple[int, bool]:
                # 一轮 6 张表共用：列式读 shm（不组装逐槽 dict）+ 共享列只算一次 +
                # 一个连接、一次 commit（见 begin_batch）。返回写入行数 + 是否已过 09:30。
                with board_sources.read_scope():
                    batch = begin_batch(date)
                    try:
                        if not batch.rows:
                            return 0, False
                        after_auction = any(row[1] >= AUCTION_END_NS for row in batch.rows)
                        for updater in updaters:
                            # 盘中表（首板/连板）额外接收封板概率，用于「分数驱动」入池
                            if updater in (
                                first_board_intraday.update_snapshot,
                                consecutive_intraday.update_snapshot,
                            ):
                                updater(date, batch, seal_probs=probs)
                            else:
                                updater(date, batch)
                        batch.commit()
                        return len(batch.rows), after_auction
                    finally:
                        batch.close()

            written, after_auction = await asyncio.to_thread(_update_tables)
            # 落库成功：整表清空实时值缓存 → 下一次读 miss，回落到刚写入的库值，
            # 随后再被 tick_cache 回填（见 board/value_cache 的时序说明）。
            value_cache.clear()
            if after_auction:
                # 09:30 后首次更新：冻结两张竞价表的展示成员。
                # 冻结在独立线程/连接里做，失败不影响快照表写入。
                try:
                    await asyncio.to_thread(freeze_auction_tables, date)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("signal ingest: 竞价表冻结失败 date=%s: %s", date, exc)
            if written:
                board_state.bump()  # 通知广播：看板数据已变
        except Exception as exc:  # noqa: BLE001
            logger.warning("signal ingest: 策略表快照更新失败 %s", exc)

    # ── 链路一崩溃自动重启（与因子宿主同口径，见决定 4 / 决定 5）────
    async def _maybe_restart_quote_ingest(self) -> None:
        """quote-ingest 退出后的自动处置。

        - rc==0：正常退出（回放读到底），不重启不降级
        - 数据未就绪（dir not found / MDBX 恢复中）：退回门闩等待，不消耗预算
        - 其他非 0：退避重启（10/30/120s，1h 内 5 次）+ 60s/10 次快速失败限流
        """
        proc = self._proc
        if proc is None or proc.returncode is None:
            return
        if self._degraded:
            # 已降级（二进制缺失 / 已判超限），不再自动重启
            return
        kind = classify_exit(proc.returncode, self._proc_tail.text())
        if kind == CLEAN:
            if not self._proc_closed:
                self._proc_closed = True
                logger.info("signal ingest: quote-ingest 正常退出（rc=0），不再自动重启")
            return

        now = time.monotonic()
        if kind == NOT_READY:
            if not self._proc_budget.due(now):
                return
            state = gate_status(self._date)
            if state == GAVE_UP:
                self._degraded = f"quote-ingest 当日行情未就绪（已过等待截止），等待人工处置"
                logger.error("signal ingest: %s", self._degraded)
                return
            if state != OPEN:
                self._proc_next_retry = now + GATE_RETRY_INTERVAL
                logger.info(
                    "signal ingest: quote-ingest 等待当日行情就绪（%s db=%s）",
                    state, db_dir(self._date),
                )
                return
            self._proc_next_retry = now + GATE_RETRY_INTERVAL

        if not self._proc_budget.due(now):
            return
        self._proc_budget.record(now)
        reason = self._proc_budget.exhausted_reason(now)
        if reason:
            self._degraded = f"quote-ingest {reason}，等待人工处置"
            logger.error("signal ingest: %s", self._degraded)
            return

        delay = self._proc_budget.next_retry - now
        logger.warning(
            "signal ingest: quote-ingest 退出（rc=%s kind=%s），%.0fs 后重启（窗口内第 %d 次）",
            proc.returncode, kind, delay, self._proc_budget.failures,
        )
        await self._spawn_quote_ingest(self._mode, self._date, self._speed)
        await self._wait_open(self._reader, QUOTE_INGEST_SEGMENT, "quote-ingest")

    # ── 宿主崩溃自动重启（指数退避 + 上限）──────────────────────
    async def _maybe_restart_factor(self) -> None:
        if self._factor_proc is None or self._factor_proc.returncode is None:
            return
        if self._factor_degraded:
            return
        # rc==0 = 正常退出（收盘收尾）；不重启也不降级
        if self._factor_proc.returncode == 0:
            if not self._factor_closed:
                self._factor_closed = True
                logger.info(
                    "signal ingest: qsg-signal-live 正常退出（收盘/无数据），不再自动重启"
                )
            return
        now = time.monotonic()
        self._factor_restarts = [
            t for t in self._factor_restarts if now - t < _FACTOR_RESTART_WINDOW
        ]
        if len(self._factor_restarts) >= _FACTOR_RESTART_MAX:
            self._factor_degraded = (
                f"qsg-signal-live 重启超限（{_FACTOR_RESTART_MAX} 次/小时），等待人工处置"
            )
            logger.error("signal ingest: %s", self._factor_degraded)
            return
        if now < self._factor_next_retry:
            return

        idx = min(len(self._factor_restarts), len(_FACTOR_RESTART_BACKOFF) - 1)
        backoff = _FACTOR_RESTART_BACKOFF[idx]
        self._factor_restarts.append(now)
        self._factor_next_retry = now + backoff
        logger.warning(
            "signal ingest: qsg-signal-live 退出（rc=%s），%.0fs 后重启（窗口内第 %d 次）",
            self._factor_proc.returncode, backoff, len(self._factor_restarts),
        )
        # 宿主重启 = 因子表重建 + 全天重放：关旧 mmap、清段、清内存副本、重新拉起
        self._factor_reader.close()
        self._reset_segment(QSG_FACTOR_SEGMENT)
        await asyncio.to_thread(clear_factors)
        self._score_signature = None
        self._score_pool = None
        self._factor_sync_ok = False
        self._score_factor_generation = None
        await self._spawn_factor(self._mode)
        await self._wait_open(self._factor_reader, QSG_FACTOR_SEGMENT, "qsg-signal-live")

    async def _maybe_restart_factor_live(self) -> None:
        """第二条因子链崩溃自动重启（不碰链路二的 factor_store / 打分状态）。"""
        if not self._factor_live:
            return
        proc = self._factor_live_proc
        if proc is None or proc.returncode is None:
            return
        if self._factor_live_degraded:
            return
        if proc.returncode == 0:
            if not self._factor_live_closed:
                self._factor_live_closed = True
                logger.info(
                    "signal ingest: qsg-signal-live(live) 正常退出（收盘/无数据），不再自动重启"
                )
            return
        now = time.monotonic()
        self._factor_live_restarts = [
            t for t in self._factor_live_restarts if now - t < _FACTOR_RESTART_WINDOW
        ]
        if len(self._factor_live_restarts) >= _FACTOR_RESTART_MAX:
            self._factor_live_degraded = (
                f"第二因子链重启超限（{_FACTOR_RESTART_MAX} 次/小时），等待人工处置"
            )
            logger.error("signal ingest: %s", self._factor_live_degraded)
            return
        if now < self._factor_live_next_retry:
            return
        idx = min(len(self._factor_live_restarts), len(_FACTOR_RESTART_BACKOFF) - 1)
        backoff = _FACTOR_RESTART_BACKOFF[idx]
        self._factor_live_restarts.append(now)
        self._factor_live_next_retry = now + backoff
        logger.warning(
            "signal ingest: qsg-signal-live(live) 退出（rc=%s），%.0fs 后重启（窗口内第 %d 次）",
            proc.returncode, backoff, len(self._factor_live_restarts),
        )
        self._reset_segment(QSG_FACTOR_SEGMENT_LIVE)
        await self._spawn_factor_live(self._mode)

    # ── 停止 / 暂停 ────────────────────────────────────────────
    async def stop(self) -> None:
        """停止轮询 + 终止两条链路的子进程。"""
        self._active = False
        if self._startup_task is not None:
            # 门闩等待任务（决定 2/3）：取消 = 本次 live 会话作废。
            # 等它真正退完再终止子进程，避免取消点恰好在 spawn 中间留下孤儿进程。
            self._startup_task.cancel()
            try:
                await self._startup_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._startup_task = None
        if self._poll_task is not None:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._poll_task = None
        await self._terminate(self._proc)
        self._proc = None
        if self._model_load_task is not None:
            self._model_load_task.cancel()
            try:
                await self._model_load_task
            except asyncio.CancelledError:
                pass
            self._model_load_task = None
        await self._terminate_group(self._factor_proc)
        self._factor_proc = None
        await self._terminate_group(self._factor_live_proc)
        self._factor_live_proc = None
        # 结束 tick 订阅者（队列换新 = 旧订阅者拿到 None）
        if self._tick_drain is not None and not self._tick_drain.done():
            self._tick_drain.cancel()
            try:
                await self._tick_drain
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._tick_drain = None
        self._reset_tick_feed()
        self._score_engine = None
        self._score_model_ready = False
        self._score_model_error = ""
        self._score_failed_count = 0
        self._score_last_success_at = None
        self._score_last_run = 0.0
        self._score_signature = None
        self._score_pool = None
        self._factor_sync_ok = False
        self._score_factor_generation = None

    @staticmethod
    async def _terminate(proc: asyncio.subprocess.Process | None) -> None:
        if proc is None or proc.returncode is not None:
            return
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except (asyncio.TimeoutError, Exception):  # noqa: BLE001
            try:
                proc.kill()
                await proc.wait()
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    async def _terminate_group(proc: asyncio.subprocess.Process | None) -> None:
        """终止宿主及其 market-ingest 子进程（宿主以独立会话启动）。"""
        if proc is None or proc.returncode is not None:
            return
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except (asyncio.TimeoutError, Exception):  # noqa: BLE001
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                proc.kill()
            try:
                await proc.wait()
            except Exception:  # noqa: BLE001
                pass

    def pause(self) -> None:
        """暂停回放：SIGSTOP 冻结两条链路的子进程（保留内存状态，SIGCONT 恢复）。

        宿主的 market-ingest 子进程无需显式停：宿主不再读管道后，管道写满即反压，
        子进程自然停在 MDBX 游标处。
        """
        for proc, tag in (
            (self._proc, "quote-ingest"),
            (self._factor_proc, "qsg-signal-live"),
            (self._factor_live_proc, "qsg-signal-live(live)"),
        ):
            if proc is not None and proc.returncode is None:
                try:
                    os.kill(proc.pid, signal.SIGSTOP)
                    logger.info("signal ingest: 暂停 %s pid=%d", tag, proc.pid)
                except (ProcessLookupError, PermissionError) as exc:
                    logger.warning("signal ingest: 暂停 %s 失败 %s", tag, exc)
        self._paused = True

    def resume(self) -> None:
        """继续回放：SIGCONT 解冻两条链路的子进程。"""
        for proc, tag in (
            (self._proc, "quote-ingest"),
            (self._factor_proc, "qsg-signal-live"),
            (self._factor_live_proc, "qsg-signal-live(live)"),
        ):
            if proc is not None and proc.returncode is None:
                try:
                    os.kill(proc.pid, signal.SIGCONT)
                    logger.info("signal ingest: 继续 %s pid=%d", tag, proc.pid)
                except (ProcessLookupError, PermissionError) as exc:
                    logger.warning("signal ingest: 继续 %s 失败 %s", tag, exc)
        self._paused = False
