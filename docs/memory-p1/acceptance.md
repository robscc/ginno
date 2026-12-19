# 记忆 P1 端到端验收记录（2026-12-19）

## 修复和复测

| 构建 | 测试范围 | 结果 |
|---|---|---|
| `2d52cce0` | 打包 Chromium，真实前后端与本地可记录 HTTP 模型网关 | 8 通过，0 失败，0 跳过。8 次健康检查均返回对应指纹且运行时未过期 |
| `2d52cce0` | 聊天、设置及旧面板兼容 | 25 通过，0 失败，0 跳过 |
| `2d52cce0` | 前端全量、非打包 Runtime | 前端 2867 通过。Runtime 6956 通过，缺少 Playwright MCP 和 bubblewrap 的两条跳过 |
| `3bf5eb32` | 自动提炼去重、原生记忆及权限专项 | 184 通过，含新增的归档与空闲任务交叉去重测试 |

复测中，重复内容不再误标待审。四条真实输入的样本正文长度分别为 22、14、13、17 个字符，均与对应合成消息相符。空闲调度触发后能在当前智能体窗口看到待审通知。历史多选测试使用两个不同会话并核对来源 ID。四种显示组合和原文失效提示都通过。

复查自动提炼输出时发现空闲与归档任务重复提交了同一事实，4 条不同内容产生 5 个待审项。`3bf5eb32` 在自动提炼时复用已有待审项，追加来源并增加唯一性断言。外部供应商的提炼质量、实际 Hindsight 服务和 WKWebView 尚未验证。

## 初测记录（保留失败证据）

> 范围：`feat/memory-p1` 集成提交 **04f52d3d**（五组合入）的 packaged 产物。
> 结论先行：**8 个用例 6 通过、2 失败、0 跳过**。两条失败都是产品缺陷（不是测试问题），
> 已在本文「未通过项」列明根因证据，后续复测结果见文首。

## 1. 验收环境（实测，非推断）

| 项 | 实测值 | 来源 |
|---|---|---|
| 工作目录 / 分支 / 提交 | `feat/memory-p1` · `04f52d3d68b004a2d50eb81bac0d5c823cd52425` | `git log -1` |
| sidecar 构建指纹 | `/api/health.build.fingerprint = 04f52d3d`，`built_at 2026-12-19T06:06:26Z`，`runtime_stale=false`，`version 0.7.0` | `.artifacts/memory-p1/fingerprint.json`（每个用例启动后采集） |
| runtime bundle | `packages/runtime/dist/ginno-runtime/ginno-runtime`，Mach-O arm64，mtime 2026-12-19 14:07:00（晚于提交 14:06:17） | `ls -la` |
| web bundle | `apps/web/out`：集成提交新增的 6 个前端字符串（`复用上次运行结果` / `no backfill` / `data-skipped-sessions` / `A distill is already running` / `Kinds extracted by auto-distill` / `reused earlier run`）全部在 `_next/static/chunks` 中命中；`_internal/web_messages` 与 `apps/web/messages` `diff -rq` 无差异 | `grep -l` / `diff -rq` |
| 隔离 | 每个用例独立 sidecar：`HOME` 与 `GINNO_HOME` 同指 `tmp_path`，内核分配空闲端口；夹具显式依赖根 conftest 的 `isolated_home` 并断言 `ginno_runtime.paths.home() == tmp_path` 后才写合成会话 | 测试夹具 `acc` |
| 模型 | **本地可记录假网关**（OpenAI 兼容 `/v1/chat/completions`，仅监听 127.0.0.1）；sidecar 以 `GINNO_FAKE_LLM` **关闭**启动，`providers.custom.base_url` 指向网关；每次模型调用原样记录 | `RecordingGateway` |
| 不接触 | 未使用真实用户数据（全部会话 / 条目为合成或由测试实时产生）、未调用外部模型、未推送、未清理任何分支 / worktree | — |

## 2. 验收口径

