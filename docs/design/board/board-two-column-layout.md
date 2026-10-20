# 看板宽屏两列布局 + 7 行保底：实现文档

> **状态**：已定稿（决策见 §1，实现见 §4）
> **影响面**：`frontend/app/board/page.tsx`（结构 + className + 注释）、
> `frontend/components/board/BoardTable.tsx`（表体 `min-h` 条件化 + thin 滚动条 + 注释）
> **不涉及**：后端、接口契约、列口径、列宽/列序 store（`qsg:board:columns:v5`）、拖拽逻辑、SSE
> **术语**：组区 = 包住全部 `section` 的竖向滚动容器；表区 = 组内包住两张表的换轴容器

---

## 1. 决策表（最终）

| # | 决策项 | 结论 |
|---|---|---|
| 1 | 两列触发 | 视口 CSS 宽 **≥1650px**（Tailwind `min-[1650px]:`）；<1650 竖排。**1650–1766 为「两列但每表横滚 ≈26~59px」区间** |
| 2 | 容器封顶 | 一列 `max-w-[1800px]`（视口 <1650 时恒不生效）；两列 `min-[1650px]:max-w-[2400px]` |
| 3 | 并排粒度 | 每组内两表并排；`GroupHeaderBar` **横跨整组**，不参与换轴 |
| 4 | 行数 | 每表**固定 7 行**（数据行，不含表头）→ 表体 `h-[202px]`；多出的行在表内滚，短表撑到 202px |
| 5 | 空表 | `rows.length === 0` → 表体 **52px**，不参与 7 行保底 |
| 6 | 短表（有数据但 <7 行） | 统一撑到 202px，接受留白（换两表等高、列线对齐） |
| 7 | 滚动层级 | **组区整块滚** + 表内各自滚（双层） |
| 8 | 两表滚动联动 | **不联动**（竞价/盘中行不对应，联动会错配标的） |
| 9 | 高屏 | **不拉高**：行数恒为 7，多余高度留在组区底部（两列 >906 / 一列 >1659 开始留白） |
| 10 | 单表（另一表被 `hideEmpty` 滤掉） | 占满整行 |
| 11 | 滚动条样式 | 组区默认；表内 `scrollbar-width: thin` |
| 12 | 常量守护 | 仅注释写算式，**不抽常量模块、不加测试**；`min-h` 用 **px 不用 rem** |
| 13 | 提交 | ① `docs(design/board)` ② `perf(frontend/board)` |

---

## 2. 阈值（唯一权威数）

### 2.1 尺寸常量（改动任何一项都必须重算阈值）

| 量 | 值 | 依据 |
|---|---|---|
| 数据行高 | **25px** | `text-[11px]` + `leading-4`(16) + `py-1` 8 + `border-b` 1 |
| 表头 | **25px** | `th p-0` + 内层 `py-1`（与数据行等高） |
| **表体（7 行）** | **202px** | 25 + 7×25 + 上下边框 2 |
| 表体（空表） | **52px** | 表头 25 + 1 行 + 2 |
| 表格标题条 | **33px** | `py-1.5` 12 + 徽标 20（表名/徽标均 11px `leading-4`，徽标再加 `py-0.5`）+ 边框 1 |
| 组头 | **34px** | `py-1.5` 12 + `text-[13px] leading-5` 20 + `border-y` 2 |
| 组头↔表间距 | **4px** | `gap-1`（组头与表区之间） |
| 同组两表间距 | **16px** | `gap-4`（表区内部） |
| 组间间距 | **8px** | `mb-2` |
| 页面 chrome | **≈63px** | 标题栏 32（`pt-2` 8 + `text-[16px] leading-6` 24）+ 工具栏 31（`pt-1` 4 + 行 18 + `pb-2` 8 + 边框 1） |

所有量按 `box-sizing: border-box` 计入（preflight 默认）。

### 2.2 两条阈值（每表固定 7 行）

表体高度固定 **202px**（表头 25 + 7×25 + 边框 2），**不随视口高度变化**：

