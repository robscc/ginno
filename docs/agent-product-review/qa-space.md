# QA space：P06 / P08 / P09 / P13 真实端到端补缺

## 2026-12-19 复验更新 · P09-03

修复提交 `a1e4d71e`。原执行器曾把成员默认会话当成话题执行会话，导致回复进入团队主流。修复后执行和回执共用同一目标会话，按历史接口的 `blocks` 与 `teamReply` 验证正文、署名、投递与会话 ID。

集成工作树重建的 PyInstaller 包（提交前指纹 `d1bb7a2d-dirty`）在隔离环境复跑 `test_packaged_ui_a13_space_*.py`，JUnit 记录 20 通过、0 失败、0 错误、0 跳过，用时 170.568 秒。回执 `delivered`，目标话题 1 条，主流与另一个话题均为 0 条。重放两帧后仍为 1 张卡片。原失败记录保留供追溯。20 是自动化测试数，不能据此推断所有关联需求的显示矩阵均通过。

本地复查路径位于集成树 `packages/runtime/dist/qa-space-recheck.xml` 和 `packages/runtime/dist/a13-space-evidence/P09-03/reply-in-named-topic.json`，不随 Git 提交。其余范围仍按各组逐项报告核验。

## 2026-12-19 布局补缺 · P08-03 / P08 授权弹窗 / P06-02 / P09 停止与续开

分支 `fix/agent13-space-layout`（基于 `7723c040`）。被测：集成树旧包 `d1bb7a2d-dirty`（修复前，web 源码与 `7723c040` 零差异）对比本分支重建包 `7723c040-dirty`（`input_fingerprint a5ae6c6f…`，web 含本分支改动）。隔离 `GINNO_HOME` + 假模型路由剧本，零外部请求，Chromium 真实浏览器。

**复现的真实缺陷（旧包，同一探针 `dist/a13_space_probe.py`，用户不滚动时实测）**

| 物理视口 | CSS 视口 | 回帖正文宽 | 输入框 | 停止键 | 记忆审核入口 | `scrollWidth−innerWidth` |
|---|---|---|---|---|---|---|
| 390×844 @100% | 390 | 132px | x=211 宽 144 | **x=431（出视口）** | **x=509（出视口）** | 0 |
| 390×844 @150% | 260 | **2px** | **x=211 宽 14** | x=431 | x=509 | 0 |
| 390×844 @200% | 195 | **0px** | x=148 宽 12 | x=368 | x=446 | 0 |
| 1280×720 @200% | 640 | 182px | 194px | **x=631 宽 100（出视口）** | x=709 | 0 |
| 1280×800 @100% | 1280 | 402px | 414px | 可达 | 高 51px、顶部越出视口 2px | 0 |

要点：五组 `scrollWidth − innerWidth` 全是 **0**——团队页根是 `overflow:hidden` 的 flex 列，内容被挤出时文档宽度不变，旧断言查不出。旧的「`scroll_into_view_if_needed` 后 bbox 在视口内」也会假绿：它会程序性横移那个 `overflow:hidden` 容器（旧包 390 下停止键 x 431→145、输入框 x 211→0），用户自己滚不动。

**根因**（均在 `apps/web/src/components/team/`）：

1. `TeamShell.tsx` 团队左栏 `w-44 shrink-0` 常驻，390 只剩 214px 给对话列，放大后更少；
2. 同文件顶栏 `h-12` 固定高、条目可被压缩：按钮文字折成多行（记忆审核入口高 51px 溢出栏外），话题条右端按钮被推到视口外；
3. `TeamTopics.tsx` 话题条控制组 `ml-auto flex`（不换行）放不下时整组溢出；
4. `TeamTopics.tsx` 目录授权开关 `disabled={busy}`：保存瞬间浏览器把焦点丢回 body，键盘用户授权后无法接着按 Space 撤销（实测：第二次 Space 无效）。

**修复**：左栏 `<640px` 改为覆盖式抽屉（默认收起，顶栏开关 `aria-expanded/aria-controls`，遮罩 / Esc / 选中团队收起并把焦点还给开关）；≥640 布局与交互逐字节不变。顶栏改为最小高 48px、可整行换行，条目 `shrink-0 whitespace-nowrap`。话题条控制组 `flex-wrap`。授权开关改 `aria-disabled`（`toggle()` 在 busy 时本就直接返回）。未改任何运行时路由。