- 用例文件：`packages/runtime/tests/e2e/test_packaged_ui_memory_p1_acceptance.py`（packaged Chromium，`pytestmark = e2e`）。
- **不注入** `window.__ginnoRememberClient`、**不用** `page.route` 模拟任何契约路由、**不 skip**：浏览器里的每个请求都打到隔离 sidecar 的真实路由；缺 bundle / 路由 / 组件一律失败。
- 断言均为确定性断言：HTTP 状态码与错误码、请求次数、条目 / 提案 / 变更记录条数与字段、`kind / state / fact_kind / trigger / message_id`、标记数量（恰好 N，多打也算失败）、`data-*` 属性、视口内可见（`to_be_in_viewport(ratio=1)`）、`scrollWidth - innerWidth <= 1`、高亮 class、网关收到的抽取请求体。
- 与既有用例的关系：`test_memory_p1_chat.py` 的前端行为用例用 `page.route`，`test_packaged_ui_memory_p1_panel.py` 的提炼模型是进程内剧本模型（返回不了抽取 JSON）——两者都**不构成**本表的完整验收证据，本文件补的正是「真实客户端 + 真实服务端 + 真实抽取结果」这一层。

## 3. 结果总表

JUnit：`.artifacts/memory-p1/junit.xml` → `tests=8 failures=2 errors=0 skipped=0 time=133.0s`。
截图目录：`.artifacts/memory-p1/`（未入库；文件名 = `<用例>--<序号-步骤>.png`）。

| # | 用例 | 结果 | 覆盖的契约点 | 关键断言（实测值） | 截图 |
|---|---|---|---|---|---|
| 1 | `test_chat_capture_kinds_dedup_conflict_correction_and_sources` | ❌ **失败（仅末尾 1 条）** | 聊天主动采集、四类识别、去重 / 冲突 / 纠正、真实写入一处标记、设置页审核、回源 | 见 §4.1 | `test_chat_capture_kinds…--01…08`（8 张） |
| 2 | `test_analyze_session_history_multiselect_and_real_notifications` | ✅ 通过 | 整段会话「立即分析」、真实 WS 通知、历史多选、窄屏 / 放大 / 键盘 | 见 §4.2 | `…--01…04`（4 张） |
| 3 | `test_matrix_clickable_keyboard_overflow` ×4 | ✅ 通过 | 桌面 / 窄屏 / 放大 / 中英 / 深浅 / 键盘 / 溢出 | 见 §4.3 | `…--01-matrix` ×4 |
| 4 | `test_guards_cross_person_team_off_and_hindsight` | ✅ 通过 | 拒绝跨人、团队、禁用不写、Hindsight 不双写 | 见 §4.4 | `…--01…03`（3 张） |
| 5 | `test_auto_idle_and_archive_distill` | ❌ **失败（仅末尾 1 条）** | 真实回合采集证据、空闲提炼、归档提炼、自动变更反馈、真实状态 | 见 §4.5 | `…--01…02`（2 张）+ `auto-runs.json` |

## 4. 逐项证据

### 4.1 用例 1 —— 聊天主动采集（zh-CN / 浅色 / 1440×900）

| 断言 | 实测 |
|---|---|
| 决策 / 约束 / 偏好 / 决策 四次点击（auto-save × agent） | 每次 = 1 次 `POST …/memory/capture` + 1 次网关抽取请求 + 1 条 `state=effective` 条目 + toast「已保存到 Alfred 的私有记忆」；`capture_http == 4`、抽取请求 `== 4` |
| 四类识别 | 条目 `kind` = `constraint / decision / decision / preference`；接受纠正提案后新条目 `kind = correction`（纠正提案的 `fact_kind` 被核心层强制为 `correction`，`p1_core.py:1230`） |
| 回源到具体消息（服务端） | `GET …/memories/{id}/sources` → `message_id == t-dec`、`session_id`、`role=user` |
| 真实写入仅一处标记 | 四个直写回合 `[data-testid="msg-remembered"][data-turn-id=…]` 各恰好 1 个且挂在对应消息行内；`msg-remembered` 总数 4、`msg-remember-pending` 总数 2 |
| 去重 | toast「已有相同记忆，未重复保存」；条目仍 4；提案 `kind=duplicate, status=rejected, related_entry_ids=[原条目]`，不出现在待审列表；`msg-remembered` 为 0 |
| 空结果 | toast「没有从这条消息里提炼出可保存的内容」；`msg-remembered` / `msg-remember-pending` 均为 0；条目 4、待审 0 |
| 纠正（模型给 `corrects`） | toast「需人工审核」；`msg-remember-pending` 恰好 1；提案 `kind=correction, status=pending, related=[被纠正条目]`；条目数不变 |
| 冲突（同主题、否定极性相反） | 提案 `kind=conflict, status=pending`；`msg-remember-pending` 恰好 1；条目数不变；`capture_http == 8`、抽取请求 `== 8` |
| 设置页真实渲染 | `mem-p1-panel[data-agent-id=alfred]` 可见、`data-unavailable != true`；`mem-fact-counts[data-effective=4][data-pending=2]` 与 `GET /memory/status.counts` 一致（`effective=4, pending_proposals=2`）；冲突卡 **无** `mem-proposal-accept` |
| 审核操作 | 冲突卡点 `mem-proposal-supersede` → 提案卡消失、条目 5、旧条目 `state=superseded reason=superseded`、新条目 `kind=correction state=effective` |
| 回源到具体消息（UI） | 面板 `mem-source[data-message-id=t-cor]` 点击 → 切回工作区，`[data-msg-id="t-cor"]` 可见且带 `ring-2` 高亮（不是最新消息 `t-conf`）；不出现「不是原始来源」提示 |
| 回源失败提示 | `ginno:open-session {messageId:"compacted-away"}` → 提示含「这不是该记忆的原始来源」 |
| **去重结果不打待审标记（deda820b）** | ❌ **实测 `msg-remember-pending[data-turn-id=t-dup]` = 1**，预期 0 → 见 §5.1 |

