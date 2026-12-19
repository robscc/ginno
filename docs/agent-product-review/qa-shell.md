# Agent13 外壳 QA 复核（qa-shell）

> 范围：`feat/agent13-integration` 最终提交之后，对 P01 / P02 / P03 / P07 / P10 / P11 逐条对照
> 《Ginno-Agent-端到端测试用例.md》（v1.3）。只补「it_20 之后仍缺真实端到端 + 显示留证」的场景，
> 证据表（证据表-agent13-集成-68条.md）里已有充分证据的条目不重复。

## 1. 基线

| 项 | 值 |
|---|---|
| 被测提交 | `feat/agent13-integration` @ `d1a51de0adf6d9499c74c3325d32144294ce3f52`（2026-12-19 04:25 +0800，工作树干净） |
| QA 分支 / 工作树 | `test/agent13-qa-shell` @ `/Volumes/ext2/ginno-agent13-qa-shell`（从 d1a51de0 新建，独立 worktree） |
| 被测 bundle | 集成工作树 `packages/runtime/dist/ginno-runtime/`，`/api/health` → `build.fingerprint = cbc90c54`，`built_at 2026-12-18T20:00:59Z`，`runtime_stale=false`。原样拷贝到 QA 工作树（未重建）。`git diff --stat cbc90c54 d1a51de0` 只改 1 个 docs 文件 + 1 个 e2e 文件，`packages/runtime/src` 与 `apps/web/src` 零差异，故该 bundle 与最终提交源码等价 |
| it_20 | 仓库内（docs/、tests/、docs/agent-product-review/）无任何 `it_20` 记录；可查到的最近一轮复核是证据表 04d106de「42 通过 / 23 间接 / 2 仅前端 / 1 未执行」。本轮以该证据表为「已有证据」基线 |
| 平台 | macOS 24.6.0 arm64，Chromium（Playwright），隔离 HOME=GINNO_HOME=tmp，端口 `bind(0)` |
| 模型 | 假模型（`GINNO_FAKE_LLM=1` + 按消息路由的剧本）或本地 OpenAI 兼容替身网关（仅 P02-04，记录每个请求的 `model`）；无真实发送 |
| 新增文件 | `packages/runtime/tests/e2e/test_packaged_ui_a13_shell_nav.py`、`…_knowledge.py`、`…_scale.py` |
| 证据目录 | `packages/runtime/dist/qa-evidence/agent13-shell/`（dist 被 git 忽略；可用 `GINNO_QA_EVIDENCE_DIR` 改路径）。命名：`{用例ID}_{构建}_{视口}_{主题}_{语言}_{状态}[_{缩放}].png`，共 103 个文件（102 张截图 + `P11-03_perf.json`） |

## 2. 执行结果总表

`cd packages/runtime && uv run --group test --extra docs pytest tests/e2e/test_packaged_ui_a13_shell_*.py --basetemp=dist/qa-tmp/pytest -o timeout=1200`

