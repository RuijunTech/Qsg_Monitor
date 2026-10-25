# 运行时因子目录扫描与版本化设计

> **状态**：草案 v1（待评审）
> **范围**：`qsg-signal-live` / `factor-live` 的因子 `.so` 发现与加载；Qsg_Monitor 侧因子 release 管理
> **关联**：
> - `docs/plan_20260907.md`
> - `docs/design/score/scoring-runtime-version-switch-design.md`
> - `docs/design/score/scoring-cutover-runbook.md`
> - `service/app/scoring/{init_release,release_builder,releases,layout}.py`
> - `qsg-aggregation/crates/factor-live/src/{main,manifest}.rs`
> - `hlib_rs/src/qsg-signal-live/src/{host,loader}.rs`

## 1. 目标与非目标

### 1.1 目标

1. 运行时不再依赖写死的 8 个路径或固定 `FACTOR_NAMES`。
2. 因子进程启动时扫描一个**版本化目录**，加载目录内全部合法 `.so`。
3. 新增算法 = 发布一个新 release 目录 + 切换 active 指针，不改宿主代码、不改启动命令。
4. release 不可变、可校验、可回滚、可审计。
5. 继续保证：
   - 加载顺序确定；
   - 因子名唯一；
   - ABI 不匹配直接拒绝；
   - 单个坏文件不会静默污染共享内存；
   - 共享内存容量随因子数扩展。

### 1.2 非目标（本期不做）

1. **同一进程内 `dlclose` / 热卸载**。Rust 的 `Box<dyn Signal>`、TLS、信号实例状态使安全卸载很难，且收益低。
2. 盘中无状态丢失的热切换。版本切换采用**新进程 + 新共享内存段 + 切换消费者**的蓝绿方式。
3. 无清单的“目录里有什么就加载什么”作为生产默认。生产必须 strict 校验；开发可开 discovery 模式。

## 2. 关键结论

| 问题 | 结论 |
|---|---|
| 什么时候扫描 | 因子进程**启动时**扫描 active release；不扫描整个历史版本目录 |
| 加载哪些 | active release 目录内、manifest 声明的全部 `enabled` `.so` |
| 谁决定顺序 | manifest 数组顺序；无 manifest 的 discovery 模式按插件元数据 `name` 排序 |
| 因子名从哪来 | 优先 `.so` 导出的 `qsg_factor_meta`；兼容 v1 用 `peek_signal_name()`；最后才用 manifest 文件名别名 |
| 版本怎么切 | 新 release 构建到 `releases/<id>/`，原子切换 `current.json`，新进程加载新目录 |
| 能不能热加 | 可以做到“新 release 自动生效”，但通过**进程级切换**，不做同进程卸载 |
| manifest 还要不要 | 要。manifest 是版本、顺序、哈希、参数的权威；目录扫描负责发现与一致性校验 |
| 目录里多一个 `.so` | strict 模式拒绝启动；发布命令重新生成 manifest 后才允许 |
| 下游固定 8 因子怎么办 | `FACTOR_NAMES` 降级为 legacy 默认；运行时以 `FactorCatalog` 为准；打分模型按自己声明的 required factors 做兼容门禁 |

## 3. 目录与版本布局

推荐目录：

```text
<QSG_FACTOR_ROOT>/
├── current.json                         # active 指针（唯一读入口）
├── releases/
│   ├── <factor_release_id>/
│   │   ├── factor-manifest.json
│   │   ├── liblimit_up_time_signal.so
│   │   ├── libalpha_xxx_signal.so
│   │   ├── ...
│   │   └── .sealed
│   └── <factor_release_id>/
├── staging/
│   └── <upload_id>/
│       ├── libalpha_xxx_signal.so
│       └── ...
├── leases/                              # 运行中进程的 release 租约
│   └── <factor_release_id>/
│       └── <pid>.json
└── quarantine/                          # 校验失败的文件
```

### 3.1 `current.json`

```json
{
  "schema": "qsg.factor-active",
  "version": 1,
  "release_id": "0f3f4b1e-8f0b-4f5e-9a8e-3d7f0f5b2c11",
  "label": "2026-10-21-alpha",
  "generation": 42,
  "previous_release_id": "6a0f2f5e-2f6d-4f0e-9a3e-1b2c3d4e5f60",
  "activated_at": "2026-10-21T09:12:33.123+08:00",
  "activated_by": "ops"
}
```

写入方式：

1. 写同目录临时文件 `current.json.tmp.<pid>`；
2. `fsync`；
3. `rename()` 覆盖 `current.json`。

