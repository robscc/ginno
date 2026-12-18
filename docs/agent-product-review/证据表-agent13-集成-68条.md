# Agent13 集成 · 68 条端到端用例证据表（最终集成复核）

## 2026-12-19 复验更新 · P09-03

修复提交 `a1e4d71e`。原执行器曾把成员默认会话当成话题执行会话，导致回复进入团队主流。修复后执行和回执共用同一目标会话，按历史接口的 `blocks` 与 `teamReply` 验证正文、署名、投递与会话 ID。

集成工作树重建的 PyInstaller 包（提交前指纹 `d1bb7a2d-dirty`）在隔离环境复跑 `test_packaged_ui_a13_space_*.py`，JUnit 记录 20 通过、0 失败、0 错误、0 跳过，用时 170.568 秒。回执 `delivered`，目标话题 1 条，主流与另一个话题均为 0 条。重放两帧后仍为 1 张卡片。原失败记录保留供追溯。20 是自动化测试数，不能据此推断所有关联需求的显示矩阵均通过。

本地复查路径位于集成树 `packages/runtime/dist/qa-space-recheck.xml` 和 `packages/runtime/dist/a13-space-evidence/P09-03/reply-in-named-topic.json`，不随 Git 提交。其余范围仍按各组逐项报告核验。

## 首轮记录（修复前）

集成代码 SHA：**f2e4b607**（= 被测 bundle 的 build-info 指纹；本表所在提交只改文档不改代码，最终集成 SHA 以分支 HEAD 为准，代码树与 f2e4b607 一致）。七分支 `feat/agent13-{session,settings,skills,memory,instinct,tasks,team}` HEAD 均为祖先，见提交记录）；被测系统 = 集成 worktree 自建的打包 runtime（`make runtime`，build-info 指纹 f2e4b607：PyInstaller bundle + 内嵌 web 构建）+ Playwright Chromium，隔离 GINNO_HOME / 空闲端口 / 可记录的假模型。

## 口径（先读这个）

- **通过（n）**：测试函数体内带该用例编号标签，在集成树上实跑通过（n = 通过数 / 对应测试数）。「打包 UI」= 真浏览器对打包产物的 DOM / 可访问性 / 请求断言。**没有做**用例文档要求的「1280×800 + 390×844 双视口、中英、浅深色、200% 缩放、按 ID 命名截图」的完整显示留证——这些用例的结论是「自动化通过」，**不等于**按《端到端测试用例》显示验收口径的正式通过。
- **间接覆盖**：只有段落/模块级标签（非逐条），该模块自动化全绿，**不能算逐条通过**。
- **仅前端单测 / 未执行**：集成树 runtime 侧没有任何测试对该条做出断言。
- **失败 / 阻塞**：本轮为 0（首轮技能面板 xfail(strict) 已随分支修复合入转为真通过；见提交 f2e4b607）。

数据来源：`pytest --junitxml` 两段——非打包 552 passed（`/tmp/junit-nonpackaged.xml` 集合）+ 打包 UI 79 passed（`/tmp/junit-packaged.xml` 集合），以及全量 `tests/unit tests/api` 6162 passed / 1 skipped；`vitest run` 185 文件 2750 用例全绿；`tsc --noEmit` / `next lint` / `ruff check` 全绿。

## 逐条证据

