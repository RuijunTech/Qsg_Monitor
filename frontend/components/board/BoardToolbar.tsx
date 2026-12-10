'use client';

import Link from 'next/link';

import type { PositionAdvice, SchemePosition } from '@/lib/usePositionAdvice';

import { FALLEN_SEAL_PROB, LIMIT_UP_SEAL_AMOUNT } from './BoardTable';

interface Props {
  /** 后端返回的行情日期（YYYYMMDD）；实时模式展示用。 */
  dataDate?: string | null;
  /** 当前选中的交易日（'' = 实时/今天）。 */
  selectedDate?: string;
  /** 切换交易日（'' = 回到实时）。 */
  onSelectDate?: (date: string) => void;
  /** 可切换的历史交易日（库里真正有看板数据的日期，降序）。 */
  dateOptions?: { trade_date: string; rows: number }[];
  /** 后端“今天”（用于把今天从历史列表剔除）。 */
  today?: string | null;
  /** 历史只读视图：前端过滤开关失效（后端历史视图已不套门槛）。 */
  historical?: boolean;
  enabledGroups: Record<string, boolean>;
  onToggleGroup: (id: string) => void;
  /** 隐藏「已跌破 FALLEN_SEAL_PROB」的行（仅前端过滤，不与空表相关）。 */
  hideFallen?: boolean;
  onToggleHideFallen?: () => void;
  /** 隐藏「达到涨停价且封单 > LIMIT_UP_SEAL_AMOUNT」的行（仅首板盘中/连板盘中生效）。 */
  hideLimitUp?: boolean;
  onToggleHideLimitUp?: () => void;
  loading?: boolean;
  /** 日终终值表命中标的数；>0 时显示入口。 */
  closeCount?: number;
  /** 择时方案仓位：4 内置 + 1 个最新用户方案 + 下拉；null/空时隐藏。 */
  positionAdvice?: PositionAdvice | null;
}

// 分组开关：id 与后端 groups[].id 对应，括号内副标题同 groups[].subtitle（panels.GROUP_LAYOUT）。
// 容量组已在页面层隐藏（app/board/page.tsx 的 HIDDEN_GROUP_KEYS），这里不再列开关。
const GROUPS: [string, string, string][] = [
  ['first', '首板组', '盘中'],
  ['consecutive', '连板组', '盘中'],
];

const fmtDate = (value?: string | null) =>
  value && /^\d{8}$/.test(value) ? `${value.slice(0, 4)}-${value.slice(4, 6)}-${value.slice(6, 8)}` : '-';

/** ISO 时间（UTC）→ 北京时间 `YYYY-MM-DD HH:mm`；无法解析时原样返回。 */
function fmtDateTime(value?: string | null): string {
  if (!value) return '-';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  const parts = new Intl.DateTimeFormat('zh-CN', {
    timeZone: 'Asia/Shanghai',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  }).formatToParts(date);
  const get = (type: string) => parts.find((part) => part.type === type)?.value ?? '';
  return `${get('year')}-${get('month')}-${get('day')} ${get('hour')}:${get('minute')}`;
}

/** 徽标标签：内置用短名，用户方案用后端截断后的 display_name。 */
const schemeLabel = (scheme: SchemePosition) => scheme.short_name || scheme.display_name || scheme.name;

const schemePct = (scheme: SchemePosition) =>
  scheme.position_pct == null ? '-' : `${scheme.position_pct}%`;

/** 逐指数明细：`000001.SH 5% · 000300.SH 6% …`。 */
function positionsText(scheme: SchemePosition): string {
  const entries = Object.entries(scheme.positions ?? {});
  if (entries.length === 0) return '无指数明细';
  return entries
    .map(([code, value]) => `${code} ${typeof value === 'number' ? `${Math.round(value * 100)}%` : '-'}`)
    .join(' · ');
}

function schemeTitle(scheme: SchemePosition, advice: PositionAdvice): string {
  const lines = [
    scheme.name,
    scheme.risk_profile ? `风险档位：${scheme.risk_profile}` : '',
    `仓位：${schemePct(scheme)}`,
    `as_of：${advice.trade_date ?? '-'}`,
    scheme.updated_at ? `方案更新：${fmtDateTime(scheme.updated_at)}` : '',
    positionsText(scheme),
    advice.stale ? '（上游失败，显示缓存）' : '',
  ];
  return lines.filter(Boolean).join('\n');
}

function SchemeBadge({ scheme, advice }: { scheme: SchemePosition; advice: PositionAdvice }) {
  return (
    <span
      className="flex items-baseline gap-1 rounded-md bg-amber-100 px-2 py-0.5 ring-1 ring-amber-400/70"
      title={schemeTitle(scheme, advice)}
    >
      <span className="text-[12px] leading-4 text-amber-700">{schemeLabel(scheme)}</span>
      <b className="font-mono text-[17px] leading-5 font-extrabold tabular-nums text-amber-600">
        {schemePct(scheme)}
      </b>
    </span>
  );
}

