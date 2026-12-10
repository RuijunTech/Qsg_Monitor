/** 封板风险页（`/board/seal-risk`）数据结构。 */

export interface SealRiskRow {
  ts_code: string;
  /** 去掉交易所后缀的代码（600001）。 */
  code: string;
  name: string;
  /** 首次触板时间 HH:MM:SS；未知为 null。 */
  touch_time: string | null;
  /** 首次封板时间 HH:MM:SS；从未封板为 null。 */
  seal_time: string | null;
  /** 封板概率（准入模型原始输出，未标定）；未出分为 null。 */
  seal_prob: number | null;
  /** 炸板率；只在「当前仍封着」时有值，其余 null（显示 -）。 */
  seal_open_prob: number | null;
  /** 首封 / 炸板×N / 回封(炸N次) / 触板未封；未知为空串。 */
  seal_state: string;
  is_sealed: boolean;
  price: number | null;
  pct_chg: number | null;
}

export interface SealRiskFrame {
  date: string;
  rows: SealRiskRow[];
  /** 构建时刻 `YYYY-MM-DD HH:MM:SS`。 */
  updated_at: string;
}