`rename` 在同文件系统内原子。宿主只读，不写。

> 如果部署环境不支持可靠 `rename`/符号链接，可改用 `current` symlink；但不要同时维护两套真相。推荐 `current.json`，因为 NAS/容器挂载下行为更可控。

### 3.2 release 目录

- 目录名 = `factor_release_id`（UUID，保持与现有 `releases.py` 兼容）。
- `label` 放 manifest/pointer 里，便于人读。
- release 目录创建完成后 `chmod -R a-w`，并写 `.sealed`。
- 不允许原地修改；任何变更生成新 release。

### 3.3 为什么不用 `libxxx.v2.so`

不建议把版本写进文件名：

```text
factors/
  liblimit_up_time_signal.v2.so
  liblimit_up_time_signal.v3.so
```

原因：

- 扫描时会同时发现多个版本；
- 需要额外规则决定哪个生效；
- 无法表达“这一组 `.so` 是一个整体版本”；
- 回滚要还原多个文件名。

版本应体现在**目录**上，而不是文件名上。

## 4. 数据结构

### 4.1 factor manifest v2

在现有 `qsg.factor-manifest` 上扩展，保留 v1 双读：

```json
{
  "schema": "qsg.factor-manifest",
  "version": 2,
  "factor_release_id": "0f3f4b1e-8f0b-4f5e-9a8e-3d7f0f5b2c11",
  "label": "2026-10-21-alpha",
  "factor_schema_version": 4,
  "abi_version": 2,
  "architecture": "x86_64",
  "created_at": "2026-10-21T09:10:00+08:00",
  "scan_mode": "strict",
  "generation": 42,
  "expected_symbols": 6000,
  "factors": [
    {
      "name": "limit_up_time",
      "file": "liblimit_up_time_signal.so",
      "sha256": "…64 hex…",
      "abi_version": 2,
      "enabled": true,
      "params": {},
      "provides": ["limit_up_time"],
      "requires": []
    },
    {
      "name": "alpha_xxx",
      "file": "libalpha_xxx_signal.so",
      "sha256": "…64 hex…",
      "abi_version": 2,
      "enabled": true,
      "params": { "window": 30 },
      "provides": ["alpha_xxx"],
      "requires": []
    }
  ]
}
```

字段说明：

| 字段 | 作用 |
|---|---|
| `version` | manifest 格式版本；v2 增加可选字段 |
| `scan_mode` | `strict`：目录集合必须与 manifest 完全一致；`discovery`：以目录扫描为准 |
| `generation` | 激活序号，用于日志/共享内存段命名/排查 |
| `expected_symbols` | 容量估算依据，不参与业务逻辑 |
| `enabled` | 发布时保留但本次不加载；默认 true |
| `params` | 传给 `create_signal_factory(params_json)` 的构造参数 |
| `provides` | 该 `.so` 对外提供的因子名；默认等于 `name` |
| `requires` | 依赖的其他因子名；用于激活前兼容检查 |

兼容策略：

- Rust `manifest.rs` 同时接受 `version=1` 与 `version=2`；
- Python `releases.py` 的严格键集合按版本切换；
- v1 release 不需要迁移即可继续启动；
- 新建 release 默认写 v2。

### 4.2 插件元数据导出

现有 C ABI 4 函数保持不变：

```c
create_signal_factory
factory_create_signal
destroy_signal_factory
destroy_signal
```

新增可选导出（ABI v2 起要求）：

```c
const char* qsg_factor_meta(void);
```

返回 JSON：

```json
{
  "name": "alpha_xxx",
  "version": "1.2.0",
  "abi_version": 2,
  "provides": ["alpha_xxx"],
  "requires": [],
  "description": "…"
}
```

加载器逻辑：

1. `hlib_signal_abi_version` 存在且 `< REQUIRED` → 拒绝；
2. `qsg_factor_meta` 存在 → 解析 `name` / `provides` / `requires`；
3. 不存在 → 兼容 v1：`peek_signal_name(factory)` 取名字；
4. 仍取不到 → 拒绝（生产不允许靠文件名猜）。

**为什么需要元数据**：

- 扫描目录时不能只看文件名；
- 文件名可以重命名，因子名必须稳定；
- manifest 与 `.so` 可以交叉校验，防止“文件名对但内容错”。

### 4.3 ABI / 布局一致性

`.so` 与宿主必须链接同一份 `signal` crate，否则 `Box<dyn Signal>` vtable 布局不一致。建议在 ABI v2 中增加：