| 用例 | 场景 | 阶段·级别 | 对应自动化测试（runtime pytest；vitest 另注） | 通过数 | 显示证据 | 结论 |
|---|---|---|---|---|---|---|
| P01-01 | 双入口与草稿 | A·P0 | 4 个 · test_packaged_ui_agent_identity.py | 4/4 | 打包 UI 浏览器断言通过（视口见用例；未做 1280/390 双视口·中英·浅深·200%·按 ID 截图留证） | 通过（4） |
| P01-02 | 分组与隐藏子树 | A·P0 | e2e/test_packaged_ui_agent_identity.py（模块全绿 13/13）；vitest: draftTarget.test.ts（vitest 全量通过） | 文件级 | 打包 UI 浏览器断言通过（同上，未做完整显示留证） | 间接覆盖（段落/模块级标签，非逐条） |
| P01-03 | 搜索与远端 | A·P1 | 2 个 · test_packaged_ui_agent_identity.py | 2/2 | 打包 UI 浏览器断言通过（视口见用例；未做 1280/390 双视口·中英·浅深·200%·按 ID 截图留证） | 通过（2） |
| P01-04 | 旧菜单与通知 | A·P1 | 1 个 · test_packaged_ui_agent_identity.py | 1/1 | 打包 UI 浏览器断言通过（视口见用例；未做 1280/390 双视口·中英·浅深·200%·按 ID 截图留证） | 通过（1） |
| P01-05 | 首装与升级偏好 | A·P1 | 1 个 · test_packaged_ui_product_ux.py；vitest: sidebarViewPrefs.test.ts（vitest 全量通过） | 1/1 | 打包 UI 浏览器断言通过（视口见用例；未做 1280/390 双视口·中英·浅深·200%·按 ID 截图留证） | 通过（1） |
| P02-01 | 目标优先级 | A·P0 | 1 个 · test_packaged_ui_agent_identity.py；vitest: draftTarget.test.ts（vitest 全量通过） | 1/1 | 打包 UI 浏览器断言通过（视口见用例；未做 1280/390 双视口·中英·浅深·200%·按 ID 截图留证） | 通过（1） |
| P02-02 | 双击与首条重试 | A·P0 | 4 个 · test_session_agent_identity.py, test_packaged_ui_agent_identity.py | 4/4 | 打包 UI 浏览器断言通过（视口见用例；未做 1280/390 双视口·中英·浅深·200%·按 ID 截图留证） | 通过（4） |
| P02-03 | 目标失效 | A·P0 | 1 个 · test_memory_capture.py | 1/1 | 仅逻辑/静态渲染 | 通过（1） |
| P02-04 | 首页与模型覆盖 | B·P1 | 无 runtime 测试对应；vitest: AgentHome.test.tsx, AgentHome.wiring.test.tsx（vitest 全量通过） | 0/0 | 无 | 仅前端单测 |
| P03-01 | 个人会话固定身份 | A·P0 | 4 个 · test_commands_mentions.py, test_packaged_ui_agent_identity.py, test_packaged_ui_remote_session.py, test_packaged_ui_stream_display.py；vitest: agentIdentityContract.test.ts, useComposerSend.test.ts, AgentChips.test.tsx, remoteSessionWiring.test.ts（vitest 全量通过） | 4/4 | 打包 UI 浏览器断言通过（视口见用例；未做 1280/390 双视口·中英·浅深·200%·按 ID 截图留证） | 通过（4） |
| P03-02 | 旧客户端改绑 | A·P0 | 4 个 · test_sessions_api.py, test_goal_continuation.py, test_packaged_ui_agent_identity.py | 4/4 | 打包 UI 浏览器断言通过（视口见用例；未做 1280/390 双视口·中英·浅深·200%·按 ID 截图留证） | 通过（4） |
| P03-03 | 冲突执行路径 | A·P0 | 6 个 · test_session_agent_identity.py, test_agent_routing.py, test_world_state_e2e.py | 6/6 | 仅逻辑/静态渲染 | 通过（6） |
| P03-04 | 运行中复制 | B·P0 | 1 个 · test_session_agent_identity.py | 1/1 | 仅逻辑/静态渲染 | 通过（1） |
| P03-05 | 独立另开 | A·P0 | 1 个 · test_session_agent_identity.py | 1/1 | 仅逻辑/静态渲染 | 通过（1） |
| P04-01 | 新建与持久化 | A·P0 | 1 个 · test_agents_registry.py | 1/1 | 仅逻辑/静态渲染 | 通过（1） |
| P04-02 | 默认与排序 | A·P1 | 3 个 · test_session_agent_identity.py, test_agents_directory.py；vitest: agentDirectory.test.ts（vitest 全量通过） | 3/3 | 仅逻辑/静态渲染 | 通过（3） |
| P04-03 | 复制身份边界 | B·P0 | 2 个 · test_packaged_ui_agents_directory.py, test_agents_directory.py；vitest: agentDirectory.test.ts（vitest 全量通过） | 2/2 | 打包 UI 浏览器断言通过（视口见用例；未做 1280/390 双视口·中英·浅深·200%·按 ID 截图留证） | 通过（2） |
| P04-04 | 模板和描述建角 | B·P1 | 2 个 · test_packaged_ui_agents_directory.py, test_agents_directory.py；vitest: agentDirectory.test.ts（vitest 全量通过） | 2/2 | 打包 UI 浏览器断言通过（视口见用例；未做 1280/390 双视口·中英·浅深·200%·按 ID 截图留证） | 通过（2） |
| P04-05 | 归档保护与恢复 | A·P0 | 2 个 · test_agents_directory.py | 2/2 | 仅逻辑/静态渲染 | 通过（2） |
| P04-06 | 表单冲突 | A·P1 | 2 个 · test_packaged_ui_agents_directory.py, test_agents_directory.py | 2/2 | 打包 UI 浏览器断言通过（视口见用例；未做 1280/390 双视口·中英·浅深·200%·按 ID 截图留证） | 通过（2） |
| P05-01 | 技能三种模式 | A·P0 | 1 个 · test_agent_skill_policy.py | 1/1 | 仅逻辑/静态渲染 | 通过（1） |
| P05-02 | 禁用后全入口校验 | A·P0 | 2 个 · test_agent_skill_policy.py | 2/2 | 仅逻辑/静态渲染 | 通过（2） |
| P05-03 | 同名来源消失 | A·P0 | 1 个 · test_agent_skill_policy.py | 1/1 | 仅逻辑/静态渲染 | 通过（1） |
| P05-04 | 会话收紧与工具依赖 | A·P0 | e2e/test_agent_skill_policy_e2e.py, unit/test_skill_tools.py（模块全绿 34/34） | 文件级 | 无 UI 断言 | 间接覆盖（段落/模块级标签，非逐条） |
| P05-05 | 专属技能发布 | B·P1 | api/test_agent_skills_api.py（模块全绿 16/16） | 文件级 | 无 UI 断言 | 间接覆盖（段落/模块级标签，非逐条） |
| P06-01 | 同项目私有召回 | A·P0 | unit/test_memory_scope_isolation.py, e2e/test_memory_capture.py, e2e/test_packaged_ui_agent_memory.py（模块全绿 35/35） | 文件级 | 打包 UI 浏览器断言通过（同上，未做完整显示留证） | 间接覆盖（段落/模块级标签，非逐条） |
| P06-02 | 全局分享与删除 | A·P0 | api/test_agent_memory_api.py, unit/test_memory_tools.py（模块全绿 15/15） | 文件级 | 无 UI 断言 | 间接覆盖（段落/模块级标签，非逐条） |
| P06-03 | 记忆模式切换 | A·P0 | e2e/test_memory_capture.py, unit/test_memory_scope_isolation.py, api/test_agent_memory_api.py（模块全绿 42/42） | 文件级 | 无 UI 断言 | 间接覆盖（段落/模块级标签，非逐条） |
| P06-04 | 审核与并发删除 | B·P0 | unit/test_memory_draft.py, api/test_agent_memory_api.py, e2e/test_packaged_ui_team_memory.py（模块全绿 18/18） | 文件级 | 打包 UI 浏览器断言通过（同上，未做完整显示留证） | 间接覆盖（段落/模块级标签，非逐条） |
| P06-05 | 固定与预算 | B·P1 | unit/test_memory_pool.py, unit/test_memory_tools.py（模块全绿 16/16） | 文件级 | 无 UI 断言 | 间接覆盖（段落/模块级标签，非逐条） |
| P07-01 | 公共知识库 | A·P0 | 无 runtime 测试对应 | 0/0 | 无 | 未执行（集成树无断言） |
| P07-02 | 目录与撤销 | A·P0 | 1 个 · test_session_agent_identity.py | 1/1 | 仅逻辑/静态渲染 | 通过（1） |
| P08-01 | 团队引用与移除 | A·P0 | api/test_team_topics.py（模块全绿 15/15） | 文件级 | 无 UI 断言 | 间接覆盖（段落/模块级标签，非逐条） |
| P08-02 | 同身份多实例 | C·P0 | 1 个 · test_team_topics.py；vitest: teamTopicHelpers.test.ts, commandMenu.test.ts（vitest 全量通过） | 1/1 | 仅逻辑/静态渲染 | 通过（1） |
| P08-03 | 两群隐私边界 | C·P0 | 2 个 · test_team_topics.py, test_packaged_ui_team_topics.py；vitest: TeamShell.topics.test.tsx, teamTopicHelpers.test.ts（vitest 全量通过） | 2/2 | 打包 UI 浏览器断言通过（视口见用例；未做 1280/390 双视口·中英·浅深·200%·按 ID 截图留证） | 通过（2） |
| P09-01 | 点名与转发 | C·P0 | 1 个 · test_team_topics.py | 1/1 | 仅逻辑/静态渲染 | 通过（1） |
| P09-02 | 主持与自由讨论 | C·P1 | 2 个 · test_team_topics.py；vitest: teamTopicHelpers.test.ts（vitest 全量通过） | 2/2 | 仅逻辑/静态渲染 | 通过（2） |
| P09-03 | 断线与去重 | C·P0 | 3 个 · test_team_p0.py, test_team_topics.py | 3/3 | 仅逻辑/静态渲染 | 通过（3） |
| P09-04 | 多人部分失败 | C·P0 | 1 个 · test_team_topics.py；vitest: teamTopicHelpers.test.ts（vitest 全量通过） | 1/1 | 仅逻辑/静态渲染 | 通过（1） |
| P09-05 | 停止与迟到结果 | C·P0 | 1 个 · test_team_topics.py | 1/1 | 仅逻辑/静态渲染 | 通过（1） |
| P10-01 | 键盘与窄屏 | A·P1 | 2 个 · test_packaged_ui_agent_skills.py, test_packaged_ui_agents_directory.py | 2/2 | 打包 UI 浏览器断言通过（视口见用例；未做 1280/390 双视口·中英·浅深·200%·按 ID 截图留证） | 通过（2） |
| P10-02 | 断线和空态 | A·P1 | 1 个 · test_packaged_ui_agents_directory.py | 1/1 | 打包 UI 浏览器断言通过（视口见用例；未做 1280/390 双视口·中英·浅深·200%·按 ID 截图留证） | 通过（1） |
| P11-01 | 升级两次 | A·P0 | e2e/test_agent_p11_upgrade.py（模块全绿 3/3） | 文件级 | 无 UI 断言 | 间接覆盖（段落/模块级标签，非逐条） |
| P11-02 | 中断恢复与回退 | A·P0 | e2e/test_agent_p11_upgrade.py（模块全绿 3/3） | 文件级 | 无 UI 断言 | 间接覆盖（段落/模块级标签，非逐条） |
| P11-03 | 性能与日志 | A·P1 | e2e/test_agent_p11_upgrade.py（模块全绿 3/3） | 文件级 | 无 UI 断言 | 间接覆盖（段落/模块级标签，非逐条） |
| P12-01 | 同项目本能隔离 | A·P0 | unit/test_instincts_isolation.py, e2e/test_packaged_ui_instincts.py（模块全绿 23/23） | 文件级 | 打包 UI 浏览器断言通过（同上，未做完整显示留证） | 间接覆盖（段落/模块级标签，非逐条） |
| P12-02 | 学习和应用独立 | A·P0 | unit/test_instincts_isolation.py（模块全绿 20/20） | 文件级 | 无 UI 断言 | 间接覆盖（段落/模块级标签，非逐条） |
| P12-03 | 手动编辑和停用 | A·P0 | unit/test_instincts_p0.py, unit/test_instincts_closeout.py（模块全绿 14/14） | 文件级 | 无 UI 断言 | 间接覆盖（段落/模块级标签，非逐条） |
| P12-04 | 本能管理入口 | A·P0 | 无 runtime 测试对应；vitest: instinctsHref.test.ts（vitest 全量通过） | 0/0 | 无 | 仅前端单测 |
| P12-05 | 观察与冲突 | A·P0 | unit/test_instincts_p0.py, unit/test_instincts_l2.py（模块全绿 22/22） | 文件级 | 无 UI 断言 | 间接覆盖（段落/模块级标签，非逐条） |
| P12-06 | 演化和导出 | B·P0 | 3 个 · test_packaged_ui_instincts.py, test_instincts_evolve.py；vitest: instincts.test.ts（vitest 全量通过） | 3/3 | 打包 UI 浏览器断言通过（视口见用例；未做 1280/390 双视口·中英·浅深·200%·按 ID 截图留证） | 通过（3） |
| P12-07 | 旧库迁移 | A·P0 | 4 个 · test_agent_p11_upgrade.py, test_packaged_ui_instincts.py, test_instincts_isolation.py；vitest: instincts.test.ts（vitest 全量通过） | 4/4 | 打包 UI 浏览器断言通过（视口见用例；未做 1280/390 双视口·中英·浅深·200%·按 ID 截图留证） | 通过（4） |
| P12-08 | 关闭与归档 | A·P0 | unit/test_instincts_isolation.py, unit/test_instincts_closeout.py（模块全绿 27/27） | 文件级 | 无 UI 断言 | 间接覆盖（段落/模块级标签，非逐条） |
| P13-01 | 公共任务主路径 | A·P0 | 2 个 · test_packaged_ui_task_origin_tags.py, test_task_origin.py | 2/2 | 打包 UI 浏览器断言通过（视口见用例；未做 1280/390 双视口·中英·浅深·200%·按 ID 截图留证） | 通过（2） |
| P13-02 | 标签筛选与计数 | A·P0 | 1 个 · test_packaged_ui_task_origin_tags.py；vitest: taskCenter.test.ts（vitest 全量通过） | 1/1 | 打包 UI 浏览器断言通过（视口见用例；未做 1280/390 双视口·中英·浅深·200%·按 ID 截图留证） | 通过（1） |
| P13-03 | 来源分类 | A·P0 | 2 个 · test_task_origin.py；vitest: taskCenter.test.ts（vitest 全量通过） | 2/2 | 仅逻辑/静态渲染 | 通过（2） |
| P13-04 | 重名与身份保留 | A·P0 | 2 个 · test_packaged_ui_task_origin_tags.py, test_task_origin.py | 2/2 | 打包 UI 浏览器断言通过（视口见用例；未做 1280/390 双视口·中英·浅深·200%·按 ID 截图留证） | 通过（2） |
| P13-05 | 公共查看不扩大控制 | A·P0 | 4 个 · test_tasks_origin_api.py, test_packaged_ui_task_origin_tags.py, test_task_origin.py | 4/4 | 打包 UI 浏览器断言通过（视口见用例；未做 1280/390 双视口·中英·浅深·200%·按 ID 截图留证） | 通过（4） |
| P13-06 | 翻页和重连 | A·P1 | 1 个 · test_packaged_ui_task_origin_tags.py；vitest: taskCenter.test.ts（vitest 全量通过） | 1/1 | 打包 UI 浏览器断言通过（视口见用例；未做 1280/390 双视口·中英·浅深·200%·按 ID 截图留证） | 通过（1） |
| P14-01 | 父角色独立覆盖 | A·P0 | e2e/test_packaged_ui_agents_directory.py, unit/test_agents_directory.py（模块全绿 42/42） | 文件级 | 打包 UI 浏览器断言通过（同上，未做完整显示留证） | 间接覆盖（段落/模块级标签，非逐条） |
| P14-02 | 多类型与恢复继承 | A·P0 | unit/test_agents_directory.py（模块全绿 32/32）；vitest: agentDirectory.test.ts（vitest 全量通过） | 文件级 | 无 UI 断言 | 间接覆盖（段落/模块级标签，非逐条） |
| P14-03 | 供应商默认和失效 | A·P0 | unit/test_agents_directory.py（模块全绿 32/32） | 文件级 | 无 UI 断言 | 间接覆盖（段落/模块级标签，非逐条） |
| P14-04 | 类型表加载失败 | A·P0 | unit/test_agents_directory.py（模块全绿 32/32）；vitest: agentDirectory.test.ts（vitest 全量通过） | 文件级 | 无 UI 断言 | 间接覆盖（段落/模块级标签，非逐条） |
| P14-05 | 工具与技能上限 | A·P0 | 1 个 · test_agent_skill_policy.py | 1/1 | 仅逻辑/静态渲染 | 通过（1） |
| P14-06 | 全局类型影响 | A·P0 | unit/test_agents_directory.py（模块全绿 32/32）；vitest: agentDirectory.test.ts（vitest 全量通过） | 文件级 | 无 UI 断言 | 间接覆盖（段落/模块级标签，非逐条） |
| P14-07 | 子会话与个人会话 | A·P0 | api/test_subagent_inherit_revoke.py, unit/test_subagent_p3.py, unit/test_subagent_scheduler.py（模块全绿 107/107） | 文件级 | 无 UI 断言 | 间接覆盖（段落/模块级标签，非逐条） |
| P14-08 | 复制时选择绑定 | B·P1 | 2 个 · test_packaged_ui_agents_directory.py, test_agents_directory.py；vitest: agentDirectory.test.ts（vitest 全量通过） | 2/2 | 打包 UI 浏览器断言通过（视口见用例；未做 1280/390 双视口·中英·浅深·200%·按 ID 截图留证） | 通过（2） |
| P14-09 | 团队成员派子任务 | C·P0 | 1 个 · test_team_topics.py | 1/1 | 仅逻辑/静态渲染 | 通过（1） |

