'use client';

import { useEffect, useMemo, useState } from 'react';
import { ensureFreshToken, redirectToLogin } from '@/lib/authClient';
import { useBoardPanels } from '@/lib/useBoardPanels';
import { useBoardDates } from '@/lib/useBoardDates';
import { usePositionAdvice } from '@/lib/usePositionAdvice';
import BoardTable, { isFallenRow, isLimitUpRow, type ContentField } from '@/components/board/BoardTable';
import BoardToolbar from '@/components/board/BoardToolbar';
import GroupHeaderBar from '@/components/board/GroupHeaderBar';
import { pctColor } from '@/components/board/theme';

// ── 高度/宽度分派：纯 flex 布局 ──────────────────────────────────────
// 高度：main 锁定 h-dvh → 标题/工具栏 shrink-0、组区 flex-1（唯一竖向滚动容器）。
//   每表表体**固定 7 行 = 202px**（见 BoardTable）；组区内容高因此是常量：
//   两列阈值 625px = 63 chrome + 2×(34 组头 + 4 间距 + 33 标题 + 202 表体) + 2×8 组距；
//   一列阈值 1127px = 63 + 2×(34 + 4 + (16 + 33 + 202) + (33 + 202)) + 2×8。
//   （容量组已在 HIDDEN_GROUP_KEYS 隐藏，可见组只剩首板/连板；恢复容量组 → 两值变回 906/1659）
//   （组头与表之间 gap-1 = 4px，两表之间 gap-4 = 16px，组间 mb-2 = 8px）
//   视口高 < 阈值 → 组区滚；> 阈值 → 底部留白（不把表拉高，所以组区滚动条长度恒定）。
//   口径：行高 25px(11px 字号 + leading-4 16 + py-1 8 + 边框 1)、表头 25、
//   标题条 33(表名/徽标 11px leading-4 + 徽标 py-0.5 → 20 + py-1.5 12 + 边框 1)、
//   组头 34(13px leading-5 + py-1.5 12 + border-y 2)、chrome≈63(标题栏 32 = pt-2 8 + 16px leading-6 24；工具栏 31 = pt-1 4 + 行 18 + pb-2 8 + 边框 1)。
//   改字号 / py / 列宽 → 阈值必须重算（界面不会报错，只会静默失真）。
// 宽度：≥1650 时组内两表并排（表区换轴），<1650 竖排。
//   并排物理下限 = 2×(858 表最小宽 + 2 边框) + 16 gap + 16 px-2 + 15 滚动条 = 1767px；
//   断点取 1650（比下限提前 117px）：1650–1766 这段两列会顶住「异动原因」100px 下限、
//   每表出现 ≈26~59px 横向滚动（1650 处 ≈59px）；≥1767 零横向滚动（1920 处该列 ≈176px）。
// 关键：section 是**内容高**（不 flex-1、也不带 min-h-0），表体是定高 h-[202px]。
//   min-h-0 会把 section 压到内容以下 → 表体溢出盖到下一组头上；表包装**必须**带 min-w-0：
//   否则 table 的 min-width 成为 min-content，两表并排撑破表区、冒出组级横向滚动条。
const groupKey = (id: string, name: string) => {
  const value = `${id} ${name}`.toLowerCase();
  if (value.includes('首板') || value.includes('first')) return 'first';
  if (value.includes('连板') || value.includes('consecutive')) return 'consecutive';
  if (value.includes('容量') || value.includes('capacity')) return 'capacity';
  if (value.includes('资讯') || value.includes('news')) return 'news';
  return id;
};

// 前端隐藏的竞价表：表 id 同后端 STRATEGY_TABLES（panels/groups.py）。
// 只在前端过滤，数据仍随 SSE 下发；盘中表与其它分区不受影响。
const HIDDEN_TABLE_IDS = new Set(['first_board_auction', 'consecutive_auction']);

// 「隐藏涨停」只作用于这两张盘中表（表 id 同后端 STRATEGY_TABLES）。
const INTRADAY_TABLE_IDS = new Set(['first_board_intraday', 'consecutive_intraday']);

// 前端隐藏的模型列（column_key 同后端 board_model_column）：炸板率 = seal_open 模型。
// 2026-12-09 起 seal_open 已停跑（model_registry 与 board_model_column 均 enabled=0，
// 见 docs/design/score/seal-open-12-model.md），后端本就不会再下发该列；这里再兜
// 一层：万一重新注册/放开列，看板也不会把「炸板率」带回来。删掉 key 即恢复展示。
const HIDDEN_COLUMN_KEYS = new Set(['seal_open.seal_open_prob']);