**修复后（同一探针）**

| 物理视口 | CSS 视口 | 回帖正文宽 | 输入框 | 停止键 | 记忆审核入口 |
|---|---|---|---|---|---|
| 390 @100% | 390 | 308px | x=35 宽 320 | x=222 宽 130 | x=87 宽 103 |
| 390 @150% | 260 | 178px | x=35 宽 190 | x=16 宽 130 | x=12 宽 103 |
| 390 @200% | 195 | 113px | x=35 宽 125 | x=16 宽 130 | x=12 宽 103 |
| 1280 @200% | 640 | 182px | x=411 宽 194 | x=392 宽 130 | x=392 宽 103 |
| 1280 @100% | 1280 | 402px（不变） | 414px（不变） | x=1134（不变） | x=863 高 21px |

**新增用例**（`tests/e2e/test_packaged_ui_a13_space_layout.py`，13 条，全部用真实打包 UI）：

- P09 `test_p09_topic_stream_and_controls_reachable` ×5（390 × 100/150/200%、1280 × 100/200%）：真实团队话题 + 真实成员回帖。断言三件套——元素自身 bbox 在视口内且有最小可用宽度（回帖卡 ≥120px、输入框 ≥150px，195 CSS px 下放宽到视口 60%）、中心点 `elementFromPoint` 命中自身、未滚动时已水平落在视口内；停止 → 续开 → 目录授权 → 撤销全部靠真实 Tab / Enter / Space 完成，`focus-visible` 轮廓 2px solid，状态以 `GET /api/teams/{id}/topics` 为证。
- P08 `test_p08_team_memory_grant_modal_reachable` ×5（390 en 浅、390 zh 深、390@150% en/zh、1280@200% zh）：键盘打开弹窗；弹窗、风险提示、状态文案、条目、总开关 label、保存 / 撤销在视口内可命中；授权 / 撤销以 `GET /api/teams/{id}/private-memory` 的 `entries` 为证。
- P06-02 `test_p06_02_private_and_global_partition_narrow` ×3：记忆面板拆成「私有记忆」「全局共享副本」两张卡（各带范围说明），副本归属按 `MEMORY.md` 里 `share_to_global` 写入的标记行解析（只读既有 `GET /api/memory`，不加路由）；分享后副本卡 1 条标「私有原件仍在上方」，删除原件后私有计数 0、副本仍 1 条标「原件已删除」。

同时补齐旧用例：`test_packaged_ui_a13_space_privacy.py` 显示矩阵加 390@150% 与 390@200%（原备注为已知限制）；`test_packaged_ui_team_topics.py::test_p08_03_mount_panel_and_stopped_state_reachable` 加 390@200%（4→5 组），两处「等团队列表行 visible」改为等顶栏团队名（窄屏列表是收起的抽屉）。`TeamShell.topics.test.tsx` 加 6 条源码契约，`AgentMemoryPanel.render.test.tsx` 加 `parseSharedCopies` 2 条。

**验证**：上述 13 条 + a13 space 其余 20 条 + `test_packaged_ui_team_topics / team_memory / team / team_remove_guard / agent_memory` + `tests/api/test_team_topics.py` → **64 passed**（`-n 4`，125s；JUnit `dist/a13-space-layout-regression.xml`）。Web：`tsc --noEmit` 0 错、`next lint` 0 警告、vitest 全量通过。证据：`packages/runtime/dist/a13-space-evidence/{P09-layout,P08-grant-layout,P06-02-layout}/`（83 张截图 + json 实测表 + `probe-before.json` / `probe-after.json`），`dist/` 不入库。

**缺口（如实）**

- 390 @200% = 195 CSS px：话题公共流不再被挤出（回帖 113px、输入框 125px、停止 / 授权 / 记忆审核入口都在视口内），但一屏能读的字很少；首屏位置回帖正文可能落在悬浮控件下方，需竖向滚动（滚后命中自身已断言）。
- 未做对比度实算（沿用 P13 用例同一套组件与配色，未改颜色）。
- `AgentMemoryPanel` 的分享 / 删除确认仍用原生 `window.confirm`，与仓库「模态一律 React 自绘」纪律不一致（P06-02 旧用例依赖 `page.on("dialog")`），本次未改。
- 触屏手势、Tauri webview 实机放大未测，仅 Chromium 模拟（CSS 视口 ÷ zoom、DPR × zoom）。