```c
const char* qsg_signal_layout_id(void);
```

值为 `signal` crate 的构建标识（例如 git commit + rustc 版本 + target）。宿主启动时与自身的 `signal_layout_id` 比较，不一致直接拒绝。

这比只检查 `abi_version >= 1` 更安全，尤其当目录里可能混入外部团队编译的算法。

## 5. 启动扫描与加载流程

### 5.1 Rust 接口

建议在 `factor-live` 增加一个深模块 `catalog`，调用方只关心“给我 active release 的工厂列表”：

```rust
pub struct CatalogParams {
    pub root: PathBuf,
    pub release: Option<String>,     // None = 读 current.json
    pub scan_mode: Option<ScanMode>, // None = 跟 manifest；无 manifest 则 discovery
}

pub struct LoadedCatalog {
    pub release_id: String,
    pub generation: u64,
    pub entries: Vec<LoadedFactor>,
}

pub struct LoadedFactor {
    pub name: String,
    pub file: PathBuf,
    pub sha256: String,
    pub provides: Vec<String>,
    pub requires: Vec<String>,
    pub factory: Box<dyn SignalFactory>,
}

pub fn load_active(params: &CatalogParams) -> Result<LoadedCatalog, CatalogError>;
```

`run_host()` 只接收 `LoadedCatalog` 或 `Vec<Box<dyn SignalFactory>>`，不再自己解析路径。

### 5.2 算法

```text
load_active(root, release?):
  1. release_id = release 或 read(root/current.json).release_id
  2. release_dir = root/releases/<release_id>
     校验 release_dir 在 root 内（canonicalize，拒绝 .. / symlink 逃逸）
  3. 若存在 factor-manifest.json：
       manifest = parse(v1/v2)
       scan_mode = manifest.scan_mode
     否则：
       仅当允许 discovery（开发模式）才继续；生产报错
  4. files = read_dir(release_dir) 中普通文件且后缀 .so
     忽略 .sealed / manifest / 隐藏文件
     对每个文件做 symlink_metadata，拒绝符号链接
  5. strict:
       set(files) 必须等于 set(manifest.factors[].file)
       缺文件 / 多文件 / 重复文件名 → 失败
     discovery:
       以 files 为准
  6. 按 manifest.factors 顺序（discovery 按元数据 name 排序）构建 entries
  7. 对每个 entry:
       a. sha256(file) 与 manifest 比对（discovery 跳过）
       b. dlopen
       c. 校验 hlib_signal_abi_version / qsg_signal_layout_id
       d. 读取 qsg_factor_meta 或 peek_signal_name
       e. 校验 name 与 manifest 一致、name 唯一
       f. 用 entry.params 调 create_signal_factory(params_json)
  8. 返回 LoadedCatalog
```

### 5.3 失败策略

| 场景 | 生产 strict | 开发 discovery |
|---|---|---|
| `.so` 数量与 manifest 不符 | 启动失败 | 以目录为准，WARN |
| `.so` 哈希不符 | 启动失败 | 跳过并 WARN |
| ABI/布局不匹配 | 启动失败 | 跳过并 WARN |
| 因子名重复 | 启动失败 | 启动失败 |
| 单个 `.so` `dlopen` 失败 | 启动失败 | 跳过并 WARN |
| manifest 缺失 | 启动失败 | 允许，按目录扫描 |

生产选择“启动失败”而不是“跳过坏文件”，因为部分加载会让打分模型缺列，产生看似正常但错误的分数。候选进程加载失败时只影响 candidate，`admin/scoring` 页面应保持 active 不变，并把失败原因展示在候选状态里。

### 5.4 顺序是否重要

因子共享内存按 `(name, symbol)` 存储，**加载顺序不影响因子值**。但顺序仍要确定：

- 日志/审计可复现；
- 未来若增加“因子间依赖”或“同一 timer 内的计算顺序”，不会引入随机性；
- 便于对拍。

因此 manifest 数组顺序即加载顺序；discovery 模式按 `name` 字典序。

## 6. 版本发布、激活、回滚

### 6.1 发布（build）

新增命令（可包装现有 `init_release`）：

```bash
python -m app.scoring.factor_release publish \
  --from /path/to/drop \
  --root /srv/qsg/factors \
  --label 2026-10-21-alpha \
  --created-by ops \
  --activate
```

步骤：