| 用例 | 测试 | 功能 | 显示 | 结论 |
|---|---|---|---|---|
| P01-01 双入口与草稿 | 已有：test_packaged_ui_agent_identity（双视口往返） | 通过 | 通过（1280/390） | 不重复 |
| P01-02 分组与隐藏子树 | 已有：同上（仅桌面）；本轮 P11-03 缩减库补 100 组 + 尾组可达 | 通过 | 部分（中英/浅深/200% 未做） | 间接 |
| P01-03 搜索与远端 | 已有：同上（桌面） | 通过 | 部分 | 不重复 |
| **P01-04 九入口** | **新增** `test_p01_04_nine_entries_in_order_reachable_in_both_spaces[light/dark × zh-CN/en]` 4/4 通过 | 通过：个人、团队两空间 8 个入口顺序 / 文案 / 图标与 `shell.json` 一致且等高；逐个点开 URL 命中、只此一项选中、页面有内容；第 9 个入口（通知铃）有含未读数的可访问名称；版权与测试版标识保留 | 通过：1280×800 / 390×844 × 浅 / 深 × 中 / 英 × 100% / 200% 共 32 格，横向溢出 0px，200% 下最后一个入口可滚到视口内 | **通过（4/4）** |
| P01-05 首装与升级偏好 | 已有：test_packaged_ui_product_ux | 通过 | 部分 | 不重复 |
| P02-01 / 02-02 | 已有 | 通过 | 通过 | 不重复 |
| P02-03 目标失效 | 已有（仅逻辑） | 通过 | **缺 UI 留证** | 未补 |
| **P02-04 首页与模型覆盖** | **新增** `test_p02_04_home_lists_only_own_sessions_quick_task_and_model_override` | 通过：首页只列本人会话；快捷任务只预填可编辑、0 建会话；旧会话（显式 M2）发送 → 网关记录 `model=m2`；改角色默认为 M3 后新建 → `model=m3-xxx…`；chip 的 `title` 区分「下一个会话将使用 X 绑定的模型」与「切换本会话的模型」，80 字符模型名全文在 title、视觉省略 | **失败（缺陷 D1）**：应用语言 zh-CN 时首页快捷任务是英文 | **未通过** |
| P03-01 / 03-02 | 已有（桌面 + 窄屏只读态） | 通过 | 通过 | 不重复 |
| P03-03 / 03-04 / 03-05 | 已有（仅逻辑） | 通过 | **缺 UI 留证** | 未补（见 §5） |
| **P07-01 公共知识库** | **新增** `test_p07_01_public_knowledge_is_shared_consistent_and_excludes_private_dirs` 1/1 通过（原「未执行」） | 通过：dev 与 qa_r 两角色经 `obsidian_recall` 检索同一关键词，命中路径 / 标题 / vault_id / 索引 modified 一致；新增公共文档后再次检索可见；dev/research 私有记忆、本能目录、库外目录的同关键词诱饵 0 命中 | 通过：/kb 列出两篇文档及相对路径，无私有 / 本能字样；两空间入口 `知识库` + `lucide-book-open` 一致；角色设置页无页签 / 文案含「知识」；1280 与 390 溢出 0px | **通过（个人侧）；「获准团队检索」未覆盖** |
| P07-02 目录与撤销 | 已有（源码 + 打包 3 条） | 通过 | 部分 | 不重复 |
| **P10-01 键盘与窄屏** | **新增** `test_p10_01_keyboard_only_reaches_entries_focus_ring_and_esc_returns[zh-CN/en]` | 通过：仅用 Tab 到达「知识库」入口与通知铃，焦点环可见（outline/box-shadow），入口高度 ≥ 24px，Enter 打开；搜索弹窗 Esc 关闭；通知抽屉 Esc 收起；两视口两缩放均溢出 0px | **失败（D2 / D3）**：桌面 搜索弹窗 Esc 后焦点落到 `BODY`；窄屏 通知抽屉 Esc 收起后焦点落到「聊天」面板切换按钮 | **未通过（4 格 × 2 语言全中）** |
| P10-02 断线和空态 | 已有：test_packaged_ui_agents_directory | 通过 | 通过（桌面） | 不重复 |
| P11-01 / 11-02 升级与回退 | 已有：test_agent_p11_upgrade（源码级） | 通过 | 本轮补「恢复后」界面：留下 `._index.json.<hex>.tmp` 与 `.qa000.json.<hex>.tmp` 后重启，分页总数 10001 = 分组计数合计 10001，展开 100 行无重复 / 无空标题，无「保存成功」类提示，溢出 0px（截图 `P11-02_…_recovered.png`） | 通过（显示补齐） |
| **P11-03 性能与日志** | **新增** `test_p11_03_scale_100_agents_10k_sessions_and_p11_02_recovery`（全量）+ `…_display_100_agents_reduced_corpus`（100 角色 × 200 会话） | 见 §3：冷启动 5.02s、搜索 P95 0.116s、角色列表 P95 0.819s；**会话列表 60s 未返回**；**正文进了 logs** | 全量库侧栏 260.7s 才加载完；加载完后首 / 中 / 尾行标题与 API 同 ID 一致、第 100 个角色组（40 字名）可达、私有数据按角色请求数 0 | **未通过（D4 / D5）** |

`ruff check tests/e2e/test_packaged_ui_a13_shell*.py` → All checks passed!

汇总：新增 7 个测试，**4 通过 / 3 失败**（失败全部是产品缺陷，未跳过、未放宽标准）。

## 3. P11-03 实测数据（`P11-03_perf.json`，构建 cbc90c54）