## 首轮记录（修复前）

- 基线：`feat/agent13-integration` 最终提交 `d1a51de0`（2026-12-19 04:25 +0800）→ 独立 worktree `/Volumes/ext2/ginno-agent13-qa-space`，分支 `test/agent13-qa-space`。
- 被测系统：PyInstaller bundle **指纹 `cbc90c54`**（集成工作树 `packages/runtime/dist/ginno-runtime/`，构建于 04:01；`git diff --name-only cbc90c54 d1a51de0` 只有 1 个 docs 文件 + 1 个 e2e 测试文件，产品源码零差异）。bundle 是**拷贝**到 QA worktree 的 `packages/runtime/dist/`，未重建、未改动集成工作树。
- 环境：隔离 `HOME` + 临时 `GINNO_HOME`，`GINNO_FAKE_LLM=1` 且剧本只含 `when` 路由条目（零外部请求），Chromium 真实浏览器；`GINNO_E2E_STRICT=1`（缺 bundle 即红，不 skip）。
- 用例文件（仅新增）：`packages/runtime/tests/e2e/test_packaged_ui_a13_space_{harness,privacy,replies,task_tags}.py`，共 20 条。
- 复现：`cd packages/runtime && GINNO_E2E_STRICT=1 uv run --no-sync pytest tests/e2e/test_packaged_ui_a13_space_*.py -q --timeout=300`
- 结果：**19 passed / 1 failed**（5 分 56 秒，单进程）。失败项是产品缺陷，不是测试放宽点，见下「缺陷」。
- 证据目录：`packages/runtime/dist/a13-space-evidence/<用例>/`（json 实测表 + png 截图，文件名含视口/语言/主题/缩放；`dist/` 被 gitignore，需要时随包保留）。

## 证据手法

| 证据层 | 来源 | 用在哪 |
|---|---|---|
| 模型输入原文 | `GINNO_FAKE_LLM_LOG`：sidecar 进程内每次模型请求的全部消息（system 截 2000 字符，human 全文） | 「模型输入里有没有 G1 / M / I」；团队 `turn context` 是独立 human 消息，全文可判 |
| 实际注入清单 | `GET /api/sessions/{sid}/memory-usage`（本轮 manifest：entries / scope.read_private） | 私有记忆 M 是否注入；授权/撤销前后对比 |
| 磁盘记录 | `MEMORY.md`、`agents/<id>/.memory/pool/*.jsonl`、`teams/<tid>/members/<iid>/memory-candidates.jsonl`、`agents/<id>/instincts/**/observations.jsonl` | 分享副本数、采集去向、本能未被写入 |
| 服务端台账 | `deliveries` / `topic.budget` / `history` 消息 id / `tasks[].origin` | 幂等、预算、回帖落点、任务来源 |
| 请求 | `page.expect_request`（share 请求体、`/api/tasks?agent_id=reso`） | 取消分享零请求、筛选 URL |
| 显示 | 几何边界、`document.scrollWidth`、computed style WCAG 对比度、`route_web_socket` 注入重复帧、rAF 逐帧采样 | 显示验收 |

## 逐条记录

### P06-02 全局分享与删除（个人撤销）

| 项 | 结论 | 证据 |
|---|---|---|
| 功能 | **通过** | 取消分享：确认框 1 次（文案含 `global MEMORY.md` / `Other agents can read`），share 请求 **0** 次，`MEMORY.md` 无 M；研究员下一 turn manifest `entries == []`。确认：`POST …/share` 恰 1 次、请求体 `{"confirm": true}`，`MEMORY.md` 中 M 出现 **1** 次，原件仍在。删除原件：dev 条目 1→0，`MEMORY.md` 仍 1 份副本。另开个人会话：manifest `chars` 223→315（全局副本计入），私有清单仍空。`/api/kb/list` 前后相等（公共知识库无新增）。 |
| 显示 | **通过** | 1280 / 390：删除后列表为空、`mem-new` 在视口内、无横向溢出。 |
| 证据 | `P06-02/share-cancel-confirm-delete.json`、`after-delete-{1280,390}-en-light.png` | |
| 缺项 | 用例文档要求的「私有原件和全局副本分区明确」：面板只列私有条目，全局副本在另一页，本用例只验证了计数同步，**未做同屏分区显示留证**。 | |

