# P2 任务中心「已完成子代理清理」严格打包验收

> 状态：**通过**（2026-12-20）。基线 `feat/p2-tasks-integration` @ `3f747fff`，打包 sidecar 指纹 `3f747fff`（`runtime_stale=false`）。
> 用例：`packages/runtime/tests/e2e/test_packaged_ui_tasks_cleanup_p2.py`（8 条，**零 skip**）。
> 方案与契约见 `docs/p2-tasks-cleanup-review.md`；本文只记严格打包验收的范围、方法、结果与已知缺口。

## 1. 验收方法（严格在哪）

| 维度 | 做法 |
|---|---|
| 运行体 | 真实 PyInstaller bundle `packages/runtime/dist/ginno-runtime/ginno-runtime`（与桌面版同路径），由 `make runtime` 产出；**不是**源码 sidecar。bundle / playwright 缺失 → **fail**，不 skip。 |
| 隔离 | `HOME` 与 `GINNO_HOME` 同指 `tmp_path`（`_isolated_sidecar.spawn_isolated`）。每次落盘前断言 `paths.home() == tmp_path` 且不等于真实 `~/.ginno`（`_assert_home`）。 |
| 替身 | **无** `page.route` / 无请求拦截；所有业务请求打到真实 sidecar 的真实路由。断言三层：UI 实际发出的请求体/查询串、服务端最终状态（HTTP 复核）、磁盘文件 sha256。 |
| 模型 | settings 默认 provider 指向**本地网关**（进程内 OpenAI 兼容 HTTP server）。清理/撤销全程**模型调用数必须为 0**——非 0 即说明触发了重跑。 |
| 数据 | 合成 7 条终态子代理（成功 4 / 失败 2 / 取消 1，带 jsonl + checkpoint + 产物）+ 2 条运行中；其中 1 条团队成员实例、1 条无智能体（unknown 来源）、1 条 40 天前完成、两条有存活后代（子代运行 / 孙代运行）。 |
| 确定性 | 等待一律 `wait_for` / `expect_response`，无固定 sleep；翻页/筛选用响应事件驱动。 |

合成数据必须在 sidecar **就绪之后**落盘：启动任务 `subagent_scheduler.reconcile` 会把索引里 `running` 的子代理改写成 `stopped`（`restart_interrupted_status`），先落盘再起 sidecar 就没有「运行中」行了。

## 2. 覆盖矩阵

| # | 验收点 | 用例 | 结果 |
|---|---|---|---|
| 1 | 运行面板「已完成的子代理」分组：只列终态（运行中不进历史）、总数徽标、成功/失败/取消计数、行上智能体与团队元数据 | `test_history_group_filters_keyboard_confirm_full_cleanup_partial_skip_undo` | ✅ |
| 2 | 状态筛选 成功 / 失败 / 取消（查询串 `status=`；`cancelled ≡ stopped`） | 同上 | ✅ |
| 3 | 时间筛选（`completed_from`；24h 排除 40 天前）+ 服务端 7d / 24h / `completed_to` 闭区间 | 同上 | ✅ |
| 4 | 智能体 / 团队 / 来源筛选（`agent_id`、`team_id`、`origin_kind=agent\|member\|unknown\|team`） | 同上（**服务端 HTTP 层**，见 §5 缺口 1） | ✅ / UI 未暴露 |
| 5 | 键盘：Enter 开确认 → 初始焦点在「取消」→ Esc 关闭且**零**归档请求、焦点回触发器 → 再开 → Tab 到确认 → Enter **恰发一次** `/api/tasks/subagents/archive` | 同上 | ✅ |
| 6 | 全量清理确认：请求体显式带当前页全部可清理 id + `request_id`（UUID） | 同上 | ✅ |
| 7 | 部分跳过：有存活子代/孙代的两条进 `skipped:has_live_children`（递归保护，`children=["sub-live-grand"]`），反馈条列出原因，行保留 | 同上、`test_rapid_repeat_cleanup_25x_is_idempotent` | ✅ |
| 8 | 撤销提示：「Cleaned up N · undo within Ns」撤销条 → 撤销 → 全部恢复可见、状态/摘要不变、**无新会话行**（不重跑）、网关 0 调用 | 同上 | ✅ |
| 9 | 失败产物保留：失败任务的 jsonl / checkpoint / 产物 sha256 逐字节不变；归档只加 `archived_at/archived_by` | `test_selected_cleanup_keeps_failed_artifacts_cross_window_idempotent_token_once` | ✅ |
| 10 | 选中清理：仅勾选可清理项才可用；请求体恰为勾选 id | 同上 | ✅ |
| 11 | 跨窗口重复：无 `request_id` → `already_archived`、零写入、无新令牌；同 `request_id` → `idempotent_replay`；令牌一次性（二次撤销 404 `UNDO_UNKNOWN`） | 同上 | ✅ |
| 12 | 单条行内归档同样给撤销条 | 同上 | ✅ |
| 13 | **25 次快速重复清理**：每轮 3 种形态（无 request_id / 同 request_id 重放 / 新 request_id）共 75 次请求，全部零归档，**索引文件字节不变**；UI 再点一次「清理已完成」→ 服务端全跳过、无撤销条、索引不变 | `test_rapid_repeat_cleanup_25x_is_idempotent` | ✅ |
| 14 | 自动归档设置：`/archive/status` 策略 = 关闭 / 7 天 / 30 天 / `hint_only`；策略卡**只读**（卡内 0 个可交互控件）、文案与策略一致、点击状态标记后策略与 `settings.json` 均不变 | `test_auto_archive_policy_card_is_read_only` | ✅ |
| 15 | 窄屏（430×860）× 深浅色 × 中英文（4 组合）：键盘经顶部面板条进右栏、筛选条 Tab 可达、Enter 开确认（文案本地化）、初始焦点「取消/Cancel」、Esc 零请求；页面与分组无横向溢出 | `test_narrow_keyboard_theme_language[4]` | ✅ |