- 行数 > 7 → 在本表内滚（首板竞价 70 行也只占 202px，否则组区滚动条会长达数千 px）；
- 行数 < 7 → 也撑到 202px（两表等高、列线对齐）；
- 空表 → 52px（表头 + 1 行）。

```
两列（宽 ≥1650）：63 + 3×(34 + 4 + 33 + 202) + 3×8 = 906px
一列（宽 <1650）：63 + 3×(34 + 4 + (16 + 33 + 202) + (33 + 202)) + 3×8 = 1659px

（组头与表之间 `gap-1` = 4px；同组两表之间 `gap-4` = 16px；组间 `mb-2` = 8px）
```

| 视口高 | 两列（≥1650 宽） | 一列（<1650 宽） |
|---|---|---|
| 900 | 滚 6px，**7 行** | 滚 759px，**7 行** |
| 906 | **临界**，7 行，不滚 | 滚 753px，7 行 |
| 1080 | 不滚，7 行，底部留白 174px | 滚 579px，7 行 |
| 1440 | 不滚，7 行，留白 534px | 滚 219px，7 行 |
| 1659 | 不滚，7 行，留白 753px | **临界**，7 行，不滚 |
| 1800 | 不滚，7 行，留白 894px | 不滚，7 行，留白 141px |
| 2235 | 不滚，7 行，留白 1329px | 不滚，7 行，留白 576px |
| 2560 | 不滚，7 行，留白 1654px | 不滚，7 行，留白 901px |

> 视口高 < 阈值时：分组区（`overflow-y-auto`）出现竖向滚动条（页面级滚动条永不出现，`main` 是 `h-dvh overflow-hidden`）；> 阈值时多余高度变成组区底部留白（**不再把表拉高**，因此组区永远没有"表很长"的巨长滚动条）。表内滚动条在「数据行数 > 7」时出现，属常态。

### 2.3 横向

```
inner   = min(视口宽, 封顶) − 16(px-2) − 15(组区滚动条)
每表宽   = (inner − 16(gap-4)) / 2
异动原因 = 每表宽 − 2(边框) − 758(12 个固定列)
```

| 视口宽 | 每表宽 | 异动原因 |
|---|---|---|
| 1650（断点，且组区有滚动条） | 801 | **顶住 100px 下限，只露出 ≈42px**，每表横向滚动 ≈59px |
| 1767 | 858 | 100px（物理下限，刚好无横滚） |
| 1920 | 936 | 176px |
| 2400（封顶） | 1176 | 416px |

- **1650–1766 是「两列但每表横滚 ≈26~59px」区间**：断点比物理下限 1767 提前了 117px，这段两表各自顶住 `table{min-width:858}`。若要这段也零横滚，需把「12 固定列 + 异动原因下限」从 858 压到 ≤826（砍 32px），并把列宽存档 v5 → v6（丢弃已存的自定义列宽）。
- 视口 >2400 时容器封顶，每表宽不再增长。

---

## 3. 结构

```
main.flex.h-dvh.flex-col.overflow-hidden                                （不动）
└ div.mx-auto.flex.min-h-0.w-full.max-w-[1800px].flex-1.flex-col
  │                                                            + min-[1650px]:max-w-[2400px]
  ├ div.mx-4.shrink-0（标题栏 + 工具栏，≈63px）
  └ div.flex.min-h-0.flex-1.flex-col.overflow-y-auto.px-2      ← 组区：唯一竖向滚动容器
    └ section.mb-2.flex.flex-col.gap-1.bg-white                ← 组：内容高（无 flex-1、无 min-h-0）
      ├ <GroupHeaderBar />（sticky top-0 z-20，横跨整组）
      └ div.flex.flex-1.flex-col.gap-4.min-[1650px]:flex-row   ← **表区（新增）：换轴只在这一层**
        ├ div.flex.min-w-0.flex-1.flex-col.shadow-sm           ← 表包装：**去 min-h-0 / 去 mt-4 / 加 min-w-0**
        │  ├ 表头条（表名 + 「N 只」）
        │  └ <BoardTable /> → div.flex-1.overflow-auto.[scrollbar-width:thin] + 条件 min-h
        └ div（同上）
```