## 统计

- 通过（按用例编号函数级标签，自动化实跑通过）：42
- 段落/模块级间接覆盖（非逐条）：23
- 仅前端单测：2
- 未执行（集成树无断言）：1
- 失败 / 阻塞：0 / 0

## 本轮复核变化（相对首轮 564e13d8）

- 新增函数级通过：P01-03（跨空间搜索）、P01-04（通知去重）、P02-02（创建幂等键 6 条，含并发/重启找回/意图摘要校验）、P14-09（团队成员派子任务）。
- P07-02 新增 test_subagent_inherit_revoke（目录撤销级联到子代理、在途工具按最新授权收紧、持久化撤销）18 passed；打包侧 test_packaged_session_scope_revoke 1 + test_packaged_subagent_inherit_revoke 2。
- P10-01 技能面板用例由 xfail(strict) 转为真通过（分支修复「复选框绑定本地草稿」已合入；窄屏步骤适配外壳 P10-01）。
- P06 团队记忆审核/私有条目授权：test_packaged_ui_team_memory 2 passed、test_memory_capture 14 passed（默认先审）。
- 未完成：P07-01 公共知识库（集成树无任何断言）；P02-04 首页与模型覆盖、P12-04 本能管理入口仅 vitest 单测、无 runtime 断言；全部 68 条均无「双视口·中英·浅深·200%·截图」显示留证，即显示验收口径下 68 条均为「未执行」。