| 指标 | 全量库（100 角色 / 10001 会话） | 缩减库（100 角色 / 200 会话） | 小库（4 角色 / 0 会话） |
|---|---|---|---|
| 冷启动（spawn → `/api/health`） | 5.02 s | — | — |
| `GET /api/agents` P95（n=20） | 0.819 s | — | — |
| `GET /api/sessions/search?q=…` P95（n=20） | 0.116 s | — | — |
| `GET /api/sessions?project_slug=default` | **> 60 s（客户端超时；独立实测 274 s）** | 0.27 s | P95 0.014 s |
| 侧栏分组计数加载到 10001 | **260.7 s**（重启后 290.9 s） | 3.09 s（整页） | — |
| 页面加载期间 `/api/` 请求 | 183 次，其中 `/api/sessions` 2 次 | 38 次 | — |
| 按角色逐条请求私有数据（`/api/agents/<id>/(memories|memory|instincts|skills)`）的角色数 | **0** | **0** | — |
| 遥测含用户正文标记 | **是**（`logs/sidecar.log`） | — | — |
| usage 账本含会话 ID | 是（`usage/requests-2026-12-19.jsonl`；按会话记账，非正文 / 路径，不计失败） | — | — |

两次运行（05:16 与 05:5x）的全量库数据落在不同 `--basetemp`，结论一致。

## 4. 缺陷清单（按严重度）

| # | 用例 | 现象 | 证据 | 根因（已读代码定位，未改） |
|---|---|---|---|---|
| D4 | P11-03（P1，但阻断 1 万会话可用性） | 100 角色 + 1 万会话时 `GET /api/sessions?project_slug=default` 单次 274 s；期间事件循环被占满，其它接口排队（页面内 `search`、`agents` 90 s 超时）；侧栏 260 s 才出现会话。200 会话时 0.27 s | `P11-03_perf.json`；独立脚本 `/tmp/a13probe/perf3.py` 实测 `list (274.0, 6380001)`；进程内计时 `_with_remote_peer_name` 500 行 12.6 s、其中 `_sync_copy_readonly` 500 行 13.1 s、`agents.identity.readonly_reason` 500 行 0.048 s | `api/sessions/crud.py:950` 对**每一行**调 `_sync_copy_readonly(_sid)` → `session_sync/authority.py:198` `_find_meta(session_id)` → `session_meta.py:224-230` 对整份索引做线性扫描 → O(n²)（1e8 次比较）。同一文件里 `readonly_reason` 的「一次索引读」注释只对读盘成立，查找仍是线性 |
| D5 | P11-03「遥测无正文」 | 用户消息原文写入 `logs/sidecar.log`：`INFO invoke session=… turn=… agent=dev imgs=0 text='请记住 PERFBODY-…'`、`INFO turn_start … text='…'` | 全量库 home 的 `logs/sidecar.log`（05:54:26 / 05:54:28 两行） | `api/stream/ws/invoke.py:217`（`"invoke session=%s … text=%r"`）与 `api/stream/stages/run.py:344`（`"turn_start … text=%r"`）把用户原文写进 INFO 日志 |
| D1 | P02-04 显示 | 应用语言 zh-CN、浏览器 `navigator.language=en-US` 时，首页快捷任务三张卡全是英文 | `P02-04_…_quick-language.png`；断言 `中文界面下快捷任务不是中文` | `apps/web/src/components/settings/agents/AgentHome.tsx:64` 用 `navigator.language.startsWith("zh")` 选语言，未用应用 locale（`i18n/provider.tsx` 的 `useLocaleCtx`） |
| D2 | P10-01「焦点回到触发项」 | 桌面 1280（100% / 200%）搜索弹窗（`role=dialog`）Esc 关闭后 `document.activeElement = BODY` | zh / en 各 2 格失败；调试输出 `FOCUS after ["BODY", …]` | `components/shell/SessionSearchModal.tsx:240-243` `closePlain` 只调 `onClose`；`AppShell.tsx:1127` `onClose={() => setSearchOpen(false)}` 不恢复焦点 |
| D3 | P10-01「焦点回到触发项」 | 窄屏 390（100% / 200%）通知铃 Enter 打开右侧抽屉（焦点进抽屉，合理），Esc 收起后焦点落到「聊天」面板切换按钮 | zh / en 各 2 格失败；调试输出 `["BUTTON", "聊天", false]` | `AppShell.tsx:754` 的 Esc 只关面板，不记触发项 |