三条不可省的约束：

1. **`min-h-0` 必须从 `section` 与表包装上移除。**
   flex 子项的 `min-height: auto` = min-content（两列 367px / 一列 724px）；保留 `min-h-0` 会允许被压到内容以下，
   而表体 `h:202` 无法再压缩 → **表体溢出并盖到下一组头上**。移除后三组最小高之和超过组区 → 组区滚动。
2. **`min-w-0` 必须加在表包装上。**
   否则 `table{min-width:858}` 成为 min-content，两张并排撑破表区 → 组级横向双滚动条。
3. **`mt-4` 必须删掉**，间距统一交给 `gap`/`mb`：组头↔表 `gap-1`(4px)、两表之间 `gap-4`(16px)、组间 `mb-2`(8px)（横排是列距、竖排是行距）。

---

## 4. 改动清单

### 4.1 `frontend/app/board/page.tsx`

```diff
@@ 容器：宽屏放宽封顶，给「异动原因」弹性列腾空间
-    <div className="mx-auto flex min-h-0 w-full max-w-[1800px] flex-1 flex-col">
+    <div className="mx-auto flex min-h-0 w-full max-w-[1800px] flex-1 flex-col min-[1650px]:max-w-[2400px]">

@@ 组：去掉 min-h-0 / flex-1，组头↔表间距收到 gap-1
-        <section key={group.id} className="mb-4 flex min-h-0 flex-1 flex-col bg-white">
+        <section key={group.id} className="mb-2 flex flex-col gap-1 bg-white">

@@ 新增「表区」容器：竖排/横排换轴只在这一层
+          <div className="flex flex-1 flex-col gap-4 min-[1650px]:flex-row">

@@ 表包装：去 mt-4、去 min-h-0、加 min-w-0
-            <div key={table.id} className="mt-4 flex min-h-0 flex-1 flex-col shadow-sm">
+            <div key={table.id} className="flex min-w-0 flex-1 flex-col shadow-sm">
```

### 4.2 `frontend/components/board/BoardTable.tsx`

表体 `min-h` 按「是否有数据」二选一，并加 thin 滚动条：

```diff
-      <div className="min-h-[4.5rem] flex-1 overflow-auto rounded-b-lg border border-slate-200 bg-white">
+      <div className={`${rows.length ? 'h-[202px] shrink-0' : 'min-h-[52px] flex-1'} overflow-auto [scrollbar-width:thin] rounded-b-lg border border-slate-200 bg-white`}>
```

- `rows` 是**已按 `hideHidden` 过滤**后的行数组，等价于「有数据的表」；空表 `rows.length === 0` → 52px。
- 202px = 25 表头 + 7×25 行 + 2 边框；52px = 25 + 25 + 2。**用 px 不用 rem**（用户改浏览器默认字号时 `rem` 会变，阈值即失真）。
- `[scrollbar-width:thin]` 仅表内生效；组区那条保持默认宽度（方便拖动）。

### 4.3 注释同步（不可省）

`page.tsx` 顶部注释与 `BoardTable.tsx` 表体上方注释当前描述的是「6 表永远正好铺满一屏」「视口 ≥876px 不横滚」，改后不再成立。必须写入：

- 两列断点 1650 与**算式**（`2×860 + 16 + 16 + 15 = 1767` 为物理下限，1650–1766 每表横滚 ≈26~59px）；
- 两条高度阈值 906 / 1659 与**算式**；
- 「202 = 7 行」、chrome 63、以及「改字号/列宽/py/leading 必须重算」。

---

## 5. 坑

