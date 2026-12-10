'use client';

import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
  type PointerEvent as ReactPointerEvent,
  type ReactNode,
} from 'react';
import {
  closestCenter,
  DndContext,
  DragOverlay,
  PointerSensor,
  useSensor,
  useSensors,
  type DragEndEvent,
} from '@dnd-kit/core';
import {
  arrayMove,
  horizontalListSortingStrategy,
  SortableContext,
  useSortable,
} from '@dnd-kit/sortable';
import { CSS } from '@dnd-kit/utilities';
import type { BoardColumn, BoardRow, BoardTableData } from '@/lib/boardTypes';
import { amount, fmt, fmtModel, fmtProb, pctColor } from './theme';

export type ContentField = 'reason' | 'news';

// 排序键：基础列 key + 动态模型列 key（column_key，如 limit_up_v1.score）。
type SortKey = string;

/** 封板概率低于该值：默认由「隐藏跌破行」前端过滤（库不删）。
 *  与后端「盘中表准入门槛」同口径（2026-12-07 由 0.8 调为 0.837383）。 */
export const FALLEN_SEAL_PROB = 0.837383;
export const isFallenRow = (row: BoardRow): boolean =>
  row.seal_prob != null && row.seal_prob < FALLEN_SEAL_PROB;

/** 「隐藏涨停」硬编码阈值：封单金额（元）严格大于 3000 万元才隐藏。
 *  判定 = 达到涨停价（`price >= upper_limit`）**且**封单金额超阈值，缺一不可。
 *  封单金额当日是实时 tick（bid_p1 × bid_v1），历史日期是封板事件时点值。 */
export const LIMIT_UP_SEAL_AMOUNT = 30_000_000;
export const isLimitUpRow = (row: BoardRow): boolean =>
  row.price != null &&
  row.upper_limit != null &&
  row.price >= row.upper_limit &&
  row.seal_amount != null &&
  row.seal_amount > LIMIT_UP_SEAL_AMOUNT;

// ── 13 列定义：展示顺序/列宽都由此驱动（顺序、宽度可拖拽，见下方 shared store）──
// 列宽按「内容刚好放得下 + 不横滚」定：单元格内边距只留 px-1(8px)，12 个固定列
// 合计 758px，文字刚好不被截断（宽度缩 4px 同时内边距也缩 4px，文字可用宽不变）。
// 「异动原因」是**弹性列**（colgroup 不写 width）：吃掉剩余宽度，下限 100px。
// → 表最小宽 858px，视口 ≥ 876px 永远不会出横向滚动条（含 mx-2 与边框）。
type ColDef = {
  key: string;
  label: string;
  width: number; // 默认宽度（px）；弹性列仅作拖拽起点
  minWidth: number;
  sortable?: boolean;
  cellClass?: string;
  render: (row: BoardRow, contentField: ContentField) => ReactNode;
};