## 3. 运行方式与产物

```bash
# 仓库根：出 bundle（web 静态导出 + PyInstaller）
make runtime
# 严格验收（零 skip；JUnit + 截图 + 构建指纹）
cd packages/runtime && uv run --no-sync --group test --extra docs pytest \
  tests/e2e/test_packaged_ui_tasks_cleanup_p2.py -q -rA \
  --junitxml=dist/p2-acceptance/junit.xml
```

产物（`packages/runtime/dist/p2-acceptance/`，dist 已 gitignore；可用 `GINNO_P2_EVIDENCE_DIR` 改目录）：

- `junit.xml` — `tests="8" failures="0" errors="0" skipped="0"`，52.7s。
- `build-fingerprint.json` — `/api/health` 的 `build.fingerprint=3f747fff`、`built_at=2026-12-20T02:33:22Z`、`runtime_stale=false`、runtime 二进制 sha256。
- 截图：`01-history-group-en-light`、`01b-filter-24h`、`02-partial-skip-undo-banner`、`03-after-undo-restored`、`04-rapid-25x-idempotent`、`05-auto-archive-policy`、`06-narrow-{zh-CN,en}-{dark,light}`。

## 4. 结果

```
8 passed, 0 skipped in 52.73s
ruff check tests/e2e/test_packaged_ui_tasks_cleanup_p2.py: All checks passed!
```

关键观察（均为真实打包 sidecar 上的实测）：

- 归档 + 撤销只改会话索引的三个归档键；9 个会话目录的 jsonl / checkpoint / 产物 sha256 在「清理 → 撤销 → 25 次重复 → 再清理」之后全部不变。
- 全流程本地网关调用数为 0：清理与撤销没有任何重跑路径。
- 前端把「有存活后代的终态行」也算作可清理（按钮计数含它们），服务端二次校验跳过并给出 `has_live_children`；反馈条明确显示「Cleaned up N — some records were skipped」。

## 5. 已知缺口（不影响本次通过，记录给后续）

1. **智能体 / 团队 / 来源筛选只有服务端维度**：`GET /api/tasks/subagents` 支持 `agent_id` / `team_id` / `origin_kind`，但集成后的前端筛选条只暴露「状态 + 时间」（见 `p2-tasks-cleanup-review.md` §4）。本验收对这三个维度打到真实打包 sidecar 的 HTTP 层验证，UI 层仅验证行上展示智能体/团队元数据。若产品要在 UI 暴露，需前端改动（范围外，未动）。
2. **单条行内归档不带 `request_id`**：前端 `archiveSubagentHistory(id)` 只发 `session_ids`。网络重试落到服务端 `already_archived` 分支，无副作用、无新令牌——幂等性由服务端状态保证而非幂等键。可接受，但与批量清理的幂等键策略不一致。
3. **行内「不可清理原因」不含存活后代**：`tasks-history-skipped-rows` 只列已归档/运行中行；有存活后代的终态行要等清理后的反馈条才显示原因。信息不丢，但不是事前提示。
4. **撤销条 8 秒窗口未做过期路径**：用例覆盖了「撤销成功」与「令牌二次使用 404」；「倒计时归零后撤销条自动消失 / `UNDO_EXPIRED`」未在浏览器里等待 8 秒验证（API 层由 `tests/api/test_tasks_subagents_archive.py` 覆盖）。