观察项（不判失败，供产品确认）：
- 窄屏在**团队空间**点任一入口 → 整屏子页 →「返回工作区」固定回到**个人空间**（`/`），团队页签需重新点。P01-04 预期未要求返回保持空间，故未断言（测试里重新点页签继续）。
- `/api/agents` 100 角色时 P95 0.82 s（4 角色时 ≈0.01 s），随角色数线性增长；页面加载期间共 183 次 `/api/` 请求。
- 全量库加载期间页面重复发起 2 次 `/api/sessions`（每次都是全量 6.4 MB JSON）。

## 5. 未补 / 阻塞项

| 项 | 状态 | 说明 |
|---|---|---|
| P07-01「获准团队检索」 | 未覆盖 | 团队会话 / 成员工作台创建属 P08 / P09，本轮未建团队数据；个人侧两角色已证公共库一致且不扫私有目录 |
| P03-03 / 03-04 / 03-05、P02-03 显示留证 | 未补 | 证据表仍为「仅逻辑」；本轮优先级给了 P01-04 / P02-04 / P07-01 / P10-01 / P11 |
| P01-02 / 01-03 / 01-05 / 07-02 / 10-02 的中英 · 浅深 · 200% 矩阵 | 未补 | 现有证据只有部分视口 |
| P11-02「恢复中禁用重复保存 / 降级限制可见」 | 部分 | 只补了「恢复后无重复行 / 空白卡 / 成功提示」；「恢复中」瞬态与旧客户端降级提示未取显示证据（源码级用例已覆盖逻辑） |
| P11-03 虚拟行 | 不适用 / 待确认 | 侧栏未虚拟化（`SidebarSessionList.tsx:96` 展开后全量渲染 `rows.map`），全量库展开 100 行无遮挡；上千行单组的场景未测 |
| `it_20` 结果 | 无依据 | 仓库与文档中无该标识；本轮以证据表 04d106de 为已有证据基线 |

## 6. 复现

```bash
cd /Volumes/ext2/ginno-agent13-qa-shell/packages/runtime
# 需要集成同指纹 bundle：packages/runtime/dist/ginno-runtime/（/api/health fingerprint=cbc90c54）
.venv/bin/ruff check tests/e2e/test_packaged_ui_a13_shell*.py
# 用私有 basetemp：并行会话的 pytest 会轮转清理默认临时目录，曾把 1 万会话的库清掉一半
.venv/bin/python -m pytest tests/e2e/test_packaged_ui_a13_shell_nav.py tests/e2e/test_packaged_ui_a13_shell_knowledge.py \
  -q -p no:cacheprovider --basetemp=dist/qa-tmp/pytest-nav -o timeout=900            # ~6 min：4 passed, 3 failed
.venv/bin/python -m pytest tests/e2e/test_packaged_ui_a13_shell_scale.py -k reduced \
  -q -p no:cacheprovider --basetemp=dist/qa-tmp/pytest-reduced                          # ~40 s：1 passed
.venv/bin/python -m pytest tests/e2e/test_packaged_ui_a13_shell_scale.py -k 10k \
  -q -p no:cacheprovider --basetemp=dist/qa-tmp/pytest-full -o timeout=1200            # ~11.5 min：1 failed（D4 / D5）
```

D4 单点复现（不需要浏览器）：对 1 万行 `_index.json` 的库起 sidecar，`time curl 'http://127.0.0.1:<port>/api/sessions?project_slug=default'` → ≈274 s；`/api/sessions/page?limit=1` 与 `/api/sessions/search` 均在 0.2 s 内返回。

## 7. 过程备注

- 04:27 探测 bundle 指纹时执行过一次 `pkill -f "dist/ginno-runtime/ginno-runtime"`，该模式会匹配**所有**工作树的 sidecar；当时 `qa-space` / `qa-config` 两个并行 QA 工作树正在跑打包用例，可能被误杀过一轮。之后只用 pytest 夹具按 PID 停进程。
- 没有修改集成工作树、没有重建其产物；QA 工作树的 `dist/ginno-runtime/` 是集成产物的原样拷贝（`cp -R`）。

## 8. 复验（2026-12-19，`fix/agent13-shellui` @ 302b9352 之上）

