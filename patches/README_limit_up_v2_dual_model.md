# limit_up_v2 双模型（clf + rank）— 待应用补丁

> **已废弃（2026-12-04）**：84 列链路（`app/models/pkl_v2.py`、`app/score/pkl84/`、
> `test_pkl84.py`、`test_pkl_v2.py`、`tools/pkl84_dump.py`、`score_so/mapping.txt`）
> 已整体退役，主链切到 249 列（`app/models/pkl249.py`，模型 `limit_up_v3`）。
> 本补丁的上下文文件已不存在，**不要再 apply**；保留仅为历史记录。

**状态**：已写好并验证，**未应用**（2026-11-24 14:40 盘中，按要求不重启、不 reload）。

## 改了什么

| 列 | 之前 | 之后 |
|---|---|---|
| 封板概率 `seal_prob` | `limit_up_b0_clf.pkl` 概率 | 不变 |
| 得分值 `score` | `seal_prob × 100`（同一个 clf） | `limit_up_b0_rank.pkl`（lambdarank）的**当日截面分位 ×100**（0–100） |

两个 pkl 每轮都跑，共用同一份 84 维特征矩阵（只算一次特征），两列是独立信号
（2026-11-24 全市场实测 spearman≈0.12，top10 零重合）。

口径可用环境变量切换（默认 `pctile`）：

```
QSG_RANK_SCORE_MODE=pctile    # 当日截面分位 0–100（默认，与原始分同序、跨日可比）
QSG_RANK_SCORE_MODE=sigmoid   # sigmoid(raw)×100，实测挤在 33–53
QSG_RANK_SCORE_MODE=raw       # raw×100，可正可负，跨日不可比，仅调试
```

rank 权重缺失时降级为旧口径 `score = seal_prob×100` 并打 warning，不整轮作废。

## 已就位的部分（无需再动）

- `service/models/limit_up_v2/v1/model/limit_up_b0_rank.pkl` 已拷贝到位
  （运行中的 Runner 已在启动时加载完 clf，不受影响）。
- `board_model_column` 里已有 `limit_up_v2.score`（得分值 / float:0）与
  `limit_up_v2.seal_prob`（封板概率 / prob），**无需改 DB**。
- 前端无需改：两列都按 `output_name` 动态渲染。

## 应用步骤（建议 15:00 收盘后）

```bash
cd /home/liuhong/qbuild/Qsg_Monitor
git apply --check patches/limit_up_v2_dual_model.patch   # 干跑
git apply patches/limit_up_v2_dual_model.patch           # 落地（2 个文件）

# app/ 变更会让 uvicorn --reload 立刻重启 → 因子链路重启 → 一次全天重放
# （实测约 10 分钟、1 核满 + 178MB/s 磁盘读）。只重启 Runner 则没有这个代价：
kill $(pgrep -f '^[^ ]*/python[0-9.]* -m app\.runner\.multi_main$')
cd service && set -a && source .env.dev && set +a
QSG_MODELS_ROOT=$PWD/models setsid nohup .venv/bin/python -m app.runner.multi_main \
  >> ../logs/multi-runner.log 2>&1 < /dev/null &
```

校验：

```bash
cat /dev/shm/qsg_scores_v2.status.json | python3 -m json.tool | head
# 两列不应再成 100 倍关系
python3 - <<'EOF'
import sqlite3
c=sqlite3.connect('file:service/data/immutablev2.db?mode=ro',uri=True)
q="""select ts_code, round(max(case when output_name='score' then value end),2),
            round(max(case when output_name='seal_prob' then value end),4)
     from model_score_latest where model_id='limit_up_v2' and trade_date='20261124'
     group by ts_code limit 5"""
print(*c.execute(q), sep='\n')
EOF
```

回滚：`git apply -R patches/limit_up_v2_dual_model.patch`，
删掉 `service/models/limit_up_v2/v1/model/limit_up_b0_rank.pkl`，重启 Runner
（即使不删 rank pkl，旧代码也只找 `limit_up_b0_clf.pkl`，不影响）。

## 验证记录（2026-11-24 14:30，真因子段 5224 只）

- 沙箱 `/tmp/verify`（复制 service/app + 新 pkl_v2.py + 真 bundle + 真 segment）：
  `pytest tests/test_pkl_v2.py -q` → **14 passed**（含端到端全市场出分）。
- `seal_prob` 与旧实现逐票比对：最大差异 **0.00e+00**（clf 路径未动）。
- 稳态耗时：首轮 2.2s（日线块冷启动，旧实现同样有），之后 **0.19–0.23s/轮**。
- `score` 分布：pctile min 0 / 中位 50 / max 100；sigmoid 32.6–52.8；raw -72.8–+11.2。
- 排序影响：按封板概率 top10 与按得分值 top10 **重合 0 只**（换了信号，不是换单位）。
