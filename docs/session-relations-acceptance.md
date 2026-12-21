# 会话关联面板（紧凑管理面板）验收

> 状态：**通过**（2026-12-21）。分支 `feat/session-relations-compact` @ `a5324d5e` + 本验收提交；基线 `main` @ `9368b397`。
> 生产实现：`apps/web/src/components/shell/LinkedSessionsChip.tsx`、`apps/web/src/lib/linkedRelations.ts`、
> `packages/runtime/src/ginno_runtime/api/sessions/delegations.py`、`worker_bus/watch.py`、`session_links.py`。
> E2E：`packages/runtime/tests/e2e/test_packaged_ui_session_subscription.py`（13 条，严格打包，**零 skip**）。
> 本仓库**没有**独立的产品方案 / 技术方案文档；§1 的方案回顾是从代码与两个提交的说明归纳的，方案细节以代码为准。

## 1. 方案回顾（由代码与提交归纳）

### 1.1 产品方案

右上角「关联会话」从「展示 + 原生确认框」改为**紧凑管理面板**：

| 区域 | 内容 |
|---|---|
| 顶部摘要 | 关联数 · 订阅数 · 运行中数 |
| 关系行 | 方向标签（watching / watching_me / assigned / assigned_me / orphan）、回传方式（进度 / 任务结束时回传）、操作按钮、**不可操作时的原因**（无法核实 / 当前会话只读 / 记录已失效 / 渠道 / 同步只读副本 / 无可解除关联） |
| 底部 | 搜索并订阅其他会话 |
| 行内确认条 | 二次确认不用 `window.confirm`；Esc 先取消确认再关面板，初始焦点落「取消」 |

关键语义修正：

- **stale ≠ missing**。执行器失联（`live_status=stale`）显示「失联 / lost contact」并附说明，不再显示「已丢失」。
- **停止任务按后端 `mode` 与写后刷新到的实际状态表述**（settled / requested / idle / unverified / refused），不再凭 `stopped:true` 报成功。
- 取消订阅成功后提供「撤销」，按原回传方式恢复。

### 1.2 技术方案

| 层 | 改动 |
|---|---|
| 前端纯逻辑 | 新增 `lib/linkedRelations.ts`：`live_status` 收敛（`stale` 独立、未知枚举归 `unknown`）、状态点、摘要计数、关系行原因、停止结果判定、可撤销判定。`LIVE_STATUSES` 与 runtime `worker_bus.registry.project_status` 逐一对齐。 |
| 前端类型 | `lib/api/sessions.ts`：`LinkedMember.live_status` 加 `stale`；`StopSessionResult` 增 `mode:"stale"` 与 `cleared`。 |
| 守卫 | `nativeDialogGuard.test.ts` 基线移除 `LinkedSessionsChip`（之前是豁免项）。 |
| 后端 stop | `delegations.py::stop_session` 新增 **stale 分支**：`project_status==STALE` → `clear_stale_workers(session_id)`，返回 `{stopped:true, mode:"stale", cleared:[...]}`（202）。 |
| 后端终态订阅 | `worker_bus/watch.py::_notify_terminal`：一次性终态订阅消耗后，若订阅方所有订阅用完则一并去掉 `watching` 戳（还留 digest 的不动）；`session_links.py` 新增 `unstamp_link`（只去同 id 同 rel 的戳）。 |
| i18n | `apps/web/messages/{en,zh-CN}/shell.json` 补齐文案。 |

REST 面：`GET /api/sessions/{id}/linked`、`POST /api/sessions/{id}/subscriptions`、
`DELETE /api/sessions/{id}/subscriptions/{target}`、`DELETE /api/sessions/{id}/relations/{target}/{relation}`、
`POST /api/sessions/{id}/stop`。路由集合未变，OpenAPI 快照 7 条通过。

## 2. 验收方法（严格在哪）

| 维度 | 做法 |
|---|---|
| 运行体 | 真实 PyInstaller bundle `packages/runtime/dist/ginno-runtime/ginno-runtime`（2026-12-21 00:11 构建，晚于全部 runtime 源文件改动 00:04）+ Chromium。`GINNO_E2E_RUNTIME=packaged GINNO_E2E_STRICT=1`：bundle / playwright 缺失即 fail。 |
| 伪造响应 | **无**。`page.route` 只用于「扣住请求再放行」以验证重复点击不重复发请求，不再 `fulfill` / 改写任何业务响应（409、stale / working / unknown 均为真实触发）。 |
| 模型 | `GINNO_FAKE_LLM` 剧本驱动 bash 步骤，产生真实运行中的任务。 |
| 隔离 | `HOME` 与 `GINNO_HOME` 同指 `tmp_path`；直接改索引的夹具统一走 `_edit_index`，写前断言 `paths.home()==tmp_path`。 |

## 3. 覆盖矩阵

