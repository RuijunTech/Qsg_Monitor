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