const COLS: ColDef[] = [
  { key: 'time', label: '时间', width: 68, minWidth: 60, sortable: true, cellClass: 'truncate font-mono text-slate-500', render: (r) => r.time?.slice(0, 8) || '-' },
  { key: 'code', label: '代码', width: 56, minWidth: 48, sortable: true, cellClass: 'truncate font-mono font-semibold text-slate-700', render: (r) => r.code || '-' },
  { key: 'name', label: '名称', width: 72, minWidth: 64, sortable: true, cellClass: 'truncate text-slate-800', render: (r) => r.name || '-' },
  { key: 'price', label: '最新价', width: 60, minWidth: 52, sortable: true, cellClass: 'truncate font-mono', render: (r) => fmt(r.price) },
  { key: 'pct_chg', label: '涨幅', width: 64, minWidth: 56, sortable: true, cellClass: 'truncate font-mono font-semibold', render: (r) => <span style={{ color: pctColor(r.pct_chg) }}>{fmt(r.pct_chg, '%')}</span> },
  { key: 'auction_pct', label: '竞价涨幅', width: 64, minWidth: 56, sortable: true, cellClass: 'truncate font-mono', render: (r) => <span style={{ color: pctColor(r.auction_pct) }}>{fmt(r.auction_pct, '%')}</span> },
  { key: 'auction_amount', label: '竞价金额', width: 62, minWidth: 54, sortable: true, cellClass: 'truncate font-mono', render: (r) => amount(r.auction_amount) },
  { key: 'amount', label: '金额', width: 62, minWidth: 54, sortable: true, cellClass: 'truncate font-mono', render: (r) => amount(r.amount) },
  { key: 'float_mv', label: '流值', width: 62, minWidth: 54, sortable: true, cellClass: 'truncate font-mono', render: (r) => amount(r.float_mv) },
  { key: 'topics', label: '概念', width: 72, minWidth: 64, sortable: true, cellClass: 'truncate text-slate-600', render: (r) => { const t = r.topics?.[0]; return <span title={t || ''}>{t || '-'}</span>; } },
  { key: 'content', label: '异动原因', width: 180, minWidth: 100, cellClass: 'truncate text-slate-600', render: (r, cf) => { const c = cf === 'news' ? r.news : r.reason; return <span title={c || ''}>{c || '-'}</span>; } },
];

const COL_BY_KEY: Record<string, ColDef> = Object.fromEntries(COLS.map((c) => [c.key, c]));
// 名称/概念按中文拼音（ICU 排序）比较，数字串按数值比较（"2" < "10"）；时间等 ASCII 串同用。
const COLLATOR = new Intl.Collator('zh-Hans-CN', { numeric: true, sensitivity: 'base' });
const DEFAULT_ORDER = COLS.map((c) => c.key);
// 弹性列（异动原因）默认不给宽度：colgroup 不写 width → 固定列占完后剩余空间全给它
const FLEX_KEYS = new Set(['content']);
const DEFAULT_WIDTHS: Record<string, number> = Object.fromEntries(
  COLS.filter((c) => !FLEX_KEYS.has(c.key)).map((c) => [c.key, c.width]),
);
// 动态模型列的默认宽度/最小宽度（得分/概率类窄列）
const MODEL_WIDTH = 58;
const MODEL_MIN_WIDTH = 48;

const modelColDef = (col: BoardColumn): ColDef => ({
  key: col.key,
  label: col.label,
  width: MODEL_WIDTH,
  minWidth: MODEL_MIN_WIDTH,
  sortable: col.sortable !== false,
  cellClass: 'truncate font-mono',
  render: (r) => fmtModel(r.model_values?.[col.key], col.format),
});

// ── 列顺序/列宽的共享存档（6~7 张表共用一份；localStorage 持久化）──────────────
type Prefs = { order: string[]; widths: Record<string, number> };
// v7：动态模型列改为按后端 payload 位置落位（概念列之前）；v6 存档里的模型列键
// 丢弃（基础列顺序/列宽保留），由 ensureColumns 按 payload 重新插入。
const STORAGE_KEY = 'qsg:board:columns:v7';
const LEGACY_STORAGE_KEYS = ['qsg:board:columns:v6'];
const DEFAULT_PREFS: Prefs = { order: DEFAULT_ORDER, widths: DEFAULT_WIDTHS };

function sanitizePrefs(raw: unknown, known: Set<string>): Prefs {
  const parsed = (raw && typeof raw === 'object' ? raw : {}) as { order?: unknown; widths?: unknown };
  const order: string[] = [];
  if (Array.isArray(parsed.order)) {
    for (const k of parsed.order) {
      if (typeof k === 'string' && known.has(k) && !order.includes(k)) order.push(k);
    }
  }
  for (const k of DEFAULT_ORDER) if (!order.includes(k)) order.push(k); // 缺的补到末尾
  const widths: Record<string, number> = { ...DEFAULT_WIDTHS };
  if (parsed.widths && typeof parsed.widths === 'object') {
    for (const [k, v] of Object.entries(parsed.widths as Record<string, unknown>)) {
      if (known.has(k) && typeof v === 'number' && Number.isFinite(v) && v > 0) {
        widths[k] = Math.max(k in DEFAULT_WIDTHS ? COL_BY_KEY[k].minWidth : MODEL_MIN_WIDTH, Math.round(v));
      }
    }
  }
  return { order, widths };
}