### P08-03 两群隐私边界

| 项 | 结论 | 证据 |
|---|---|---|
| 功能 | **通过** | 同角色 research、同话题「同题」：群一写 TEAM.md G1 后，群一模型输入含 G1；群二不含 G1 / M / I；个人会话不含 G1，含本能 I（对照），manifest 含 M（对照）。两群成员全部会话 manifest `entries == []`、`scope.team_id` 正确。个人记忆条目数不变（1），个人池只有个人 turn 样本（含 `QAASK-PER`、不含 `QAASK-T*`），团队 turn 样本落在本群 `memory-candidates.jsonl`（`scope=team`），本能 observations 无 `QAASK`。 |
| 显示 | **通过** | 4 组：1280 en 浅、390 zh 深、1280@200% zh 深、390 en 浅。切群 4 秒逐帧采样（≥10 帧）：顶栏已是群二时正文 0 帧含群一哨兵；M / I 任意帧 0 次出现；团队名、话题 tab（`aria-selected`）可见；无横向溢出。 |
| 证据 | `P08-03/privacy.json`、`display-*.json`、`team-{one,two}-*.png` | |
| 缺项 | 「切群过程中无上一群**摘要**闪现」：采样哨兵是用户正文，未单独构造成员回帖摘要做哨兵（回帖落点缺陷见下）。390@150%（260 CSS px）下话题公共流整体不可见——与 `test_packaged_ui_team_topics` 记录的 390@200% 同一主布局问题，未在本用例放宽，另行立项。 | |

### P08 私有条目授权 → 团队撤销

| 项 | 结论 | 证据 |
|---|---|---|
| 功能 | **通过** | 授权前群会话 `read_private=false`、entries 空；UI 勾选 + 总开关 + 保存 → `granted == [entry]`，下一 turn 每条成员会话 manifest `entries == [entry]`；UI「撤销」→ `granted == []`，总开关保持 true，再一 turn 全部会话 entries 空、`read_private=false`、无 M；群二全程 `[]`。 |
| 显示 | **通过**（部分） | 弹窗状态文案「读不到任何私有条目」→「仅下面勾选的条目」；1280 zh 截图。 |
| 证据 | `P08-grant/grant-then-revoke.json`、`after-revoke-1280-zh-light.png` | |
| 缺项 | 未做 390 窄屏与英文下的授权弹窗留证（现有 `test_packaged_ui_team_memory` 覆盖了 390 可达性）。 | |

### P09-03 断线与去重（回帖幂等）

| 项 | 结论 | 证据 |
|---|---|---|
| 台账幂等 | **通过** | 同键同载荷重放 → `replay=true`、同 `delivery_id`；同键不同正文 → **409 `IDEMPOTENCY_CONFLICT`**；台账 1 条；`budget.used == 1`；回执面板 1 行、无重试入口、「Responses 1/6」。`P09-03/ledger-idempotency.json` |
| 回执面板显示 | **通过** | 1280 en / 390 zh：`data-receipt` 与台账映射一致，状态有文字，待核实带「不会自动重发」说明，无重试按钮，行在视口内，无溢出。`receipt-*.json/png` |
| 回帖落点 + 去重 | **失败（产品缺陷）** | 见下。`P09-03/reply-in-named-topic.json` |
| 前端去重 | **通过**（观察） | 向话题页连注 2 条同 `message_id` 的 `team.reply` 帧 → 回帖卡 0→1（2 帧只落 1 张）。 |

### P13 任务来源标签（真实发起 + 显示矩阵）

