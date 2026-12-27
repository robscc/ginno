# 🅿️ PERF-10F 全局 Context 架构拆分（暂缓）

2026-12-26 挂起，仅归档，不排期。PERF-10A–E 属本期范围；10F 本期不实施，只记录问题、重启条件与候选方案。现有 `useGinno` 行为不变。

## 现状

前端全局状态集中在 `apps/web/src/lib/store.tsx` 的单一 Context：`Ctx`（:287）包住整个 `WorkspaceShell`（`AppShell.tsx:65-69`），Provider 每次渲染都新建 `value` 对象（`store.tsx:593`）且未 `useMemo`，`Ctx.Provider` 直接下发（:721）。因此 Provider 内任一状态变更都会让全部消费者重渲染——`useGinno()` 被 75 个文件、84 处调用，集中在 chat(20)/settings(14)/right(12)/shell(7)/team(6)。

状态逻辑已按域拆成 hooks（`lib/store/useSessions.ts`、`useRightPanel.ts`、`useCodePanel.ts`、`useWorkflows.ts`、`useArtifacts.ts`、`useGoals.ts`、`usePlans.ts`、`useTeams.ts`、`useProviders.ts`、`usePreview.ts`、`useSidebarTree.ts`、`useSubagents.ts`（原 `useTodos.ts` 已随 TODO 功能移除）），但仍在 `GinnoProvider` 里拼回一个大对象。部分 hooks 通过 ref 共享可变状态（如 `sessionsRef`、`activeSessionRef`、`rightPanelOpenRef`），跨域耦合真实存在。

## 为什么暂缓

- 10A–E 已覆盖本期性能范围，10F 属架构改造，收益尚未量化。
- 缺 Profiler 基线：尚无证据表明 Context 广播是当前卡顿主因，先改会扩大回归面。
- 75 个文件依赖 `useGinno`，一次性拆分风险高。

## 重启条件

### Profiler 证据（重启前必须补齐）

在桌面打包版用 React DevTools Profiler / `<Profiler>` 采样以下场景，并与基线对比：

1. 流式输出中（高频增量更新）单次 commit 时长与 render 组件数；
2. 侧栏刷新/未读角标变化时右栏与聊天区是否重渲染；
3. 右栏 tab/宽度切换时设置页、侧栏的无效渲染；
4. 设置页编辑时聊天区的无效渲染。

建议门槛（待基线实测校准，非既定标准）：一次与某域无关的更新导致 >30 个无关消费者重渲染，或交互 commit p95 >16ms 且无效渲染占比 >50%。若采样未达到门槛，继续挂起。

### 验收标准

- 目标交互下无关消费者重渲染显著下降，且 Profiler commit 时长优于基线（数值重启时锁定）。
- 关键交互语义不变：会话切换、流式输出、右栏/代码面板切换、设置保存、子代理与定时任务事件、Goal/Plan 更新。
- `pnpm exec tsc --noEmit`、`pnpm exec vitest run`、相关打包 UI e2e 通过。
- 保留 `useGinno` 兼容导出（至少一个版本周期），不破坏现有 75 个消费者。

## 候选方案

| 方案 | 做法 | 成本 | 风险 | 适用 |
|---|---|---|---|---|
| A 渐进分域 Context | 复用已有 slice hooks，按域拆 Provider（Session/RightPanel/CodePanel/Workflow/Artifacts/Goal…），`useGinno` 聚合兼容 | 中 | 中 | 热点域明确时首选 |
| B 选择性订阅 | 状态外置为 store，组件用 `useSyncExternalStore` + selector 订阅 | 高 | 高 | A 仍不足时再评估 |
| C 最小缓解 | 先 `useMemo` 合并 value、稳定回调引用，不动消费者 | 低 | 低 | 重启第一步，用于验证收益 |

推荐路径：先做 C 并复测 Profiler；确认仍超门槛后按热点域逐个迁移到 A，B 仅作备选。

## 回退与渐进策略

- 按域独立提交、独立 Provider；单域可单独 revert，不做大爆炸替换。
- `useGinno` 保留为兼容聚合层（内部转发各域 hooks），迁移完成后再评估移除。
- 每个域迁移后用 Profiler 与测试对照，未达标即停在该域。

## 关键交互风险

- **跨域原子更新**：如切换会话会联动 `activeSessionId`、`activeRunId`、`scheduleRun`、右栏状态；拆分后需确保同一事件回调内更新仍被批处理，避免中间态闪烁或 tearing。
- **共享 ref**：`sessionsRef`/`activeSessionRef`/`rightPanelOpenRef` 由多个 hook 共写；拆分时只能单点持有并传递，禁止复制。
- **闭包陈旧值**：chat engine 等非 React 回调依赖 ref 读取最新状态；拆分不得改变 ref 更新时机。
- **整对象消费者**：`WorkspaceShell` 等取整份 `g` 的组件需改为显式多域 hooks，防止遗漏字段。
- **重渲染语义**：Provider 拆细后若 selector/记忆化不当，可能反而增加 Provider 嵌套层级的更新成本。

## 验证方法

- Profiler 前后对比：同一场景、同一构建模式（生产包 + profiling）记录 commit 时长与 render 次数。
- 单测：为 store 域 hooks 增加 render 计数或行为测试；现有 `lib/store/*.test.ts` 继续通过。
- 回归：`pnpm exec tsc --noEmit`、`pnpm exec vitest run`；桌面端手测上述关键交互；必要时跑相关 `test_packaged_ui_*`。
- 若新增 Profiler 埋点，仅在开发/性能开关下启用，不影响生产行为。