分支 `fix/agent13-shellui`，工作树 `/Volumes/ext2/ginno-agent13-fix-shellui`，被测 bundle 为本分支重建
（`make runtime`，`build-info.json` → `fingerprint 302b9352-dirty`）。证据截图在
`packages/runtime/dist/qa-evidence/{red,green,final2}/`（dist 被 git 忽略），文件名构建段 `302b9352-fix`。

| 项 | 修复前（基线 bundle cbc90c54） | 修复后 |
|---|---|---|
| D1 快捷任务语言（P02-04） | 失败：zh-CN 下三张卡全英文 | 通过：`AgentHome` 改读应用 locale（`useLocaleCtx`），浏览器 en-US 不再影响 |
| D2 搜索弹窗 Esc 后焦点（P10-01 桌面 4 格） | 失败：焦点落到 `BODY` | 通过：`SessionSearchModal` 记触发项，直接关闭且触发项仍可见时回焦点；选中结果跳转不回 |
| D3 窄屏通知抽屉 Esc 后焦点（P10-01 窄屏 4 格） | 失败：焦点落到「聊天」切换按钮 | 通过：窄屏右栏记「打开前的面板 + 触发项」，Esc 回原面板并把焦点还给铃铛 |
| P02-03 目标失效 | 无 UI 留证；归档角色建会话 409 时横幅只显示 `HTTP 409` | 通过（功能 + 显示）：横幅给出失效原因与重新选择指引（中英），草稿保留，创建 0 / 模型 0，不回退默认人；重新选择后可建 |
| P03-03 冲突执行路径 | 仅逻辑 | 通过：页面旁观时原角色只读标识与草稿不动、无其它角色头像 / 空白回答 / 残留加载；旧 WS 目标与运行中 steer 冲突均 `SESSION_AGENT_LOCKED`、历史 0 写入；补齐 `stream.session_agent_locked / session_agent_unbound / agent_unavailable` 中英文案（此前前端无对应文案） |
| P03-04 运行中复制 | 仅逻辑 | 通过：工具等待期间复制 → 新 sid、同 agent_id、同组、仅 2 个完整回合、无工具卡；提示注明排除未完成回合（REST 新增 `partial`）；原会话独自完成第 3 轮 |
| P03-05 独立另开 | 仅逻辑 | 通过（修复 1 个新缺陷）：从另一人名下新建不带原文本 / 附件 / 挂载，返回后完整恢复。**根因**：草稿槽切换 effect 只盯 `session.id`，首页内换人不触发；且待上传附件 `pendingDocsRef` 不随槽隔离。**修复**：effect 依赖加 `draftSlot`、待上传附件随槽存取；首页「问 X」chip 不再切槽（只换目标人，保持 P01-01 手选身份往返契约） |
| P07-01 获准团队检索 | 未覆盖 | 通过（功能）：团队 成员 与个人角色检索同一关键词，路径 / 标题 / source_id / matched_terms 逐字一致，新增公共文档对团队可见，私有与本能诱饵 0 命中。显示：1280 成员工作台工具卡可读出来源标题；390 团队页可读、溢出 0 |

命令与结果（`cd packages/runtime`）：

```bash
# 修复前（基线 bundle）：3 failed —— P10-01[zh-CN] / P10-01[en] / P02-04
.venv/bin/python -m pytest tests/e2e/test_packaged_ui_a13_shell_nav.py -k "p10_01 or p02_04" ...
# 修复后（本分支 bundle）：37 passed
.venv/bin/python -m pytest tests/e2e/test_packaged_ui_a13_shell_nav.py \
  tests/e2e/test_packaged_ui_a13_shell_identity.py tests/e2e/test_packaged_ui_a13_shell_knowledge.py \
  tests/e2e/test_packaged_ui_agent_identity.py tests/e2e/test_packaged_ui_agent_memory.py \
  tests/e2e/test_packaged_ui_agents_directory.py -q -p no:cacheprovider \
  --basetemp=dist/qa-tmp/pytest-final2 -o timeout=1200        # 12m43s
```

新增测试：`tests/e2e/test_packaged_ui_a13_shell_identity.py`（P02-03 / P03-03 / P03-04 / P03-05，4 个）、
`…_knowledge.py::test_p07_01_team_member_retrieves_the_same_public_knowledge_as_personal`、
`apps/web/src/components/settings/agents/AgentHome.quickLang.test.tsx`（旧实现红、新实现绿）。