// 前端隐藏的分区（groupKey 口径）：资讯组、用户策略组、容量组。
// 同样只在前端过滤，数据照常随 SSE 下发；工具栏也不再加对应开关。
const HIDDEN_GROUP_KEYS = new Set(['news', 'user_strategy', 'capacity']);

// 固定分区：单表整行展示（空表也常显，不再按空表隐藏）。
/** `YYYY-MM-DD HH:MM:SS` → `HH:MM`；无法解析时原样返回。 */
function fmtUpdatedAt(value?: string | null): string {
  if (!value) return '-';
  const match = /^\d{4}-\d{2}-\d{2} (\d{2}:\d{2})/.exec(value);
  return match ? match[1] : value;
}

export default function BoardPage() {
  const [ready, setReady] = useState(false);
  const [enabledGroups, setEnabledGroups] = useState<Record<string, boolean>>({ first: true, consecutive: true });
  /** 隐藏「封板概率已跌破 FALLEN_SEAL_PROB（0.837383）」的已入板行（仅前端过滤，库不删）；默认勾选。 */
  // 与后端盘中表入池/展示门槛同为 0.837383（2026-12-07 由 0.8 上调）。
  const [hideFallen, setHideFallen] = useState(true);
  /** 隐藏「达到涨停价且封单金额 > LIMIT_UP_SEAL_AMOUNT（3000 万）」的行；默认隐藏（勾选）。
   *  只作用于首板盘中/连板盘中（INTRADAY_TABLE_IDS）；仅前端过滤，库不删。 */
  const [hideLimitUp, setHideLimitUp] = useState(true);
  /** 交易日切换：'' = 实时（今天，走 SSE）；YYYYMMDD = 历史只读（一次读库，不是回放）。 */
  const [selectedDate, setSelectedDate] = useState('');
  const historical = Boolean(selectedDate);
  // 历史视图：后端已按「表内行全量」返回（不套门槛），前端过滤开关也不再生效。
  const effHideFallen = historical ? false : hideFallen;
  const effHideLimitUp = historical ? false : hideLimitUp;
  const { dates: dateOptions, today } = useBoardDates(ready);
  // 实时走 SSE；选中历史日期 → 一次性 GET /board/panels?date=（不轮询、不切后端模式）。
  const { data, loading, error } = useBoardPanels(ready, selectedDate || null);
  const positionAdvice = usePositionAdvice(data?.date);

  // 看板数据本身不鉴权（SSE 开放）；这里只静默续期登录态，续期失败才带 next 跳登录。
  useEffect(() => {
    let alive = true;
    void (async () => {
      const ok = await ensureFreshToken();
      if (!alive) return;
      if (ok) setReady(true);
      else redirectToLogin();
    })();
    return () => {
      alive = false;
    };
  }, []);
  const groups = useMemo(() => data?.groups || [], [data]);
  // 列序仍以后端 frames 为准，只剔除 HIDDEN_COLUMN_KEYS（BoardTable 会同步把
  // 该列从 localStorage 的列存档里移除，避免历史存档把旧列带回表头）。
  const columns = useMemo(
    () => (data?.columns || []).filter((column) => !HIDDEN_COLUMN_KEYS.has(column.key)),
    [data],
  );
  const closeBlock = data?.model_score_close;
  const toggle = (id: string) => setEnabledGroups((old) => ({ ...old, [id]: old[id] === false }));
  // 组内表全部渲染（不再按空表隐藏）；按 HIDDEN_GROUP_KEYS 与分组开关过滤。
  const visibleGroups = useMemo(() => groups
    .filter((group) => { const key = groupKey(group.id, group.name); return !HIDDEN_GROUP_KEYS.has(key) && enabledGroups[key] !== false; })
    .map((group) => ({ ...group, tables: group.tables.filter((table) => !HIDDEN_TABLE_IDS.has(table.id)) }))
    .filter((group) => group.tables.length > 0), [groups, enabledGroups]);

  return <main className="flex h-dvh flex-col overflow-hidden bg-slate-100 text-slate-900">
    <div className="mx-auto flex min-h-0 w-full max-w-[1800px] flex-1 flex-col min-[1650px]:max-w-[2400px]">
      <div className="mx-4 shrink-0">
        <header className="flex flex-wrap items-center justify-between gap-3 bg-white px-4 pt-2 pb-0">
          <h1 className="m-0 text-[16px] leading-6 font-semibold">策略分组监控看板</h1>
        </header>
        <BoardToolbar dataDate={data?.date} selectedDate={selectedDate} onSelectDate={setSelectedDate} dateOptions={dateOptions} today={today} historical={historical} enabledGroups={enabledGroups} onToggleGroup={toggle} hideFallen={hideFallen} onToggleHideFallen={() => setHideFallen((v) => !v)} hideLimitUp={hideLimitUp} onToggleHideLimitUp={() => setHideLimitUp((v) => !v)} loading={loading} closeCount={closeBlock?.data.length} positionAdvice={positionAdvice} />
        {error && <div className="border-b border-amber-200 bg-amber-50 px-3 py-2 text-[12px] text-amber-800">{error}</div>}
      </div>
      {/* 组区：flex-1 吃掉剩余高度，也是唯一的竖向滚动容器（组内容高恒定，超高只在这层滚） */}
      <div className="flex min-h-0 flex-1 flex-col overflow-y-auto px-2">
        {!ready ? <div className="p-8 text-center text-slate-400">验证登录状态…</div> : visibleGroups.map((group) => <section key={group.id} className="mb-2 flex flex-col gap-1 bg-white">
          <GroupHeaderBar group={group} />
          {/* 表区：单表分区整行展示；多表 <1650 竖排、≥1650 横排（换轴只发生在这一层） */}
          <div className={`flex flex-1 flex-col gap-4${group.tables.length > 1 ? ' min-[1650px]:flex-row' : ''}`}>
            {group.tables.map((table) => {
              const field: ContentField = group.id === 'news' ? 'news' : 'reason';
              // 「隐藏涨停」只对盘中表生效（竞价/翘板/容量/用户策略不看这个开关）。
              const limitUpHidden = effHideLimitUp && INTRADAY_TABLE_IDS.has(table.id);
              // 表头计数 = 实际可见行数（扣除隐藏标记与各前端过滤）
              const visibleRows = table.rows.filter((row) => !row.hidden && !(effHideFallen && isFallenRow(row)) && !(limitUpHidden && isLimitUpRow(row)));
              const visibleCount = visibleRows.length;
              // 封板率 = 当前仍封的行 / 可见行（空表 → 前端 '-'）；与旁边「N 只」同口径
              const sealRate = visibleCount
                ? `${((visibleRows.filter((row) => row.is_sealed).length / visibleCount) * 100).toFixed(1)}%`
                : '-';
              // 昨日池今日：D-1 池子股票在今日的等权平均涨幅（后端 prev_pool）
              const pp = table.prev_pool;
              const ppText =
                pp?.avg_pct == null
                  ? '-'
                  : `${pp.avg_pct > 0 ? '+' : ''}${pp.avg_pct.toFixed(2)}%`;
              const ppTitle = pp
                ? `昨日池今日 · 数据截至 ${fmtUpdatedAt(pp.updated_at)}${
                    pp.source === 'kline' ? ' · 按日K回算（不复权）' : pp.source === 'daily' ? ' · 按日线收盘回算' : ''
                  }`
                : '暂无上一交易日池数据';
              return <div key={table.id} className="flex min-w-0 flex-1 flex-col shadow-sm">
                <div className="flex shrink-0 flex-wrap items-center gap-x-2 rounded-t-lg border border-b-0 border-slate-200 bg-white px-3 py-1.5 text-[12px] text-slate-500">
                  <span className="text-[11px] leading-4 font-medium text-slate-700">{table.name}</span>
                  <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[11px] leading-4">{visibleCount} 只</span>
                  <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[11px] leading-4">封板率 {sealRate}</span>
                  <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[11px] leading-4" title={ppTitle}>
                    昨日池今日 <b className="font-normal" style={{ color: pctColor(pp?.avg_pct ?? null) }}>{ppText}</b>
                  </span>
                </div>
                <BoardTable table={table} columns={columns} contentField={field} hideFallen={effHideFallen} hideLimitUp={limitUpHidden} />
              </div>;
            })}
          </div>
        </section>)}
        {!loading && ready && groups.length === 0 && <div className="p-8 text-center text-slate-400">暂无看板数据</div>}
      </div>
    </div>
  </main>;
}