function MoreSchemes({ advice }: { advice: PositionAdvice }) {
  const more = advice.user_schemes_more ?? [];
  const hasMoreLabel = advice.user_schemes_total > 10;
  if (more.length === 0 && !hasMoreLabel) return null;
  return (
    <details className="relative">
      <summary className="cursor-pointer rounded border border-slate-300 px-2 py-0.5 text-[12px] text-slate-600 hover:bg-slate-50">
        更多方案
      </summary>
      {/* z-40 必须高于组区的 sticky 元素：GroupHeaderBar 是 z-20、表头 thead 是 z-10。
          同名 z-20 会按 DOM 顺序判胜负——组头在工具栏之后，于是下拉的首项被「首板组」
          标题条盖住。调这里之前先看这两个 z，别再降回 20。 */}
      <div className="absolute right-0 z-40 mt-1 max-h-80 w-72 overflow-auto rounded-md border border-slate-200 bg-white p-1 shadow-lg">
        {more.map((scheme) => (
          <div
            key={scheme.scheme_id}
            className="flex items-baseline justify-between gap-2 rounded px-2 py-1 hover:bg-slate-50"
            title={schemeTitle(scheme, advice)}
          >
            <span className="truncate text-[12px] text-slate-700">{schemeLabel(scheme)}</span>
            <b className="font-mono text-[13px] tabular-nums text-amber-600">{schemePct(scheme)}</b>
          </div>
        ))}
        {hasMoreLabel && (
          <div className="mt-1 border-t border-slate-100 px-2 py-1 text-[11px] text-slate-400">
            更多…（共 {advice.user_schemes_total} 个）
          </div>
        )}
      </div>
    </details>
  );
}

export default function BoardToolbar({
  dataDate,
  selectedDate = '',
  onSelectDate,
  dateOptions = [],
  today,
  historical = false,
  enabledGroups,
  onToggleGroup,
  hideFallen = false,
  onToggleHideFallen,
  hideLimitUp = false,
  onToggleHideLimitUp,
  loading,
  closeCount,
  positionAdvice,
}: Props) {
  const fallenPct = Math.round(FALLEN_SEAL_PROB * 100);
  const limitUpWan = Math.round(LIMIT_UP_SEAL_AMOUNT / 1e4);
  const builtin = positionAdvice?.builtin ?? [];
  const userScheme = positionAdvice?.user_scheme ?? null;
  const showPositions = Boolean(positionAdvice && builtin.length > 0);
  // 历史下拉：库里真有数据的日期（降序），剔除“今天”（今天的实时走 SSE），最多 30 个。
  const historyDates = dateOptions.filter((item) => item.trade_date !== today).slice(0, 30);

  return <div className="flex flex-wrap items-center gap-2 border-b border-slate-200 bg-white px-4 pt-1 pb-2 text-[12px]">
    <span className="font-semibold whitespace-nowrap text-slate-700">显示分组：</span>
    {GROUPS.map(([id, name, subtitle]) => <label key={id} className="flex items-center gap-1 whitespace-nowrap"><input type="checkbox" checked={enabledGroups[id] !== false} onChange={() => onToggleGroup(id)} />{name}（{subtitle}）</label>)}
    <label className="ml-2 flex items-center gap-1 whitespace-nowrap border-l border-slate-200 pl-3" title={historical ? '历史只读视图：表内行全量展示，不套实时门槛' : `封板概率低于 ${fallenPct}% 的已入板行不展示（仅前端过滤，库不删）`}><input type="checkbox" disabled={historical} checked={!historical && hideFallen === true} onChange={() => onToggleHideFallen?.()} />隐藏跌破行</label>
    <label className="flex items-center gap-1 whitespace-nowrap" title={historical ? '历史只读视图：表内行全量展示，不套实时过滤' : `达到涨停价且封单金额 > ${limitUpWan} 万元的行不展示（只作用于首板盘中/连板盘中；仅前端过滤，库不删）`}><input type="checkbox" disabled={historical} checked={!historical && hideLimitUp === true} onChange={() => onToggleHideLimitUp?.()} />隐藏涨停</label>
    {showPositions && positionAdvice ? (
      <span className="ml-1 flex flex-wrap items-center gap-2 whitespace-nowrap border-l border-slate-200 pl-3">
        {builtin.map((scheme) => <SchemeBadge key={scheme.scheme_id} scheme={scheme} advice={positionAdvice} />)}
        {userScheme ? <SchemeBadge scheme={userScheme} advice={positionAdvice} /> : null}
        <MoreSchemes advice={positionAdvice} />
      </span>
    ) : null}
    <div className="ml-auto flex items-center gap-2">
      <Link
        href={`/board/limit-up-log${(selectedDate || dataDate) ? `?date=${selectedDate || dataDate}` : ''}`}
        className="rounded border border-slate-400 px-2 py-0.5 font-semibold text-slate-700 hover:bg-slate-50"
        title="按当前看板交易日查看首次触板/炸板日志（limit_up_first_log）"
      >
        首次触板/炸板日志
      </Link>
      {closeCount ? (
        <Link
          href="/board/close"
          className="rounded border border-sky-600 px-2 py-0.5 font-semibold text-sky-700 hover:bg-sky-50"
          title="打开日终终值（model_score_close）页"
        >
          日终终值（{closeCount} 只）
        </Link>
      ) : null}
      <span className="text-slate-500 whitespace-nowrap">交易日：</span>
      <select
        className="rounded border border-slate-300 bg-white px-1 py-0.5 text-[12px] text-slate-700"
        value={selectedDate}
        onChange={(e) => onSelectDate?.(e.target.value)}
        title="按交易日切换：历史日期为只读展示（从数据库读取，不启动回放、不刷新）"
      >
        <option value="">实时（今天）</option>
        {historyDates.map((item) => (
          <option key={item.trade_date} value={item.trade_date}>
            {fmtDate(item.trade_date)}
          </option>
        ))}
      </select>
      {historical ? (
        <span className="rounded bg-amber-100 px-1.5 py-0.5 text-[11px] leading-4 font-semibold text-amber-800" title="历史只读：数据来自数据库，不是回放；不自动刷新">
          历史 · 只读
        </span>
      ) : (
        <span className="text-slate-500">实时：<b className="font-mono font-normal text-slate-700">{fmtDate(dataDate)}</b></span>
      )}
      <span className="mx-1 text-slate-400">{loading ? '加载中…' : ''}</span>
    </div>
  </div>;
}