1. 复制到 `staging/<upload_id>/`；
2. 扫描 `*.so`；
3. 对每个 `.so` 运行 `qsg-factor-validate`：
   - `dlopen`；
   - 检查 4 个 C ABI 符号；
   - 检查 ABI / layout id；
   - 读取 `qsg_factor_meta`;
   - 实例化一个信号，确认 `name()` 非空；
4. 检查名字唯一、依赖可满足；
5. 计算 SHA-256；
6. 生成 `factor-manifest.json`（v2）；
7. `rename(staging/<id>, releases/<id>)`；
8. `seal_tree()` + 写 `.sealed`；
9. 可选 `activate`。

> 用户仍然只是“往一个目录里丢 `.so`”，但丢的是 staging，发布命令负责扫描、校验、固化版本。

### 6.2 激活（activate）

推荐蓝绿：

```text
1. 校验 target release 存在且 sealed
2. 兼容性门禁：
     score 模型 required factors ⊆ target release provides
     否则拒绝激活（见 §8.2）
3. 启动 candidate 因子进程：
     qsg-signal-live --factor-root <root> --release <target_id> \
       --segment-name qsg_factors_gen_<generation+1> ...
4. 等待 candidate 健康：
     - 进程存活
     - 心跳含 release_id / loaded_count
     - 至少一次 flush
5. 原子写 current.json（target_id, generation+1）
6. 更新 runtime_state / runtime_instances
7. 消费者切到新 segment
8. 旧进程 drain 后退出；释放 lease
9. 失败则保持 current.json 不变，candidate 退出并告警
```

**`admin/scoring` 页面禁止走“重启现有因子进程”的简化路径。** 即使当天不需要保留历史信号状态，也必须启动 candidate 新进程；否则页面操作会中断正在服务的 active 链路。

### 6.2.1 `admin/scoring` 的“不重启”语义

这里的“不重启进程”要拆开看：

| 进程 | 切换期间的行为 |
|---|---|
| FastAPI / `admin/scoring` API 进程 | 不重启、不中断请求 |
| supervisor | 不重启，只编排 candidate |
| 当前 active 因子进程 | **不重启**；继续服务到新链路确认切换后，才 drain/停止 |
| 当前 active Runner | 不重启；由 candidate Runner 接管 |
| candidate 因子进程 | **新启动**，扫描新 release，写新段 |
| candidate Runner | **新启动**，读新段 |

所以页面上的“确认切换”不会执行：

```text
kill active → 重启 active → 加载新 .so
```

而是：

```text
active 继续跑
  → 启动 candidate（新进程，扫描新 release）
  → 验证 candidate
  → 确认后切换指针/消费者
  → active drain 后停止
```

`admin/scoring` 推荐接口语义：

| 操作 | 进程动作 |
|---|---|
| 上传/构建 release | 无，只写 staging/release |
| 启动候选 | supervisor 启动 candidate 因子进程 + Runner |
| 查询候选状态 | 只读心跳/段/健康，不动进程 |
| 确认切换 | 切换指针/消费者，candidate 转正；**不重启 candidate** |
| 取消候选 | 只停 candidate；active 不受影响 |
| 回滚 | 启动旧 release 的 candidate，再切回；不重启 active |

候选必须满足以下条件才允许出现在“可切换”状态：

1. 进程存活且心跳持续；
2. `loaded_factor_count == manifest.enabled_count`；
3. 所有 `.so` 的 ABI/layout/hash 校验通过；
4. 至少完成一次共享内存 flush；
5. score 模型的 required factors 被 candidate 的 provides 覆盖；
6. 页面展示 candidate 与 active 的因子差异（新增/删除/变更）。

### 6.3 回滚

```bash
python -m app.scoring.factor_release rollback --root /srv/qsg/factors
```

- 读 `current.json.previous_release_id`；
- 按 §6.2 启动旧 release 的新进程；
- 原子切回指针；
- 旧 release 目录仍在，无需重新构建。

### 6.4 保留与 GC

- 默认保留最近 N 个 release（例如 10 个）+ `current` + `previous`。
- GC 前检查 `leases/<release_id>/`：
  - 有存活进程租约 → 跳过；
  - 无租约且不是 current/previous → 可删。
- 租约由 supervisor 在进程启动时写、退出时删；进程崩溃时按 PID 存活检测清理。

## 7. “热加载”的边界

用户说“动态加载”，需要区分三种语义：

