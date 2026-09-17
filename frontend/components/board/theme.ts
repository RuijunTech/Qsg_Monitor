export const BOARD_GROUP_COLORS: Record<string, string> = {
  first: '#b42318',
  consecutive: '#c2410c',
  capacity: '#0369a1',
  news: '#475569',
};

export const pctColor = (value: number | null | undefined) =>
  value == null ? '#64748b' : value > 0 ? '#c0392b' : value < 0 ? '#16803c' : '#64748b';

export const fmt = (value: number | null | undefined, suffix = '') =>
  value == null || Number.isNaN(value) ? '-' : `${value.toFixed(2)}${suffix}`;