仍未覆盖（本轮未动）：D4 / D5（P11-03 性能与日志正文）、P07-01 窄屏成员工作台转录（窄屏无直达入口）、
P03-03 的拒绝文案在页面上的显示（冲突只能由旧客户端发起，页面是旁观方，文案在 error 帧）。

## 9. 汇总验证（2026-12-19，`test/agent13-shell-verified` @ `9bb09bf0`）

三条修复分支在 `302b9352` 上逐支合并（logprivacy → scale → shellui，零冲突），独立重建 runtime。
本节是 **21 个产品 ID 的当前权威状态**；§2 / §4 保留为修复前基线，§8 是 shellui 分支单独复验。

| 项 | 值 |
|---|---|
| 汇总分支 | `test/agent13-shell-verified` @ `9bb09bf0`（工作树 `/Volumes/ext2/ginno-agent13-shell-verified`，从 `302b9352` 新建） |
| 合入提交 | logprivacy `bfd6414a` + `a2dda962`；scale `46be836d`；shellui `d8628b62`；合并提交 `f2e8b07f`（scale）、`9bb09bf0`（shellui） |
| 被测 bundle | 本工作树 `make runtime` 重建，`build-info.json` → `fingerprint 9bb09bf0`（非 dirty），`built_at 2026-12-19T00:02:34Z` |
| 平台 / 隔离 | macOS 24.6.0 arm64，Chromium（Playwright）；HOME=GINNO_HOME=tmp，端口 `bind(0)`；私有 `--basetemp=dist/qa-tmp/*`；未触碰其它工作树的 sidecar（按 PID 停） |
| 证据目录 | `packages/runtime/dist/qa-evidence/shell-verified/`（dist 被 git 忽略）：105 张截图（文件名含 `9bb09bf0`）+ `P11-03_perf.json` + 4 份 JUnit + `pytest-shell.log` |
| JUnit | `junit-shell.xml`（15 用例，0 失败 / 0 错误 / 0 跳过，683.75s）；`junit-scale-rerun.xml`（加硬门槛后复跑 2 用例，78.56s）；`junit-existing.xml`（55，183.7s）；`junit-existing2.xml`（23，154.5s） |

### 9.1 21 个产品 ID 逐项状态

功能 / 显示均指**本指纹 bundle 上的实际运行**。「不重复」= 既有打包用例本轮重跑仍绿（见「测试」列）。