| # | 坑 | 症状 | 防法 |
|---|---|---|---|
| 1 | `min-h-0` 未移除 | 表体溢出、盖住下一组表头 | 见 §3 约束 1 |
| 2 | 表包装缺 `min-w-0` | 组级横向双滚动条、sticky 表头错位 | 见 §3 约束 2 |
| 3 | `mt-4` 残留 | 横排时左表整体下移 16px | 见 §3 约束 3 |
| 4 | `section` 直接 `flex-row` | `GroupHeaderBar` 变成左侧一列，组头不再横跨 | 换轴放在表区，`section` 恒为 `flex-col` |
| 5 | 表内高度用 rem | 改了浏览器默认字号后 7 行变 8 行、阈值漂移 | 用 `h-[202px]` / `min-h-[52px]` |
| 6 | 两列断点取 1920 | 1920 屏 @125% 缩放下 `clientWidth≈1520`，**永远不触发** | 取 1650；验收时用 `document.documentElement.clientWidth` |
| 7 | 空表也撑 7 行 | 「暂无数据」占半个屏、误以为有隐藏数据 | `rows.length` 条件化 |
| 8 | 加了 `flex-wrap` | 3 表/组时折行，行高由内容决定，与「组 `flex-1` 均分」冲突 | 不加；真要支持 3 表/组需改 grid |
| 9 | 改列宽后忘了重算 | 断点/阈值静默失效（界面看不出异常） | §2.1 常量表 + 注释算式 |

---

## 6. 验收

| # | 视口 | 期望 |
|---|---|---|
| 1 | 2560×1440 | 两列；每表 ≈8 行；无组区滚动条；无异动原因列 <100px |
| 2 | **1920×1080** | 两列；每表 **7 行**；组区滚 192px；无表内横向滚动条 |
| 3 | 1650×1080 | 两列边界；异动原因顶住 100px 下限；每表横向滚动 ≈59px（预期内） |
| 4 | 1760×1080 | 一列；每表 7 行；组区滚 1215px |
| 5 | 1440×900 | 一列；每表 7 行；组区滚 1395px |
| 6 | 1440×2560（竖屏） | 一列（宽不足 1650）；无组区滚动条；每表 7 行 + 底部留白 ≈265px |
| 7 | DevTools 1649 ↔ 1650 | 断点切换正确，无闪烁、无刷新 |

辅助命令（控制台）：

```js
document.documentElement.clientWidth        // ≥1650 → 两列
const el = document.querySelector('.overflow-y-auto');
el.scrollHeight - el.clientHeight           // >0 → 组区滚动条（高度不足阈值）
[...document.querySelectorAll('*')]
  .filter(e => e.scrollWidth > e.clientWidth + 1)   // 排查横向溢出，应只剩表体
```

另需：`npx tsc --noEmit`、`next build`；勾掉部分分组（只剩 1 表 → 占满整行）；拖列宽（两表同步、列线对齐）；打开详情抽屉（不挤压布局）。

---

## 7. 残余风险（已接受）

1. **注释是唯一防线**：`25/202/33/34/63` 在 4 处重复（表体 `h`、断点注释、本文件、`BoardTable` 注释），改字号/`py-1`/`leading`/列宽时会静默失真。
2. **一列阈值 1659 的代价**：1440×900 需滚约 1 屏；<1650 宽的机器（含 1920 屏 @125% 缩放 ≈1520）都走这条。
3. **1650–1766 的横滚带**：断点提前到 1650 后，这段两列会顶住 858px 表最小宽，每表横向滚动 ≈26~59px（2560 屏 @150% ≈1707 落在这里，横滚 ≈29px）。零横滚需砍 32px 列宽并升级列宽存档。
4. **`scrollbar-width: thin`** 在 Chrome 121+/Firefox 生效，旧版退回 15px；弹性列余量 16px 可吸收。
5. **短表留白**：3 行数据的表也占 202px，换取两表等高与列线对齐。
6. **固定 7 行的代价**：高屏（两列 >906 / 一列 >1659）底部留白（如 2560 高两列留白 ≈1654px）；想看更多行只能滚表内。换来的是组区滚动条长度恒定、长表不再撑爆页面。
7. **双滚动条**：1080 高时组区 1 条 + 表内最多 6 条同时存在。
8. **不联动**：两表各自滚动，滚到不同位置时无法逐行对照（有意为之）。

---

## 8. 回滚

纯 CSS/结构改动，无数据或接口迁移。回滚 = revert 代码 commit；文档 commit 可独立保留（决策记录仍有价值）。
