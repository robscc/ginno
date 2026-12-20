# P2 任务中心「已完成子代理」清理：最终方案与验收证据

> 状态：已集成（后端 `feat/p2-tasks-api` 17cdc471 + 前端 `feat/p2-tasks-ui` e3bbe942，基线 `origin/main` e0c9858b）。
> 本文是最终方案 + 验收证据；实现细节以代码注释为准（`api/tasks_overview.py` 文件头、`lib/api/tasksOverview.ts` 历史段）。

## 1. 产品语义

- 任务中心新增「已完成的子代理」分组：只收**终态**子代理（成功 / 失败 / 取消），运行中、等待中的句柄不进历史。
- 「清理」= **归档**：把子代理从默认列表里收起。只改会话索引（`sessions/_index.json`）里 `subagent.archived_at / archived_by / archive_request_id` 三个键。
  结果摘要、会话 jsonl、checkpoint、产物**不读、不改、不删**；不碰会话级 `archived` 旗标（那是侧栏归档）。
- 清理后 8 秒内可**撤销**（一次性令牌）；撤销只还原可见性，**不会重跑**任何子代理。
- 「自动归档 / 保留期」是**只读策略状态**：服务端默认关闭（7 天自动归档、30 天保留），到期只提示（`retention_purge: hint_only`），不自动删除。本版本没有写端点与执行器，前端策略卡不可点。

## 2. 契约（服务端真源，前端对齐它）

| 方法 / 路径 | 请求 | 响应 |
|---|---|---|
| `GET /api/tasks/subagents` | `status`（success\|failed\|cancelled\|stopped\|done）、`agent_id`、`team_id`、`origin_kind`、`completed_from`/`completed_to`（epoch 秒，闭区间）、`include_archived`、`limit`（1–500，默认 50）、`offset` | `{ok, subagents[], total, offset, limit, status_counts{success,failed,stopped}}`；先筛选后分页，按完成时间倒序 |
| `POST /api/tasks/subagents/archive` | `{session_ids[1..200], request_id?}`（`extra=forbid`） | `{ok, request_id, archived[{session_id,archived_at}], already_archived[], skipped[{session_id,reason}], archived_count, undo_token, undo_expires_at}` |
| `POST /api/tasks/subagents/archive/undo` | `{undo_token}` | `{ok, undo_token, unarchived[], skipped[{session_id,reason}]}` |
| `GET /api/tasks/subagents/archive/status` | — | `{ok, policy{auto_archive_enabled,auto_archive_after_days,retention_days,retention_purge,source}, stats, undo_ttl_s}` |

行字段：`session_id, project_slug, parent_session_id, title, goal, status, archived, archived_at, archived_by, completed_at, completed_at_source, created, updated, depth, agent_type, mode, result_summary, agent_id, team_id, origin_kind`。

错误：`422` 参数校验；`404 UNDO_UNKNOWN`；`409 UNDO_EXPIRED` / `REQUEST_ID_CONFLICT` / `RANGE_INVALID`。错误体经全局 handler 展平为顶层 `{ok:false, code, error}`（`server.py:_unwrap_structured_http_error`），OpenAPI 快照里仍是 `detail` 形态。

`skipped.reason`：`not_found`（不存在/非子代理）、`not_terminal`（附当前 `status`）、`has_live_children`（附存活后代 id，最多 20 个）、`write_failed`；撤销时另有 `not_archived` / `rearchived` / `not_found`。

## 3. 关键不变量

1. **只归档终态**：两道校验——快照校验给出 reason；真正落盘走 `_session_meta_update_all` 的读-改-写事务，回调里对**最新索引行**再校验（终态 ∧ 未归档）。全程持 `_ARCHIVE_LOCK`。
2. **父子保护**：任一直接后代仍非终态 → 父项 `has_live_children` 跳过。
3. **幂等**
   - 同 `request_id` 同 `session_ids` → 原样重放首次响应并附 `idempotent_replay: true`；同 id 不同 ids → 409。
   - 无 `request_id` / 跨窗口重复：已归档的进 `already_archived`，不报错、不重写。
   - 幂等记录只对「真正产生了归档」的请求保留；撤销会清掉对应记录，之后同 `request_id` 重试**重新执行**。