function loadPrefs(): Prefs {
  if (typeof window === 'undefined') return DEFAULT_PREFS;
  try {
    // 新键优先；旧键（v6）读出来同样过一遍清洗：清洗只认基础列，模型列键（含
    // '.'）不进存档 → 首帧由 ensureColumns 按 payload 位置插入。
    const legacy = LEGACY_STORAGE_KEYS.map((key) => window.localStorage.getItem(key)).find(Boolean);
    const raw = window.localStorage.getItem(STORAGE_KEY) || legacy || null;
    // 模块加载时尚无动态列信息，先用基础列集合清洗；动态列由 ensureColumns 合入。
    return raw ? sanitizePrefs(JSON.parse(raw), new Set(DEFAULT_ORDER)) : DEFAULT_PREFS;
  } catch {
    return DEFAULT_PREFS;
  }
}

let prefs: Prefs = loadPrefs();
const listeners = new Set<() => void>();
const subscribe = (l: () => void) => {
  listeners.add(l);
  return () => {
    listeners.delete(l);
  };
};
const getSnapshot = () => prefs;
const getServerSnapshot = () => DEFAULT_PREFS;

function updatePrefs(next: Prefs) {
  prefs = next;
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(next));
  } catch {
    /* 隐私模式/配额溢出：忽略，仅本次会话内生效 */
  }
  listeners.forEach((l) => l());
}

// 动态列到达/变化时把新列键合入存档：基础列保留用户已有顺序/宽度；
// **模型列顺序以后端 payload 为准**（列语义/优先级由后端 display_order 决定，
// 如「炸板率」必须紧跟「封板概率」）。被后端下线的列从存档里移除。
function ensureColumns(defaultOrder: string[]): void {
  const known = new Set(defaultOrder);
  // 模型列 key 形如 `<model_id>.<output_name>`，含 '.'；基础列都不是这种形态。
  const modelKeys = new Set(defaultOrder.filter((k) => k.includes('.')));
  const order = prefs.order.filter((k) => known.has(k) && !modelKeys.has(k));
  const missing = defaultOrder.filter((k) => !order.includes(k));
  for (const key of missing) {
    let insertAt = 0;
    for (let i = defaultOrder.indexOf(key) - 1; i >= 0; i--) {
      const idx = order.indexOf(defaultOrder[i]);
      if (idx >= 0) { insertAt = idx + 1; break; }
    }
    order.splice(insertAt, 0, key);
  }
  const widths = { ...prefs.widths };
  let widthsChanged = false;
  for (const key of order) {
    if (!(key in widths) && !FLEX_KEYS.has(key)) {
      widths[key] = key in DEFAULT_WIDTHS ? DEFAULT_WIDTHS[key] : MODEL_WIDTH;
      widthsChanged = true;
    }
  }
  const sameOrder = order.length === prefs.order.length && order.every((k, i) => k === prefs.order[i]);
  if (sameOrder && !widthsChanged) return;
  updatePrefs({ order, widths });
}

interface Props {
  table: BoardTableData;
  /** 全量列序（SSE 帧携带，D18）；缺省时退化为基础列。 */
  columns?: BoardColumn[];
  contentField?: ContentField;
  hideHidden?: boolean;
  /** 隐藏「已跌破 FALLEN_SEAL_PROB」的行（前端过滤，不动库；与表头计数保持一致）。 */
  hideFallen?: boolean;
  /** 隐藏「达到涨停价且封单 > LIMIT_UP_SEAL_AMOUNT」的行（前端过滤，不动库）。
   *  页面层只对首板盘中/连板盘中传入（其它表不生效）。 */
  hideLimitUp?: boolean;
}