| ID | 产品项 | 测试 | 功能 | 显示 | 缺口 | 证据 |
|---|---|---|---|---|---|---|
| P01-01 | 双入口与草稿 | test_packaged_ui_agent_identity（13/13 重跑通过） | 通过 | 通过（1280/390 往返） | 中英·浅深·200% 矩阵未做 | `junit-existing.xml` |
| P01-02 | 分组与隐藏子树 | 同上 + `_scale.py` 全量库（100 组 + 尾组 qa099 40 字名可达） | 通过 | 通过：全量库展开 qa000 组 100 行，首/中/尾行标题与 API 同 ID 一致；`P11-03_9bb09bf0_*_full-row-{000,050,099}.png`、`…_full-tail-group.png` | 矩阵未做；上千行单组未测（侧栏未虚拟化） | `junit-shell.xml`、截图 |
| P01-03 | 搜索与远端 | test_packaged_ui_agent_identity（重跑） | 通过；全量库搜索 P95 0.112–0.138s（n=20） | 部分 | 矩阵未做 | `junit-existing.xml`、`P11-03_perf.json` |
| P01-04 | 九入口 | `test_p01_04_nine_entries…[light/dark × zh-CN/en]` 4/4 | 通过 | 通过：1280×800 / 390×844 × 浅/深 × 中/英 × 100%/200% 共 32 格溢出 0px；64 张截图 | — | `junit-shell.xml`、`P01-04_9bb09bf0_*.png`（64） |
| P01-05 | 首装与升级偏好 | test_packaged_ui_product_ux（重跑通过） | 通过 | 部分 | 矩阵未做 | `junit-existing2.xml` |
| P02-01 | 目标优先级 | test_packaged_ui_agent_identity + vitest draftTarget | 通过 | 通过 | 不重复 | `junit-existing.xml`、vitest 2759/2759 |
| P02-02 | 双击与首条重试 | test_session_agent_identity + test_packaged_ui_agent_identity | 通过 | 通过 | 不重复 | `junit-existing.xml` |
| P02-03 | 目标失效 | `test_p02_03_archived_draft_target…` | 通过：归档角色建会话 0 次、模型 0 次，草稿保留，重新选择后可建 | 通过：横幅给出失效原因与重新选择指引（中英）；`P02-03_9bb09bf0_*.png` | — | `junit-shell.xml` |
| P02-04 | 首页与模型覆盖 | `test_p02_04_home_lists_only_own_sessions…`（D1 已修） | 通过：网关记录 `model=m2` / `m3-…` | 通过：zh-CN 下快捷任务为中文（D1 修复后）；`P02-04_9bb09bf0_*.png`（5） | — | `junit-shell.xml`、`AgentHome.quickLang.test.tsx` 2/2 |
| P03-01 | 个人会话固定身份 | test_packaged_ui_agent_identity 等（重跑） | 通过 | 通过 | 不重复 | `junit-existing.xml` |
| P03-02 | 旧客户端改绑 | test_sessions_api / test_goal_continuation / test_packaged_ui_agent_identity | 通过 | 通过 | 不重复 | `junit-existing.xml` |
| P03-03 | 冲突执行路径 | `test_p03_03_conflicting_legacy_target…` | 通过：旧 WS 目标与运行中 steer 均 `SESSION_AGENT_LOCKED`、历史 0 写入；旁观页面无其它角色头像/空白回答 | 通过（只读标识与草稿不动）；`P03-03_9bb09bf0_*.png`（2） | 拒绝文案在页面上的显示未取（冲突由旧客户端发起，文案在 error 帧） | `junit-shell.xml` |
| P03-04 | 运行中复制 | `test_p03_04_fork_while_tool_pending…` | 通过：新 sid、同 agent_id、仅 2 个完整回合、无工具卡；原会话独自完成第 3 轮 | 通过；`P03-04_9bb09bf0_*.png`（2） | — | `junit-shell.xml` |
| P03-05 | 独立另开 | `test_p03_05_new_under_other_agent…` | 通过：不带原文本/附件/挂载，返回后完整恢复 | 通过；`P03-05_9bb09bf0_*.png`（2） | — | `junit-shell.xml` |
| P07-01 | 公共知识库 | `test_p07_01_public_knowledge…` + `…_team_member_retrieves…` 2/2 | 通过：个人两角色 + 团队成员检索结果逐字一致；私有/本能诱饵 0 命中 | 通过：/kb 列表无私有字样；1280 成员工作台工具卡可读来源标题；`P07-01_9bb09bf0_*.png`（5） | 窄屏成员工作台转录（窄屏无直达入口） | `junit-shell.xml` |
| P07-02 | 目录与撤销 | test_session_agent_identity（重跑） | 通过 | 部分 | 不重复 | `junit-existing.xml` |
| P10-01 | 键盘与窄屏 | `test_p10_01_keyboard_only…[zh-CN/en]` 2/2（D2/D3 已修） | 通过：仅 Tab 可达，焦点环可见，Enter 打开，Esc 关闭 | 通过：搜索弹窗 / 窄屏通知 Esc 后焦点回触发项（zh/en × 1280/390 × 100%/200% 全 8 格）；16 张截图 | — | `junit-shell.xml`、`P10-01_9bb09bf0_*.png` |
| P10-02 | 断线和空态 | test_packaged_ui_agents_directory（重跑） | 通过 | 通过（桌面） | 矩阵未做 | `junit-existing.xml` |
| P11-01 | 升级两次 | test_agent_p11_upgrade 3/3（源码级，重跑） | 通过 | 无 UI 断言 | 仍为源码级 | `junit-existing.xml` |
| P11-02 | 中断恢复与回退 | `_scale.py` 全量库阶段 3 | 通过：留半写 tmp 后重启，分页总数 10001 = 分组计数合计 10001，展开 100 行无重复/无空标题，无「保存成功」提示 | 通过：`P11-02_9bb09bf0_1280x800_light_zh-CN_recovered.png` | 「恢复中」瞬态与旧客户端降级提示未取显示证据 | `junit-shell.xml` |
| P11-03 | 性能与日志 | `_scale.py` 全量 + 缩减 2/2（D4/D5 已修，本轮加硬门槛） | **通过**：见 §9.2 | 通过：全量库侧栏 0.01s 加载完，首/中/尾行对应，私有数据按角色请求数 0 | `/api/agents` 100 角色 P95 0.74s（随角色数线性）；页面加载 35 次 `/api/` | `junit-shell.xml`、`junit-scale-rerun.xml`、`P11-03_perf.json` |