4. **撤销**：令牌一次性、8 秒有效；只还原 `archived_at` 仍等于本批写入值的行（别的窗口重新归档的进 `rearchived`）。撤销只删三个归档键——没有任何「重新调度」路径。
5. **不动数据**：归档 + 撤销各一次索引写；不打开 checkpoint / jsonl / artifacts；不 bump `updated`（不改侧栏排序）。
6. **自动归档策略只读**：读 `settings.subagent.auto_archive`，缺省关闭；状态端点不写 settings。

## 4. 集成时解决的冲突（前端假设契约 → 服务端真实契约）

前端分支先于后端落地，按一份假设契约编写（`/api/tasks/overview/history*`）。集成时以前端适配后端：

| 前端原假设 | 实际后端 | 处理 |
|---|---|---|
| `GET /tasks/overview/history`，行字段 `id / plan_id / source / has_log / has_artifacts / agent_name`，顶层 `items / counts / agents / teams` | `GET /tasks/subagents`，行主键 `session_id`，顶层 `subagents / status_counts` | `normalizeSubagentHistory` 改读 `session_id/created/completed_at/result_summary/archived_at`；`status_counts.stopped` 并入前端 `cancelled`；去掉 `agents/teams` 下拉 |
| 筛选 `source` + `since` | `status` + `completed_from`（无 source 维度） | 筛选条改为「状态 + 时间」；`agent_id/team_id` 查询参数保留在 `buildHistoryQuery`，UI 暂不暴露 |
| `POST /history/cleanup`，`ids` 可省略（按筛选批量） | `POST /subagents/archive`，`session_ids` 必填 1..200 | 前端必须显式下发 id 列表（当前页可清理项 / 勾选项），空批不发请求；带 `request_id`（UUID）作幂等键 |
| 响应 `deleted / skipped[].id` | `archived[] / already_archived[] / skipped[].session_id+reason / undo_expires_at` | `archived = archived_count`；`already_archived` 并入 `skipped:archived`；原因码映射 `not_terminal|has_live_children→running`、`not_found|write_failed→missing`；乐观移除改用服务端逐条回执 `archived[].session_id` |
| `rerun` 按钮 → `POST /history/rerun` | 无端点 | **移除**重跑入口（清理/撤销语义本就不重跑） |
| 产物按钮（`has_artifacts`）+ 事件 `ginno:open-subagent-artifacts` | 无字段，且全仓无监听者 | **移除**；「记录」按钮打开子代理自己的会话 |
| `PUT /history/settings` + 可点开关 | 无写端点，策略只读 | 策略卡改为只读状态标记（已开启/未开启），文案注明只读、不自动删除 |
| `undo_ttl_s` 在归档响应里 | 只有 `undo_expires_at`；`undo_ttl_s` 在 status 端点 | 由到期时刻换算并钳到 1..8 秒 |

i18n（`messages/{en,zh-CN}/right.json` 的 `right.tasksOverview.history`）：删除 `filter.agent/team/source`、`sources.*`、`errors.rerunFailed`、`actions.artifacts/rerun`；新增 `filter.status`、`autoArchive.on/off`；改写 `skipped.running/missing`、`errors.settingsFailed`、`autoArchive.*`、`actions.logs`。

## 5. 验收证据

命令均在 `/Volumes/ext2/ginno-p2-tasks-integration` 执行。

| 门禁 | 命令 | 结果 |
|---|---|---|
| 后端相关 pytest | `uv run --group test --extra docs --locked pytest -q tests/api/test_tasks_subagents_cleanup_e2e.py tests/api/test_tasks_subagents_archive.py tests/unit/test_plans_child_settlement_index.py tests/api/test_openapi_contract.py tests/unit/test_event_contract.py` | **64 passed** |
| ruff | `ruff check src tests/api` | All checks passed |
| tsc | `pnpm exec tsc --noEmit` | 无错误 |
| vitest（全量 + coverage） | `pnpm run test:coverage` | **202 files / 2990 tests passed**；`tasksOverview.ts` 行覆盖 98.34%（lib）与 97.91%（API） |
| lint | `pnpm run lint` | No ESLint warnings or errors |
| i18n | `python3 scripts/check_i18n.py` / `check_i18n_hardcode.py` | 6783 key 一致；0 error |
| 空白 | `git diff --check` | 通过 |

### 端到端用例（`tests/api/test_tasks_subagents_cleanup_e2e.py`，隔离 `GINNO_HOME`，真实路由 + 真实索引落盘）

