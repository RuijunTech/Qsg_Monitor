// 分组色块统一用蓝色：之前按组区分色相（红/橙/蓝/灰）混排不成体系，
// 且资讯组的 #475569 与未知分组的兜底色 #64748b 几乎一样，看起来像没上色。
const GROUP_BLUE = '#0369a1';

export const BOARD_GROUP_COLORS: Record<string, string> = {
  first: GROUP_BLUE,
  consecutive: GROUP_BLUE,
  capacity: GROUP_BLUE,
  news: GROUP_BLUE,
};

export const pctColor = (value: number | null | undefined) =>
  value == null ? '#64748b' : value > 0 ? '#c0392b' : value < 0 ? '#16803c' : '#64748b';

export const fmt = (value: number | null | undefined, suffix = '') =>
  value == null || Number.isNaN(value) ? '-' : `${value.toFixed(2)}${suffix}`;

// 封板概率（seal_prob）后端是 [0,1] 的概率值（如 0.5589 表示 55.89%），
// 展示时需 ×100，不能和其它已是百分数的字段（pct_chg / auction_pct）一样直接拼 '%'。
export const fmtProb = (value: number | null | undefined) =>
  value == null || Number.isNaN(value) ? '-' : `${(value * 100).toFixed(2)}%`;

/** 成交额/流通市值：元 → 亿/万（看板基础列与模型列共用）。 */
export const amount = (value: number | null | undefined) => {
  if (value == null) return '-';
  if (Math.abs(value) >= 100000000) return `${(value / 100000000).toFixed(2)}亿`;
  if (Math.abs(value) >= 10000) return `${(value / 10000).toFixed(1)}万`;
  return value.toFixed(0);
};

/** 模型列渲染（§5.5 format 词表；未知 format 按 float:2 兜底）。 */
export const fmtModel = (value: number | null | undefined, format?: string | null): string => {
  if (value == null) return '-';
  const [kind, arg] = (format || 'float:2').split(':');
  const digits = Number.isFinite(Number(arg)) ? Math.max(0, Math.min(6, Number(arg))) : 2;
  switch (kind) {
    case 'int':
      return value.toFixed(0);
    case 'pct':
      return `${(value * 100).toFixed(digits)}%`;
    case 'prob':
      return `${(value * 100).toFixed(1)}%`;
    case 'amount':
      return amount(value);
    default:
      return value.toFixed(digits);
  }
};
