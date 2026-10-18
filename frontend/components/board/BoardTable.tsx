'use client';

import {
  useCallback,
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
import type { BoardRow, BoardTableData } from '@/lib/boardTypes';
import { fmt, fmtProb, pctColor } from './theme';

export type ContentField = 'reason' | 'news';

// 可排序列：#1 时间 + 全部数值列（代码/名称/概念/文本列不参与）。
type SortKey =
  | 'time'
  | 'price'
  | 'pct_chg'
  | 'auction_pct'
  | 'auction_amount'
  | 'amount'
  | 'float_mv'
  | 'score'
  | 'seal_prob';

const amount = (value: number | null) => {
  if (value == null) return '-';
  if (Math.abs(value) >= 100000000) return `${(value / 100000000).toFixed(2)}亿`;
  if (Math.abs(value) >= 10000) return `${(value / 10000).toFixed(1)}万`;
  return value.toFixed(0);
};

// ── 13 列定义：展示顺序/列宽都由此驱动（顺序、宽度可拖拽，见下方 shared store）──
type ColDef = {
  key: string;
  label: string;
  width: number; // 默认宽度（px）
  minWidth: number;
  sortable?: boolean;
  cellClass?: string;
  render: (row: BoardRow, contentField: ContentField) => ReactNode;
};

const COLS: ColDef[] = [
  { key: 'time', label: '时间', width: 70, minWidth: 56, sortable: true, cellClass: 'truncate font-mono text-slate-500', render: (r) => r.time?.slice(0, 8) || '-' },
  { key: 'code', label: '代码', width: 70, minWidth: 56, cellClass: 'truncate font-mono font-semibold text-slate-700', render: (r) => r.code || '-' },
  { key: 'name', label: '名称', width: 90, minWidth: 72, cellClass: 'truncate text-slate-800', render: (r) => r.name || '-' },
  { key: 'price', label: '最新价', width: 70, minWidth: 56, sortable: true, cellClass: 'truncate font-mono', render: (r) => fmt(r.price) },
  { key: 'pct_chg', label: '涨幅', width: 70, minWidth: 56, sortable: true, cellClass: 'truncate font-mono font-semibold', render: (r) => <span style={{ color: pctColor(r.pct_chg) }}>{fmt(r.pct_chg, '%')}</span> },
  { key: 'auction_pct', label: '竞价涨幅', width: 80, minWidth: 64, sortable: true, cellClass: 'truncate font-mono', render: (r) => <span style={{ color: pctColor(r.auction_pct) }}>{fmt(r.auction_pct, '%')}</span> },
  { key: 'auction_amount', label: '竞价金额', width: 88, minWidth: 72, sortable: true, cellClass: 'truncate font-mono', render: (r) => amount(r.auction_amount) },
  { key: 'amount', label: '金额', width: 84, minWidth: 72, sortable: true, cellClass: 'truncate font-mono', render: (r) => amount(r.amount) },
  { key: 'float_mv', label: '流值', width: 84, minWidth: 72, sortable: true, cellClass: 'truncate font-mono', render: (r) => amount(r.float_mv) },
  { key: 'score', label: '得分', width: 70, minWidth: 56, sortable: true, cellClass: 'truncate font-mono', render: (r) => fmt(r.score) },
  { key: 'seal_prob', label: '封板概率', width: 80, minWidth: 64, sortable: true, cellClass: 'truncate font-mono', render: (r) => fmtProb(r.seal_prob) },
  { key: 'topics', label: '概念', width: 110, minWidth: 80, cellClass: 'truncate text-slate-600', render: (r) => { const t = r.topics?.[0]; return <span title={t || ''}>{t || '-'}</span>; } },
  { key: 'content', label: '异动原因', width: 400, minWidth: 120, cellClass: 'truncate text-slate-600', render: (r, cf) => { const c = cf === 'news' ? r.news : r.reason; return <span title={c || ''}>{c || '-'}</span>; } },
];

const COL_BY_KEY: Record<string, ColDef> = Object.fromEntries(COLS.map((c) => [c.key, c]));
const DEFAULT_ORDER = COLS.map((c) => c.key);
const DEFAULT_WIDTHS: Record<string, number> = Object.fromEntries(COLS.map((c) => [c.key, c.width]));
const KNOWN = new Set(DEFAULT_ORDER);

// ── 列顺序/列宽的共享存档（6~7 张表共用一份；localStorage 持久化）──────────────
type Prefs = { order: string[]; widths: Record<string, number> };
const STORAGE_KEY = 'qsg:board:columns:v2';
const DEFAULT_PREFS: Prefs = { order: DEFAULT_ORDER, widths: DEFAULT_WIDTHS };

function sanitizePrefs(raw: unknown): Prefs {
  const parsed = (raw && typeof raw === 'object' ? raw : {}) as { order?: unknown; widths?: unknown };
  const order: string[] = [];
  if (Array.isArray(parsed.order)) {
    for (const k of parsed.order) {
      if (typeof k === 'string' && KNOWN.has(k) && !order.includes(k)) order.push(k);
    }
  }
  for (const k of DEFAULT_ORDER) if (!order.includes(k)) order.push(k); // 缺的补到末尾
  const widths: Record<string, number> = { ...DEFAULT_WIDTHS };
  if (parsed.widths && typeof parsed.widths === 'object') {
    for (const [k, v] of Object.entries(parsed.widths as Record<string, unknown>)) {
      if (KNOWN.has(k) && typeof v === 'number' && Number.isFinite(v) && v > 0) {
        widths[k] = Math.max(COL_BY_KEY[k].minWidth, Math.round(v));
      }
    }
  }
  return { order, widths };
}

function loadPrefs(): Prefs {
  if (typeof window === 'undefined') return DEFAULT_PREFS;
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    return raw ? sanitizePrefs(JSON.parse(raw)) : DEFAULT_PREFS;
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

interface Props {
  table: BoardTableData;
  contentField?: ContentField;
  hideHidden?: boolean;
  onSelect?: (row: BoardRow, contentField: ContentField) => void;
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
  onResizeStart: (e: ReactPointerEvent, key: string) => void;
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
        className={`relative px-2 py-2 pr-3 ${col.sortable ? 'cursor-pointer select-none' : ''}`}
      >
        {label}
        {sort === col.key ? (asc ? ' ↑' : ' ↓') : ''}
        <span
          title="拖动调整列宽"
          onPointerDown={(e) => {
            e.stopPropagation();
            onResizeStart(e, col.key);
          }}
          onClick={(e) => e.stopPropagation()}
          className="absolute right-0 top-0 h-full w-1.5 cursor-col-resize touch-none select-none hover:bg-slate-300/70"
        />
      </div>
    </th>
  );
}

export default function BoardTable({ table, contentField = 'reason', hideHidden = true, onSelect }: Props) {
  const { order, widths } = useSyncExternalStore(subscribe, getSnapshot, getServerSnapshot);
  const [sort, setSort] = useState<SortKey>('time');
  const [asc, setAsc] = useState(false); // false = 降序（默认）
  const [activeKey, setActiveKey] = useState<string | null>(null); // 正在拖拽的列（DragOverlay 预览用）
  const sensors = useSensors(useSensor(PointerSensor, { activationConstraint: { distance: 5 } }));

  const rows = useMemo(() => {
    const visible = hideHidden ? table.rows.filter((row) => !row.hidden) : table.rows;
    const dir = asc ? 1 : -1;
    return [...visible].sort((a, b) => {
      // 空值（含时间空串）无论升/降一律排最后。
      if (sort === 'time') {
        const av = a.time || '';
        const bv = b.time || '';
        if (!av || !bv) return !av && !bv ? 0 : !av ? 1 : -1;
        return av < bv ? -dir : av > bv ? dir : 0;
      }
      const av = a[sort];
      const bv = b[sort];
      if (av == null || bv == null) return av == null && bv == null ? 0 : av == null ? 1 : -1;
      return av < bv ? -dir : av > bv ? dir : 0;
    });
  }, [hideHidden, sort, asc, table.rows]);

  const contentHeader = contentField === 'news' ? '新闻事件' : '异动原因';
  const totalWidth = useMemo(() => order.reduce((sum, k) => sum + (widths[k] || 0), 0), [order, widths]);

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
  const onResizeStart = useCallback((e: ReactPointerEvent, key: string) => {
    e.preventDefault();
    const cur = getSnapshot();
    resize.current = { key, startX: e.clientX, startW: cur.widths[key] ?? COL_BY_KEY[key].width };
    const onMove = (ev: PointerEvent) => {
      const r = resize.current;
      if (!r || raf.current) return;
      const w = Math.max(COL_BY_KEY[r.key].minWidth, Math.round(r.startW + ev.clientX - r.startX));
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
      {/* 每张表封顶 8 行（固定）。行高 ≈ 35px（td py-2 + 12px×1.5 行高），表头 35px。
          上限 = 35N+37，N=8 → 317px(19.8125rem)。内容不足时按内容自适应（空表只占表头 + 一行「暂无数据」），
          超出上限才在该表内滚动（表头吸顶）。行高/字号变化时同步调整。
          列宽合计 < 容器时按 w-full 比例铺满；超出则横向滚动（minWidth=列宽合计）。 */}
      <div className="max-h-[19.8125rem] overflow-auto rounded-b-lg border border-slate-200 bg-white">
        <table className="w-full table-fixed border-collapse text-[12px]" style={{ minWidth: totalWidth }}>
          <colgroup>
            {order.map((k) => (
              <col key={k} style={{ width: widths[k] }} />
            ))}
          </colgroup>
          <thead className="sticky top-0 z-10 bg-slate-50 text-left text-slate-600">
            <SortableContext items={order} strategy={horizontalListSortingStrategy}>
              <tr>
                {order.map((k) => {
                  const col = COL_BY_KEY[k];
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
              rows.map((row, index) => (
                <tr
                  key={row.row_id}
                  onClick={() => onSelect?.(row, contentField)}
                  className={`cursor-pointer border-b border-slate-100 hover:bg-blue-50 ${index % 2 ? 'bg-slate-50/50' : 'bg-white'}`}
                >
                  {order.map((k) => {
                    const col = COL_BY_KEY[k];
                    return (
                      <td key={k} className={`px-2 py-2 ${col.cellClass ?? ''}`}>
                        {col.render(row, contentField)}
                      </td>
                    );
                  })}
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>
      {/* 拖动预览：紧凑 chip（只放列名、限宽），不再让整列大块跟鼠标；源列由策略做让位/吸附。 */}
      <DragOverlay>
        {activeKey ? (
          <div className="inline-flex max-w-[140px] items-center rounded border border-slate-300 bg-white px-2 py-1 text-[12px] font-semibold text-slate-700 shadow-lg">
            <span className="truncate">
              {activeKey === 'content' ? contentHeader : COL_BY_KEY[activeKey]?.label}
            </span>
          </div>
        ) : null}
      </DragOverlay>
    </DndContext>
  );
}