合成：主会话 `main-1` 下 5 个子代理 `sub-ok(done) / sub-fail(failed) / sub-cancel(stopped) / sub-running(running) / sub-waiting(waiting)`；`sub-ok` 之下再有运行中的孙代 `grand-running`（父子关系）；6 个会话各带 jsonl + checkpoint + `artifacts/out.md`（sha256 登记）。

| 验收点 | 断言 |
|---|---|
| 历史只收终态 | 默认列表 = 3 条；`status_counts = {success:1, failed:1, stopped:1}`；`status=cancelled` 只回 `sub-cancel`；`status=running` → 422 |
| 分页 | `limit=2` → 2/1/0 条，三页 `total` 恒为 3 |
| 批量清理只归档终态 | 5 个全提交 → `archived = [sub-cancel, sub-fail]`；`skipped = {sub-ok: has_live_children(children=[grand-running]), sub-running: not_terminal(running), sub-waiting: not_terminal(waiting)}` |
| 运行中不可见归档标记 | 非终态行的 `subagent` 无 `archived_at` |
| 归档后可见性 | 默认列表只剩 `sub-ok`；`include_archived=true` 回 3 条，`sub-fail.archived=true, archived_by=user` |
| 产物/数据不动 | 归档后、撤销后、跨窗口重复后三次比对 6 个会话目录 sha256 全等；`result_summary` 不变；会话级 `archived` 旗标未写 |
| 撤销恢复可见性 | `unarchived = [sub-cancel, sub-fail]`；列表恢复 3 条且 `archived=false`；状态/摘要不变 |
| 撤销不重跑 | 索引写次数恰为 `[归档, 撤销]` 两次；会话 id 集合不变；全部子代理状态字典与初始完全一致；令牌复用 → 404 `UNDO_UNKNOWN` |
| 跨窗口第二次幂等 | 撤销后同 `request_id` 重试 → 重新执行（非重放）；网络重试同 id 同 ids → `idempotent_replay: true`、零写入、同令牌；窗口 B 无 `request_id` 再清理 → `already_archived`、零写入、无新令牌；同 id 不同 ids → 409 `REQUEST_ID_CONFLICT` |
| 自动归档设置 | `policy = {auto_archive_enabled:false, auto_archive_after_days:7, retention_days:30, retention_purge:hint_only, source:default}`；调用状态端点不写 `settings.json` |

后端既有用例（`test_tasks_subagents_archive.py`，28 个）另覆盖：身份筛选、完成时间区间、写事务内二次校验、撤销过期/`rearchived`、并发（同 id 恰好一次落盘、同 `request_id` 单一逻辑结果）、索引不重复解析的性能回归、策略容错。

前端用例：`tasksOverview.history.test.ts`（17）钉住查询串、状态矩阵、归一化（`stopped→cancelled`、原因码映射、`already_archived` 并入）、`session_ids + request_id` 载荷、去重与 200 上限、空批不发请求；`TasksOverviewPanel.history.test.tsx`（19）钉住状态矩阵渲染、不可清理行禁用、筛选条、清理反馈、撤销条、分页、只读策略卡、中英文词典。

## 6. 未覆盖 / 遗留

- **自动归档没有执行器**，也没有写端点：策略卡只读。要做「可开关」需要新增 settings 写路径 + 定时任务，属于新需求。
- **重跑 / 产物入口未提供**：后端没有 rerun 端点与 `has_artifacts` 字段；原前端实现调用的是不存在的端点与无人监听的事件，已移除。若要恢复，需后端先补能力。
- **智能体 / 团队筛选**：查询参数与客户端逻辑已就绪，UI 未暴露下拉（服务端不返回选项列表）。
- **浏览器层 e2e 未补**：`tests/e2e/test_packaged_ui_*.py` 需要本地 PyInstaller bundle，本次未跑；前端交互路径（清理 → 撤销条倒计时 → 撤销后回拉）只有纯逻辑与 SSR 渲染测试。
- **时钟偏差**：撤销剩余秒数由服务端 `undo_expires_at` 与客户端时钟相减再钳到 1..8 秒；客户端时钟偏差大于 8 秒时倒计时可能与服务端令牌有效期不一致（以服务端为准，过期撤销返回 409 `UNDO_EXPIRED`）。
- 归档/撤销幂等记录与令牌是**进程内存**：sidecar 重启后旧 `request_id` 不再重放（退化为 `already_archived` 幂等），未过期令牌失效（404）。