汇总：21 个 ID 中 **21 个功能通过**；显示 15 个本轮有本指纹留证（含截图）、6 个沿用既有用例（部分矩阵未做）；**0 个未通过**。§4 的 D1–D5 全部关闭。

### 9.2 P11-03 实测（`P11-03_perf.json`，构建 9bb09bf0；两轮一致）

| 指标 | 修复前（cbc90c54，§3） | 修复后（9bb09bf0） | 门槛 |
|---|---|---|---|
| 冷启动 | 5.02 s | 4.19 s / 3.78 s | — |
| `GET /api/sessions?project_slug=default`（10001 会话） | **274 s**（客户端 60s 超时） | **0.22 s / 0.18 s** | 5 s（硬断言，`LIST_BUDGET_S`） |
| 侧栏分组计数加载到 10001 | **260.7 s** | **0.01 s**（页面 load 1.78s） | 30 s（硬断言，`SIDEBAR_BUDGET_S`） |
| `GET /api/agents` P95（100 角色） | 0.819 s | 0.735 s / 0.744 s | 观察 |
| `GET /api/sessions/search` P95 | 0.116 s | 0.138 s / 0.112 s | — |
| 页面加载期间 `/api/` 请求 | 183 次 | 35 次 | — |
| 小库列表 P95 | 0.014 s | 0.0115–0.0132 s | — |
| `logs/sidecar.log` 含正文标记 | **是**（`text='请记住 PERFBODY-…'`） | **否**：`invoke … text_len=23`、`turn_start … text_len=23`，`PERFBODY` 命中 0（4 个 home 全查） | 0 命中 |
| usage 账本含会话 ID | 是 | 是（按会话记账，非正文/路径；不计失败） | 观察 |

源码级回归：`tests/api/test_session_list_scale.py`（7 条，`find_meta` 调用 0 次、列表行与单条接口逐字段等价）、
`tests/e2e/test_log_privacy.py`（打包 sidecar，7 条）。

### 9.3 本轮修复（汇总分支自身）

| # | 现象 | 根因 | 修复 | 验证 |
|---|---|---|---|---|
| T1 | `P11-03_perf.json` 只剩缩减库数据，全量库实测被抹掉 | `_perf_json` 整文件覆盖，全量用例先跑、缩减库后跑 | 按顶层键合并写入 | 复跑后 `full` / `reduced` 并存（§9.2 两列数字均取自该文件） |
| T2 | 列表接口 O(n²) 若回归，全量用例只在 >60s 处失败；10s 级退化静默通过 | 用例只「记录不判」 | `LIST_BUDGET_S=5` / `SIDEBAR_BUDGET_S=30` 硬断言，超预算计入 problems | 修复前 274s / 260s 必红；修复后 0.18s / 0.01s 绿 |

### 9.4 复现

```bash
cd /Volumes/ext2/ginno-agent13-shell-verified && make runtime          # fingerprint 9bb09bf0
cd packages/runtime
GINNO_QA_EVIDENCE_DIR=$PWD/dist/qa-evidence/shell-verified GINNO_QA_BUILD=9bb09bf0 \
.venv/bin/python -m pytest tests/e2e/test_packaged_ui_a13_shell_*.py -q -p no:cacheprovider \
  --basetemp=dist/qa-tmp/pytest-shell -o junit_family=xunit1 --junitxml=dist/qa-evidence/shell-verified/junit-shell.xml -o timeout=1200
#  15 passed, 11m23s（scale 全量用例 ~61s；p01_04 四格各 ~100–144s）
.venv/bin/ruff check src tests                                            # All checks passed!
cd ../../apps/web && pnpm exec tsc --noEmit && pnpm exec vitest run           # 186 files / 2759 tests passed
```