| 语义 | 做法 | 是否推荐 |
|---|---|---|
| A. 启动时自动发现目录内全部 `.so` | 本文 §5 | ✅ 推荐，首先做 |
| B. 新 release 发布后自动生效 | watcher 发现 `current.json` 变化 → 蓝绿切换 | ✅ 推荐，第二阶段 |
| C. 同一进程内热加/热删 `.so` | `dlopen` 新库、给每个 symbol 建新 signal；旧库不卸载 | ⚠️ 仅限无状态/可预热算法 |

### 7.1 为什么不做同进程热卸载

- `DynSignalFactory` 持有 `Library`；信号实例的虚表、字符串引用、TLS 都可能指向 `.so`；
- `dlclose` 后仍可能有 `Box<dyn Signal>` 或缓存引用，导致 use-after-unload；
- 当前实现只在进程退出时 drop，未验证过安全卸载；
- 盘中卸载正在计算的因子没有业务收益，风险远大于重启进程。

### 7.2 如果确实要盘中新增因子

建议“add-only，不 remove”：

1. watcher 发现新 release；
2. 对新 `.so` 做校验；
3. 为每个已有 symbol 创建新 signal；
4. 新 signal 从下一个事件开始接收；
5. 若算法需要当天历史，先用当天 MDBX 做 catchup 预热，再挂到 live；
6. 旧 release 的 signal 继续运行到进程重启，不卸载。

这仍然会带来：

- 新旧因子集合并存，共享内存 slot 数增加；
- 新因子当天值可能不完整；
- 打分模型必须能处理“因子晚到”；
- 代码复杂度显著高于蓝绿。

因此建议：**A + B 作为正式能力，C 只作为实验开关**。

## 8. 下游契约调整

### 8.1 Python 因子消费

现状：

- `factor_store.update_factors()` 接受任意 `(name, symbol)`，不按 8 个过滤；
- `FeatureBuilder` 由模型自己的 `feature_names` 驱动；
- 因此**多出因子不会破坏现有模型**。

需要改的是“固定 8 个”的校验点：

| 位置 | 现状 | 调整 |
|---|---|---|
| `scoring/contracts.py` `FACTOR_NAMES` | 固定 8 个，运行时权威 | 降级为 `LEGACY_FACTOR_NAMES` / 默认值 |
| `check_factor_order()` | 必须与 8 个完全一致 | 改为 `check_catalog_compat(catalog, required)` |
| `release_builder.build_factor_release()` | 拒绝缺少/多出 8 个 | 接收 `FactorSpec[]`，按 manifest 构建任意集合 |
| `init_release._resolve_factor_files()` | 必须找到 8 个 | 扫描全部，按元数据/别名命名 |
| `factor_store.FACTOR_SIGNALS` | 固定 8 个集合 | 仅测试/兼容用，运行时不用于过滤 |
| `runner/pipeline.py` | 注释写 8 因子，但按快照展开 | 不改逻辑，更新文档 |

### 8.2 打分兼容门禁

新增因子不应让模型静默缺列。激活 release 前检查：

```text
required = score model contract 中的原始因子列（去掉 x_* 交叉特征）
provides = factor release 中所有 enabled 因子的 provides 并集

required ⊆ provides  → 允许激活
否则                 → 拒绝激活，列出缺失因子
```

注意区分：

- **catalog 缺少因子** → 拒绝激活（配置错误）；
- **盘中某 symbol 暂无因子值** → 仍按现有 `default_missing` / fallback 处理（运行期正常现象）。

这样不会把“发布时漏了 `.so`”伪装成“盘中还没算出来”。

### 8.3 共享内存容量

当前 `FactorTable`：

- 默认 65536 槽 × 1600B ≈ 105MB；
- 线性探测 `MAX_PROBE=8`；
- 探测窗口满时覆盖最旧槽，会**丢因子**。

因子数增加后必须扩容：

```text
required_slots = next_power_of_two(
    ceil(expected_symbols * enabled_factor_count / load_factor)
)
load_factor 建议 ≤ 0.5
```

示例（`expected_symbols=6000`）：

| 因子数 | 建议槽数 | 约内存（1600B/槽） |
|---|---|---|
| 8 | 131072 | 210MB |
| 16 | 262144 | 420MB |
| 32 | 524288 | 840MB |

实现建议：

- release manifest 写 `expected_symbols`；
- 发布/激活时计算推荐槽数，写入 supervisor 配置；
- 因子进程启动时校验 `slot_count` 与 `enabled_factor_count`，不足则拒绝启动；
- 不要依赖“覆盖最旧槽”兜底，它是最后防线，不是容量方案。

## 9. 失败处理与可观测性