### 4.2 用例 2 —— 立即分析 / 通知 / 历史多选（zh-CN / 深色 / 1440×900 → 390×780 + 20px 根字号）

| 断言 | 实测 |
|---|---|
| 聊天具备整段当前会话立即分析入口（非仅单条） | `msg-analyze-session[data-mode=review]` 与单条 `msg-remember[data-mode=review]` 同时存在；点击 → toast「已分析当前会话：3 条进入待审」 |
| 整段 = 一次请求带全部回合 | 网关抽取请求恰 1 次，请求体内回合 id = `[a1, a2, a3]`；提案 `fact_kind = constraint / decision / preference`、`kind=new`、`trigger=history`、`status=pending`；每条 `sources[].message_id == turn_id ∈ {a1,a2,a3}`；变更记录 `action=distill` 1 条；条目 0 |
| 自动变更、本窗口无请求（真实 WS） | 页面开着会话时由 Python 直调 capture（`request_id=ext-review-1`，先审）→ 页面出现 `msg-remember-pending[a1]`「已加入待审」；切 auto-save 后重开、直调（`ext-save-1`）→ `msg-remembered[a3]`「已记住」且无待审残留；两步 `capture_http == 0`（本窗口零请求）、无 toast |
| 自动提炼通知不误标 | distill 事件不带 `turn_id` → `msg-remember-pending` 0 个（不按回合打标） |
| 设置页历史多选（真实列表） | 行数 1、`data-blocked=false`、未选时提炼按钮禁用；勾选 → `data-selected=1` → 提炼 → `mem-history-result[data-skipped=""][data-skipped-sessions=0]`；第二次运行对已有生效条目的 a3 判 `duplicate/rejected`，待审 3+1+2=6，`data-pending=6`，`mem-last-distill[data-trigger=history]` |
| 窄屏 / 放大 / 深色 / 键盘 / 溢出 | 勾选框与提炼按钮 `to_be_in_viewport(ratio=1)`；`Space` 取消 / 重新勾选（`data-selected` 1→0→1）；`scrollWidth - innerWidth <= 1` |

### 4.3 用例 3 —— 显示矩阵（每格：一次真实直写）

| 格 | 语言 / 主题 / 视口 | 放大 | 触发方式 | 结果 |
|---|---|---|---|---|
| 0 | zh-CN / 深色 / 1280×800 | — | 鼠标 | ✅ |
| 1 | zh-CN / 浅色 / 390×760 | 根字号 20px | 键盘 Enter | ✅ |
| 2 | en / 深色 / 390×760 | 根字号 20px | 键盘 Enter | ✅ |
| 3 | en / 浅色 / 1920×1080 | — | 鼠标 | ✅ |

每格共同断言：按钮可见、`data-mode=auto-save`、`to_be_in_viewport(ratio=1)`、点击 / Enter 后 `capture_http == 1`、抽取请求 1、toast 文案按语言、`msg-remembered` 文案按语言（已记住 / Remembered）、条目 1、标记前后均无横向溢出。

### 4.4 用例 4 —— 守卫（zh-CN / 深色）