// 可拖拽表头：整格拖动换位（>5px 才算拖动，否则算点击排序）；右缘 handle 拖列宽。
function SortableTh({
  col,
  label,
  sort,
  asc,
  onSort,
  onResizeStart,
}: {
  col: ColDef;
  label: string;
  sort: SortKey;
  asc: boolean;
  onSort: (key: SortKey) => void;
  onResizeStart: (e: ReactPointerEvent, key: string, renderedW?: number) => void;
}) {
  const { attributes, listeners, setNodeRef, transform, transition, isDragging } = useSortable({ id: col.key });
  return (
    <th className="whitespace-nowrap border-b border-slate-200 bg-slate-50 p-0 text-left font-semibold">
      {/* transform 打在块级 div 上，而不是 <th> 单元格：表格单元格上直接 transform 在跨列让位时会错位/飞走 */}
      <div
        ref={setNodeRef}
        style={{
          transform: CSS.Transform.toString(transform),
          transition,
          opacity: isDragging ? 0.5 : undefined,
          zIndex: isDragging ? 20 : undefined,
        }}
        {...attributes}
        {...listeners}
        onClick={() => {
          if (col.sortable) onSort(col.key as SortKey);
        }}
        className={`relative px-1 py-1 pr-2 ${col.sortable ? 'cursor-pointer select-none' : ''}`}
      >
        {label}
        {sort === col.key ? (asc ? ' ↑' : ' ↓') : ''}
        <span
          title="拖动调整列宽"
          onPointerDown={(e) => {
            e.stopPropagation();
            // 弹性列没存宽度，从它当前的渲染宽度开始拖，避免跳变
            onResizeStart(e, col.key, (e.currentTarget.parentElement as HTMLElement | null)?.offsetWidth);
          }}
          onClick={(e) => e.stopPropagation()}
          className="absolute right-0 top-0 h-full w-1.5 cursor-col-resize touch-none select-none hover:bg-slate-300/70"
        />
      </div>
    </th>
  );
}