| 项 | 结论 | 证据 |
|---|---|---|
| 功能 | **通过** | 与 it_20 不同：任务由**真实会话**发起（假模型调用 `bg_run`）。个人会话 devo → `kind=agent`、`Dev Helper`、team 空；成员会话 reso 经 @ 投递 → `kind=member`、`Researcher One` + `Research Team` + `member_id`；按任务 ID 核验；`running_total == 2`；`?agent_id=reso` / `?team_id=` 各 1 条。UI：行标签与团队标签文案正确、请求 URL 带 `agent_id=reso`、结果 1 行、全局运行数「2 running globally」不变、清除恢复 2 行。`P13/real-spawn-origins.json` |
| 显示 | **通过** | 8 组：1280/390 × en/zh × 浅/深 + 1280@200% en 浅 / zh 深。横向溢出 ≤1px、标签不压状态列、清除入口与最后一项在视口内、「发起人 / STARTED BY(uppercase)」「清除筛选 / Clear filters」「全局运行 2 / 2 running globally」文案正确；16 个 P13 文字元素 WCAG 实算对比度最小 **6.52**（要求 4.5）。`P13/display-*.json`、`tasks-*.png` |
| 缺项 | 未覆盖 P13-03/04 的真实来源（系统任务、历史缺失、同名角色）——这些是存量/启动路径，it_20 已用落盘记录覆盖，本用例不重复。 | |

## 缺陷：话题投递的 turn 跑在成员默认会话，回帖落到团队主流

**现象**（`test_p09_03_reply_once_in_named_topic_stream`，失败复现命令同上 `-k reply_once`）：

1. 对**命名话题**投递后回执是 `stalled`（UI 显示「Unverified / 待核实」），而 turn 实际在 15 ms 内完成；
2. 成员回帖写进了**团队主流（默认话题）**的公共流，被点名的话题公共流 0 条；
3. 回帖 id 是 `team-reply-<instance>-<随机>`，不带 `delivery_id`；
4. 同一投递路径在**默认话题**上是 `delivered`（见 P13 用例里成员 `bg_run` 的投递回执），问题只在命名话题。

**根因**（读代码，未改——超出本任务范围）：`packages/runtime/src/ginno_runtime/teams/deliver.py::_run_member_turn`（L439–484）取 `sid = member.session_id`（成员默认会话）跑 turn，而 `teams/topics.py::deliver_tracked`（L726–770）为话题新建并登记的是**话题成员会话**，`deliver()` 把 ack future 登记在这个话题会话上（`_TURN_START_ACKS[sid]`）。于是：

- `notify_turn_started` 的 key（默认会话）≠ 等待的 key（话题会话）→ ack 永不到，`_await_turn_start` 15 s 超时后 `_is_live` 已为 false → `stalled`；
- `lifecycle.on_turn_settled(session_id=默认会话)` 反查不到话题投递 → `post_reply(topic=None)` → `main_sid` 回落团队主会话，且 `delivery` 为空 → 随机 id；
- 话题级目录授权（`member_context_folders` 作用于话题会话）对该 turn 不生效；话题成员会话从未跑过 turn。

`sidecar.log` 原始行（证据 json 的 `sidecar_log_tail`）：

```
turn_start session=77296b2b… text='QAASK-REPLY 请回答'
turn_done  session=77296b2b… status=completed
team_reply_posted team=t_e808af2a instance=ai_509c75f7 main=1ca44955… len=6
team_deliver_new_turn … session=7fe0257b… receipt=stalled      ← 15 s 后
```

**对证据表的影响**：P08-02 / P09-01 标「通过」依据的是投递台账与 vitest；P08-02 的「话题二无话题一工作记录」在**回帖**层面不成立（回帖出现在 Main），P09-01 的「回帖有正确署名、话题和回复关联」中「话题」不成立。P09-03 的「公共回帖 1 条」成立，但落在错误话题且 id 不确定。建议：证据表这四条降为「部分通过」，修复点在 `_run_member_turn` 按 `topic_id` 取话题会话（或由 `deliver_tracked` 传入 sid），并补 `tests/api/test_team_topics.py` 的「命名话题回帖落点 + 回执 delivered」断言。

## 验证

```
GINNO_E2E_STRICT=1 uv run --no-sync pytest tests/e2e/test_packaged_ui_a13_space_*.py -q --timeout=300
→ 19 passed, 1 failed (test_p09_03_reply_once_in_named_topic_stream，缺陷见上)
uv run --no-sync ruff check tests/e2e/test_packaged_ui_a13_space_*.py → All checks passed!
```