| 场景 | 实测 |
|---|---|
| 跨人（先建 `bob`，再建 bob 的会话；alfred 直调） | capture → `404 session_not_found`；混选 distill → `404 session_not_found`，`ids=[外人会话]`（整次拒绝、不静默丢弃）；本人历史列表不含该会话；bob 的条目 0；网关抽取请求 0 |
| 团队（真实 `POST /api/teams` 建队，主会话在名册） | 页面无 `msg-remember`、无 `msg-analyze-session`；直调 capture → `404 session_not_found`（在本人会话核验一步即拒，与跨人同形；契约 §9.6 的 `403 not_personal_session` 仅用于通过本人核验的团队会话，两种均计为拒绝且零写入） |
| 会话记忆 off | 按钮禁用且 `data-blocker=memory_off`，立即分析禁用；强点 → `capture_http == 0`、抽取 0、提案 0、变更记录 0；直调 capture → `403 memory_off`；distill → `200` 且 `skipped_session_ids=[该会话]`、提案 0 |
| 策略 capture=off | 按钮可点、`data-mode=off`（设计如此）；点击 → `msg-remember-status[data-error=capture_off]`；立即分析 → 错误提示含「去设置」按钮；直调 → `403 capture_off`；抽取 0、条目 0 |
| Hindsight 不双写 | 点「记住」→ `mem-target-choice` 出现，`Escape` 可取消；选原生 → 走原生提炼 **只进待审**（契约红线 5：直写仅限原生模式会话）：抽取请求 1、条目 0、提案 1 `pending/trigger=chat`、`msg-remember-pending=1`；选 Hindsight → toast「已发送 /remember」，`/remember` 进入会话；之后抽取请求仍为 1、条目 0、提案仍 1；Hindsight 会话回合结束后原生私有池样本数不变、`pool/*.jsonl` 无该会话；`status.hindsight.auto_write == false` |

### 4.5 用例 5 —— 自动路径（zh-CN / 深色，`knowledge{enabled,capture,auto_summarize}=true`）

| 断言 | 实测 |
|---|---|
| 真实回合 → 被动采集带证据 | 聊天框连发 3 条 → 私有池样本 3、抽取请求 0（回合只采集不提炼）；`capture-evidence.json[会话] = {user_message_id=第 3 条用户行 id, count=3}` |
| 真实状态与模式 | `policy.capture_mode=auto-save`、`auto_distill_pool=true`；未开启时 `idle.enabled=false, blocked=disabled` |
| 开启自动策略 | `PUT /memory/config`（`If-Match` 版本）→ `idle_distill=true, idle_minutes=5, archive_distill=true`；归档两个会话；本人全部会话 `updated` 回拨 20 分钟后 `idle.due=true, blocked=""` |
| 空闲提炼（调度自动触发，等待 ≤130s，实际约 60s） | `runs.json` 出现 `idle:*`：`trigger=idle, skipped="", samples=4`；网关抽取请求 1 次带 4 个配对回合 id；提案 `trigger=idle, status=pending`，`sources[].message_id` 均为真实用户行 id；**条目 0**（auto-save 模式下自动路径仍不直写）；提炼后池样本 0 |
| 归档提炼 | `runs.json` 出现 `archive:<会话>`：`trigger=archive`；`archived-done.json[归档会话] == run_id`；该会话抽取请求恰 1 次（只带它的用户行） |
| Hindsight 会话归档不双写 | `archived-done.json[hindsight 会话] is None`（只打「无需运行」标记）；全部抽取请求恰 2 次（idle + archive）；无任何提案来源指向该会话 |
| 自动变更无本窗口请求时的反馈 | 聊天页重开：`capture_http == 0`；idle 事件不带会话 / 回合 → `msg-remembered` 0、`msg-remember-pending` 0、无「进入待审」toast（不误标） |
| 设置页如实反映 | `mem-last-distill[data-trigger=idle]`、`data-pending=提案数`、`mem-p1-archive-distill` 已勾选 |
| **池样本带用户原文（红线 13）** | ❌ 抽取请求里 4 个配对回合的 `user:` 全为空串 → 见 §5.2 |

## 5. 未通过项（均为产品缺陷，本验收未改产品代码）

### 5.1 去重结果被打上「已加入待审」标记（用例 1 末尾，红）