export default function BoardTable({ table, columns, contentField = 'reason', hideHidden = true, hideFallen = false, hideLimitUp = false }: Props) {
  const { order, widths } = useSyncExternalStore(subscribe, getSnapshot, getServerSnapshot);
  // 动态列定义（D18）：基础列（内置渲染）+ 模型列（columns 驱动，format 渲染）。
  const colDefs = useMemo(() => {
    const modelCols = (columns || []).filter((c) => !c.base).map(modelColDef);
    const byKey: Record<string, ColDef> = {
      ...COL_BY_KEY,
      ...Object.fromEntries(modelCols.map((d) => [d.key, d])),
    };
    const defaultOrder = columns && columns.length ? columns.map((c) => c.key) : DEFAULT_ORDER;
    return { byKey, defaultOrder, modelKeys: new Set(modelCols.map((d) => d.key)) };
  }, [columns]);
  const defsRef = useRef(colDefs);
  defsRef.current = colDefs;
  // 列集合变化（新模型列/停用列）→ 合入本地存档（增量插入，不动自定义顺序）。
  const columnsKey = colDefs.defaultOrder.join('|');
  useEffect(() => {
    ensureColumns(colDefs.defaultOrder);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [columnsKey]);
  const [sort, setSort] = useState<SortKey>('time');
  const [asc, setAsc] = useState(false); // false = 降序（默认）
  const [activeKey, setActiveKey] = useState<string | null>(null); // 正在拖拽的列（DragOverlay 预览用）
  const sensors = useSensors(useSensor(PointerSensor, { activationConstraint: { distance: 5 } }));

  const valueOf = useCallback(
    (row: BoardRow, key: string): number | string | null | undefined => {
      if (defsRef.current.modelKeys.has(key)) return row.model_values?.[key] ?? null;
      // 概念列展示的是首个题材，排序口径与展示保持一致。
      if (key === 'topics') return row.topics?.[0] ?? null;
      return row[key as keyof BoardRow] as number | string | null;
    },
    [],
  );

  const rows = useMemo(() => {
    const shown = (hideHidden ? table.rows.filter((row) => !row.hidden) : table.rows)
      .filter((row) => !(hideFallen && isFallenRow(row)))
      .filter((row) => !(hideLimitUp && isLimitUpRow(row)));
    const dir = asc ? 1 : -1;
    return [...shown].sort((a, b) => {
      const av = valueOf(a, sort);
      const bv = valueOf(b, sort);
      // 空值（null/undefined/空串，含时间空串）无论升/降一律排最后。
      const aEmpty = av == null || av === '';
      const bEmpty = bv == null || bv === '';
      if (aEmpty || bEmpty) return aEmpty && bEmpty ? 0 : aEmpty ? 1 : -1;
      if (typeof av === 'number' && typeof bv === 'number') {
        return av < bv ? -dir : av > bv ? dir : 0;
      }
      return COLLATOR.compare(String(av), String(bv)) * dir;
    });
  }, [hideHidden, hideFallen, hideLimitUp, sort, asc, table.rows, valueOf]);

  const contentHeader = contentField === 'news' ? '新闻事件' : '异动原因';
  // 表的最小宽度 = 固定列之和 + 弹性列下限（弹性列本身不写死宽度，吃掉剩余空间）
  const totalWidth = useMemo(
    () => order.reduce((sum, k) => sum + (widths[k] ?? colDefs.byKey[k]?.minWidth ?? MODEL_MIN_WIDTH), 0),
    [order, widths, colDefs],
  );

  const handleSort = (key: SortKey) => {
    if (sort === key) setAsc((v) => !v);
    else {
      setSort(key);
      setAsc(false);
    }
  };

  const handleDragEnd = useCallback((e: DragEndEvent) => {
    const { active, over } = e;
    if (!over || active.id === over.id) return;
    const cur = getSnapshot();
    const from = cur.order.indexOf(String(active.id));
    const to = cur.order.indexOf(String(over.id));
    if (from < 0 || to < 0) return;
    updatePrefs({ ...cur, order: arrayMove(cur.order, from, to) });
  }, []);

  // 拖列宽：pointermove 用 rAF 节流，避免共享 store 触发 6 张表每帧全量重渲染。
  const resize = useRef<{ key: string; startX: number; startW: number } | null>(null);
  const raf = useRef(0);
  const onResizeStart = useCallback((e: ReactPointerEvent, key: string, renderedW?: number) => {
    e.preventDefault();
    const cur = getSnapshot();
    resize.current = { key, startX: e.clientX, startW: cur.widths[key] ?? renderedW ?? defsRef.current.byKey[key]?.width ?? MODEL_WIDTH };
    const onMove = (ev: PointerEvent) => {
      const r = resize.current;
      if (!r || raf.current) return;
      const w = Math.max(defsRef.current.byKey[r.key]?.minWidth ?? MODEL_MIN_WIDTH, Math.round(r.startW + ev.clientX - r.startX));
      raf.current = window.requestAnimationFrame(() => {
        raf.current = 0;
        const now = getSnapshot();
        updatePrefs({ ...now, widths: { ...now.widths, [r.key]: w } });
      });
    };
    const onUp = () => {
      resize.current = null;
      if (raf.current) {
        window.cancelAnimationFrame(raf.current);
        raf.current = 0;
      }
      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('pointerup', onUp);
    };
    window.addEventListener('pointermove', onMove);
    window.addEventListener('pointerup', onUp);
  }, []);

  return (
    <DndContext
      sensors={sensors}
      collisionDetection={closestCenter}
      onDragStart={({ active }) => setActiveKey(String(active.id))}
      onDragEnd={(e) => {
        handleDragEnd(e);
        setActiveKey(null);
      }}
      onDragCancel={() => setActiveKey(null)}
    >
      {/* 表体高度固定 7 行 = 202px（表头 25 + 7×25 + 边框 2），不随视口弹：
          行数 > 7 就在本表内滚（首板竞价 70 行也只占 202px，否则组区滚动条长达数千 px）；
          行数 < 7 也撑到 202px（两表等高、列线对齐）；空表降到 52px（表头 + 1 行，= 25+25+2）。
          组区高度固定后：视口高 < 阈值（两列 906px、一列 1659px）时组区出滚动条，
          高于阈值时多余高度变成组区底部留白。
          口径：行高 25 = 11px 字号 + leading-4 行盒 16 + py-1 8 + border-b 1；
          改字号/py/leading 必须重算 202 与阈值，且**用 px 不用 rem**（浏览器默认字号会改 rem 的实际像素）。
          行数多于可见行时在本表内滚动（scrollbar-width: thin 收敛视觉噪音），表头 sticky 吸顶。
          列宽：固定列用 colgroup 的 px，弹性列（异动原因）不写宽度 → 吃掉剩余空间；
          只有视口窄到「固定列之和 + 弹性列下限」以下才会横滚（≈858px + 边距）。 */}
      <div className={`${rows.length ? 'h-[202px] shrink-0' : 'min-h-[52px] flex-1'} overflow-auto [scrollbar-width:thin] rounded-b-lg border border-slate-200 bg-white`}>
        <table className="w-full table-fixed border-collapse text-[11px] leading-4" style={{ minWidth: totalWidth }}>
          <colgroup>
            {order.map((k) => (
              // 弹性列（异动原因）不写 width：固定列占完后，剩余宽度全归它
              <col key={k} style={widths[k] ? { width: widths[k] } : undefined} />
            ))}
          </colgroup>
          <thead className="sticky top-0 z-10 bg-slate-50 text-left text-slate-600">
            <SortableContext items={order} strategy={horizontalListSortingStrategy}>
              <tr>
                {order.map((k) => {
                  const col = colDefs.byKey[k];
                  if (!col) return null; // 后端已下线的列（存档清理前的过渡帧）
                  return (
                    <SortableTh
                      key={k}
                      col={col}
                      label={k === 'content' ? contentHeader : col.label}
                      sort={sort}
                      asc={asc}
                      onSort={handleSort}
                      onResizeStart={onResizeStart}
                    />
                  );
                })}
              </tr>
            </SortableContext>
          </thead>
          <tbody>
            {rows.length === 0 ? (
              <tr>
                <td colSpan={order.length} className="px-3 py-6 text-center text-slate-400">暂无数据</td>
              </tr>
            ) : (
              rows.map((row, index) => {
                const fallen = isFallenRow(row);
                return (
                  <tr
                    key={row.row_id}
                    // 跌破行底色固定 #F5E6B8（hover 加深一档，保持有反馈）：视觉口径，
                    // 判定阈值仍是 FALLEN_SEAL_PROB，两处一起改要同步本注释。
                    className={`border-b border-slate-100 ${fallen
                      ? 'bg-[#F5E6B8] hover:bg-[#EFDCA3]'
                      : `hover:bg-blue-50/50 ${index % 2 ? 'bg-slate-50/50' : 'bg-white'}`}`}
                  >
                    {order.map((k) => {
                      const col = colDefs.byKey[k];
                      if (!col) return null;
                      return (
                        <td key={k} className={`px-1 py-1 ${col.cellClass ?? ''}`}>
                          {col.render(row, contentField)}
                        </td>
                      );
                    })}
                  </tr>
                );
              })
            )}
          </tbody>
        </table>
      </div>
      {/* 拖动预览：紧凑 chip（只放列名、限宽），不再让整列大块跟鼠标；源列由策略做让位/吸附。 */}
      <DragOverlay>
        {activeKey ? (
          <div className="inline-flex max-w-[140px] items-center rounded border border-slate-300 bg-white px-2 py-1 text-[12px] font-semibold text-slate-700 shadow-lg">
            <span className="truncate">
              {activeKey === 'content' ? contentHeader : colDefs.byKey[activeKey]?.label ?? activeKey}
            </span>
          </div>
        ) : null}
      </DragOverlay>
    </DndContext>
  );
}