| # | 验收点 | 用例 | 结果 |
|---|---|---|---|
| 1 | 搜索 → 订阅（行内确认，初始焦点「取消」）→ 取消订阅；行上取消 | `test_subscribe_from_search_confirm_cancel_and_row_cancel` | ✅ |
| 2 | 对方任务已结束：显示已有结果而不是再订阅 | `test_settled_task_shows_existing_result_instead_of_subscribing` | ✅ |
| 3 | 四方向关系重试、刷新、orphan 清理 | `test_directed_links_retry_reload_and_cleanup` | ✅ |
| 4 | 中文 + 深色 + stale 显示「失联」而非「已丢失」 | `test_chinese_dark_stale_watch` | ✅ |
| 5 | 停止向只读渠道的回传 | `test_stop_own_updates_to_readonly_channel` | ✅ |
| 6 | 失效订阅清理确认开着时经真实 API 重新订阅 → 服务端 409 `subscription_changed` | `test_expired_subscription_clear_refused_after_renewal` | ✅ |
| 7 | 磁盘有、进程未加载 → `unknown`（不给停止，可解除派活） | `test_disk_only_worker_is_unknown_not_running` | ✅ |
| 8 | 会话在进程里但索引行丢失 → `unavailable`（只说明「无法核实」） | `test_loaded_worker_with_lost_index_row_is_unverified` | ✅ |
| 9 | **真实运行任务**：订阅「任务结束时回传」→ 行 working → 停止任务（202 `mode=running`）→ 任务 stopped → 终态回传卡进入订阅方 history、订阅消耗 | `test_running_task_terminal_subscription_stop_and_settled` | ✅ |
| 10 | **真实 digest**：订阅运行中会话 → 回合结束订阅方 history 出现 `kind=digest` 回传卡并被唤醒回一句；取消后对方登记清空 | `test_digest_subscription_delivers_progress_and_unsubscribe_ends_it` | ✅ |
| 11 | **真实失联**：任务运行中 SIGKILL sidecar 进程组 → 重启 → 启动扫描落 `worker_stale` → 面板「lost contact」→ 停止返回 `mode=stale cleared=[worker]` → 取消订阅可撤销恢复 | `test_executor_lost_worker_is_stale_and_stop_clears_it` | ✅ |
| 12 | 紧凑面板适配视口（含 640×450 与 390 窄屏），布局/焦点 | `test_compact_panel_fits_viewport[...]` | ✅ |
| 13 | API 契约：`GET /linked` 的 relations 行键集与前端 `SessionRelation` 逐键一致；stale 停止 / running 分支形状；终态订阅消耗后去戳（digest 保留、其他关系不动） | `tests/api/test_session_subscriptions.py`、`test_session_relations.py`、`tests/unit/test_worker_bus.py` | ✅ |
| 14 | 原生 JS 对话框禁令：`LinkedSessionsChip` 不再豁免 | `apps/web/src/lib/nativeDialogGuard.test.ts`（全仓源码扫描守卫，已含在 vitest 3010 内） | ✅ |

## 4. 门禁结果（2026-12-21，集成 worktree `/Volumes/ext2/ginno-session-relations`）

| 门禁 | 命令 | 结果 |
|---|---|---|
| tsc | `apps/web: pnpm exec tsc --noEmit` | exit 0 |
| lint | `apps/web: pnpm exec next lint` | ✔ No ESLint warnings or errors |
| vitest + coverage | `apps/web: pnpm exec vitest run --coverage` | 204 files / **3010 passed**；全仓 lines 78.26%（`lib/api/sessions.ts` 90.07%，`linkedRelations.test.ts` 20 例） |
| i18n | `scripts/check_i18n.py`、`scripts/check_i18n_hardcode.py` | 6805 key 一致；0 error |
| Ruff | `packages/runtime: ruff check .` | All checks passed |
| runtime API/unit | `pytest tests/api/test_session_relations.py tests/api/test_session_subscriptions.py tests/unit/test_worker_bus.py tests/unit/test_version_single_source.py` | 84 passed |
| runtime 关联面 | `pytest tests/unit/test_event_contract.py tests/api -k "openapi or event_contract or session or link or stop or worker"` | 229 passed（含 OpenAPI 快照 7） |
| **真实 packaged E2E** | `GINNO_E2E_RUNTIME=packaged GINNO_E2E_STRICT=1 pytest tests/e2e/test_packaged_ui_session_subscription.py` | **13 passed, 0 skip**，130s |

## 5. 未覆盖项与已知缺口

1. **无截图产物**：E2E 以 DOM / 请求 / 服务端状态断言为准，不落截图；本验收的证据是 §4 的测试结果而非图像。
2. **无独立产品 / 技术方案文档**：方案只存在于提交说明与代码注释（见 §1 说明）。
3. **源码模式未在本次重跑**：上一提交记录 source 模式同集合 13 passed，本次只重跑了 packaged。
4. `vitest --coverage` 有防回归阈值（lines/statements 66、branches 92、functions 90，见 `apps/web/vitest.config.*`），本次 78.26 / 92.34 / 92.09 均过线；阈值是防回归而非指标目标。
5. 桌面壳（Tauri）内的人工点验未做；E2E 跑的是 Chromium 对真实 sidecar。