- **现象**：对已有相同记忆的消息点「记住」→ toast 正确显示「已有相同记忆，未重复保存」，但该回合出现 `msg-remember-pending`（实测 1，预期 0）。该提案 `status=rejected`、待审数不变——用户看到一个不存在的待审项。违反 contract §5 / deda820b「仅为已保存的私有记忆显示回合标记」。
- **根因（代码阅读 + 复现一致）**：`apps/web/src/components/chat/stream/RememberMessageActions.tsx:193` 判据为 `result.target === "review" && proposals.length > 0`，未排除 `kind === "duplicate"`；服务端 `api/agent_memory_p1.py:capture_memory` 的非直写分支把已 rejected 的 duplicate 提案原样放进 `proposals` 返回。
- **复现**：`pytest tests/e2e/test_packaged_ui_memory_p1_acceptance.py -k test_chat_capture_kinds -x`（旧包 04f52d3d 必红；父会话告知修复版 379d7d38 上此条为 0）。
- **建议**：前端判据改为 `proposals.some(p => p.kind !== "duplicate")`（或服务端不返回 duplicate）。需补回归：本用例即可。

### 5.2 自动提炼的池样本没有用户原文（用例 5 末尾，红）

- **现象**：真实聊天回合结束后，私有池样本 `user_message_id` 有值、`capture_proof` 成立，但 **`user_text` 恒为空串**（4 个样本全部如此，见 `auto-runs.json.pool_samples`）；空闲提炼的抽取请求里 4 个配对回合 `[turn N] … user:` 全空，模型只拿到助手回复（「好的，我记下了。」）。违反 contract 红线 13「finalize 采集时把…用户原文…写进私有池样本」。
- **根因（代码定位，与实测一致）**：`api/stream/stages/run.py:327` 的 `ctx.turn_text` 是**助手**文本累加器（`list[str]`，`streamio.py:280/326` 与 `finalize.py:47/81` 追加的都是助手输出）；`finalize.py:121` 把它当作 `user_text` 传入 `capture_turn`；`memory/capture.py:_plain_user_text` 对 `list[str]` 取不到 `type=="text"` 的片段 → `None` → 落盘为 `""`。附带风险：若助手文本块是 `{"type":"text"}` 形态，会被**当成用户原文**写入。
- **影响**：空闲 / 归档自动提炼只能依据助手回复识别偏好，命中率与准确性下降；用户原文这一可信配对信息在自动路径上丢失（手动路径「记住」/「立即分析」不受影响——它们走 history 投影，已验证带原文）。
- **建议**：finalize 取真正的用户行文本（history 投影里的用户消息 `blocks`），而不是 `ctx.turn_text`；回归用例即本用例末尾断言 `user_texts_in_prompt == [...]`。

## 6. 观察到的设计取舍（非缺陷，供复核）

1. 回合标记（已记住 / 已加入待审）是 `TranscriptList` 的内存态，重开会话后不恢复（deda820b 的实现如此）；别的端的 capture 事件只在会话 socket 就绪后送达——用例 2 在重开后等 socket 再触发。
2. 策略 `capture=off` 时「记住」按钮保持可点，点击后由服务端拒绝并就地提示（`data-error=capture_off` + 去设置）；会话记忆 `off` 才是按钮禁用（`data-blocker=memory_off`）。
3. Hindsight 会话里选「原生」只进待审、不直写（红线 5 的直写条件含 `mode == native`）。
4. 团队会话直调 capture 返回 `404 session_not_found` 而非契约 §4.3 的 `403 not_personal_session`（§9.6 已说明后者只在通过本人核验时出现）。
5. 空闲提炼事件 `session_id=null`（无回合可标），聊天页无任何回合级反馈，只有设置页 / 角标刷新。

## 7. 复跑方式

```bash
cd /Volumes/ext2/ginno-memory-p1/packages/runtime
# 先 `make runtime`（dist/ginno-runtime/ginno-runtime）与 web out，确认 /api/health 指纹 = 待验提交
uv run --no-sync pytest tests/e2e/test_packaged_ui_memory_p1_acceptance.py -q \
  --junitxml=../../.artifacts/memory-p1/junit.xml
# 截图 / 指纹 / 自动路径运行记录：.artifacts/memory-p1/（可用 GINNO_P1_SHOTS_DIR 改路径；未入库）
```

预期：修复 §5.1、§5.2 后 8/8 通过；修复前恰有这两条红，且都在各自用例的**末尾**（其余断言先执行完）。