### 9.1 日志

启动时一条结构化日志：

```text
factor_catalog_loaded
  release_id=...
  generation=42
  scan_mode=strict
  factors=9
  names=[limit_up_time,...,alpha_xxx]
  abi=2
  layout_id=...
```

每个文件：

```text
factor_loaded name=alpha_xxx file=libalpha_xxx_signal.so
  sha256=... abi=2 provides=[alpha_xxx]
```

失败：

```text
factor_load_failed file=... reason=abi_mismatch
  expected=2 actual=1
```

### 9.2 健康检查

`/system/health` 或 supervisor 心跳增加：

```json
{
  "factor_release_id": "...",
  "factor_generation": 42,
  "factor_count": 9,
  "factor_names": ["..."],
  "factor_catalog_ok": true
}
```

### 9.3 告警

- active release 加载失败；
- 实际加载数量与 manifest 不一致；
- 因子名重复；
- 共享内存槽数不足；
- 消费者读到的 release id 与心跳不一致。

## 10. 实施步骤

### Phase 1：可扫描，不改现有默认

1. Rust `manifest.rs` 支持 v2 可选字段；
2. 新增 `catalog.rs`，支持 `--factor-root` / `--release`；
3. `--signal` / `--manifest` 保留，作为开发/回退路径；
4. Python 新增 `factor_release publish`，可从现有 8 个 `.so` 目录生成 v2 manifest；
5. 用 8 个因子做回归，确认输出与旧路径一致。

验收：同一组 `.so` 通过 `--signal` 和 `--factor-root` 启动，因子表内容一致。

### Phase 2：动态集合 + 下游解耦

1. `build_factor_release()` 支持任意 `FactorSpec[]`；
2. `check_factor_order()` 改为 catalog 兼容检查；
3. 打分激活前做 `required ⊆ provides` 门禁；
4. 共享内存槽数按因子数计算；
5. 增加第 9 个测试因子，验证：
   - 宿主加载 9 个；
   - 因子表出现新 key；
   - 旧模型不受影响；
   - 新模型声明依赖后可打分。

### Phase 3：自动激活 / 蓝绿

1. `current.json` watcher；
2. supervisor 启动 candidate 因子进程；
3. 新 segment + 消费者切换；
4. 回滚命令；
5. lease + GC。

### Phase 4（可选）：同进程 add-only

仅在确认算法无状态或支持 catchup 预热后开启，默认关闭。

## 11. 验收用例

1. **扫描全部**：release 目录放 9 个 `.so`，manifest 9 条，启动后加载 9 个。
2. **strict 多文件**：目录多一个未登记 `.so`，启动失败并指出文件名。
3. **strict 缺文件**：manifest 有、目录无，启动失败。
4. **哈希不符**：篡改 `.so`，启动失败。
5. **ABI 不符**：用旧 ABI `.so`，启动失败。
6. **重名**：两个 `.so` 导出同名，启动失败。
7. **顺序稳定**：manifest 顺序变化只影响日志顺序，不影响因子值。
8. **回滚**：切到新 release 后回滚，旧 release 仍可加载。
9. **容量**：16 因子 × 6000 symbols，slot_count 足够，无覆盖丢失。
10. **下游兼容**：新增因子后旧模型仍可打分；新模型缺依赖时激活被拒绝。
11. **蓝绿**：candidate 失败不影响 active；成功后消费者切到新 segment。
12. **进程崩溃**：lease 清理；旧 release 不被误删。

## 12. 待确认

1. **盘中新增因子是否必须“不重启进程”立即生效？**
   - 如果必须：需要接受 add-only 的复杂度与“新因子当天状态不完整”，或每次新增都做 catchup 预热。
   - 如果可以接受分钟级切换：蓝绿进程是更稳的方案。
2. **release 目录放在本地磁盘还是 NAS？**
   - 本地：`rename`/`mmap` 简单；
   - NAS：需确认 `rename` 原子性、文件锁、`mmap` 行为；必要时先复制到本地缓存目录。
3. **因子名是否允许由发布命令从 `qsg_factor_meta` 自动发现？**
   - 推荐允许；但生产仍写 manifest 固化，避免同名/改名漂移。
4. **是否需要保留旧 `--signal` 路径？**
   - 建议保留为开发/排障开关，但生产启动只允许 `--factor-root`。
5. **共享内存 slot 预算上限是多少？**
   - 需要根据 ECS 内存和最大因子数确定；16/32 因子对应的 420MB/840MB 是否可接受。
