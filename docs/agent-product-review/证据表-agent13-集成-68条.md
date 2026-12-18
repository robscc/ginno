# Agent13 集成 · 68 条端到端用例证据表

集成 SHA：见本文件所在提交（4a94e55c + 本提交）；被测系统 = 集成 worktree 自建的打包 runtime（PyInstaller bundle + 内嵌 web 构建）+ Playwright Chromium，隔离 GINNO_HOME / 空闲端口 / 可记录的假模型。

## 口径（先读这个）

- **通过（n）**：有按用例编号命名的自动化测试，在集成树上实跑通过（数字为通过数 / 对应测试数）。「打包 UI」= 真浏览器对打包产物的 DOM / 可访问性 / 请求断言，视口由各用例决定（含 1280×800 与 390×844 的只有 P10-01、团队话题、技能面板、智能体目录等少数用例）。**没有做**用例文档要求的「1280×800 + 390×844 双视口、中英、浅深色、200% 缩放、按 ID 命名截图」的完整显示留证——所以这些用例的结论是「自动化通过」，**不等于**按《端到端测试用例》显示验收口径的正式通过。
- **模块测试通过 / 间接覆盖**：分支的测试没有按用例编号命名，只能按模块对应，说明该模块自动化全绿，**不能算逐条通过**。
- **未验证（端到端）**：集成树里没有任何测试对该条做出断言；部分只有前端 vitest 单测。
- 分支功能通过 ≠ 正式端到端通过。本表没有把任何「未验证」记为通过。

数据来源：`pytest --junitxml`（全量 7101 passed / 11 skipped + 打包 UI 复跑 41 passed + 修复后复跑）与 `vitest run`（180 文件 2713 用例全绿）。统计：见文末。

## 逐条证据

| 用例 | 场景 | 阶段·级别 | 对应自动化测试（runtime pytest；vitest 另注） | 通过数 | 显示证据 | 结论 |
|---|---|---|---|---|---|---|
| P01-01 | 双入口与草稿 | A·P0 | 文件级标签（非逐条）: test_packaged_ui_agent_identity.py 4/4 | 见左 | 无 | 间接覆盖 |
| P01-02 | 分组与隐藏子树 | A·P0 | 文件级标签（非逐条）: test_packaged_ui_agent_identity.py 4/4 | 见左 | vitest: draftTarget.test.ts（vitest 全量通过） | 间接覆盖 |
| P01-03 | 搜索与远端 | A·P1 | 无 runtime 测试按用例编号对应 | 0/0 | 无 | 无 |
| P01-04 | 旧菜单与通知 | A·P1 | 无 runtime 测试按用例编号对应 | 0/0 | 无 | 无 |
| P01-05 | 首装与升级偏好 | A·P1 | 1 个 · test_packaged_ui_product_ux.py; vitest: sidebarViewPrefs.test.ts（vitest 全量通过） | 1/1 | 打包 UI 浏览器断言通过（视口见用例，未做 1280/390 双视口截图留证） | 通过（1） |
| P02-01 | 目标优先级 | A·P0 | 文件级标签（非逐条）: test_session_agent_identity.py 15/15, test_packaged_ui_agent_identity.py 4/4 | 见左 | vitest: draftTarget.test.ts（vitest 全量通过） | 间接覆盖 |
| P02-02 | 双击与首条重试 | A·P0 | 无 runtime 测试按用例编号对应 | 0/0 | 无 | 无 |
| P02-03 | 目标失效 | A·P0 | 1 个 · test_memory_capture.py | 1/1 | 仅逻辑/静态渲染 | 通过（1） |
| P02-04 | 首页与模型覆盖 | B·P1 | 无 runtime 测试按用例编号对应 | 0/0 | vitest: AgentHome.test.tsx, AgentHome.wiring.test.tsx（vitest 全量通过） | 仅前端单测 |
| P03-01 | 个人会话固定身份 | A·P0 | 3 个 · test_commands_mentions.py, test_packaged_ui_remote_session.py, test_packaged_ui_stream_display.py; vitest: agentIdentityContract.test.ts, useComposerSend.test.ts, AgentChips.test.tsx, remoteSessionWiring.test.ts（vitest 全量通过） | 3/3 | 打包 UI 浏览器断言通过（视口见用例，未做 1280/390 双视口截图留证） | 通过（3） |
| P03-02 | 旧客户端改绑 | A·P0 | 3 个 · test_goal_continuation.py, test_sessions_api.py | 3/3 | 仅逻辑/静态渲染 | 通过（3） |
| P03-03 | 冲突执行路径 | A·P0 | 4 个 · test_agent_routing.py, test_session_agent_identity.py, test_world_state_e2e.py | 4/4 | 仅逻辑/静态渲染 | 通过（4） |
| P03-04 | 运行中复制 | B·P0 | 文件级标签（非逐条）: test_session_agent_identity.py 15/15 | 见左 | 无 | 间接覆盖 |
| P03-05 | 独立另开 | A·P0 | 1 个 · test_session_agent_identity.py | 1/1 | 仅逻辑/静态渲染 | 通过（1） |
| P04-01 | 新建与持久化 | A·P0 | 1 个 · test_agents_registry.py | 1/1 | 仅逻辑/静态渲染 | 通过（1） |
| P04-02 | 默认与排序 | A·P1 | 2 个 · test_session_agent_identity.py; vitest: agentDirectory.test.ts（vitest 全量通过） | 2/2 | 仅逻辑/静态渲染 | 通过（2） |
| P04-03 | 复制身份边界 | B·P0 | 1 个 · test_packaged_ui_agents_directory.py; vitest: agentDirectory.test.ts（vitest 全量通过） | 1/1 | 打包 UI 浏览器断言通过（视口见用例，未做 1280/390 双视口截图留证） | 通过（1） |
| P04-04 | 模板和描述建角 | B·P1 | 无 runtime 测试按用例编号对应 | 0/0 | vitest: agentDirectory.test.ts（vitest 全量通过） | 仅前端单测 |
| P04-05 | 归档保护与恢复 | A·P0 | 文件级标签（非逐条）: test_packaged_ui_agents_directory.py 10/10, test_agents_directory.py 21/21 | 见左 | 无 | 间接覆盖 |
| P04-06 | 表单冲突 | A·P1 | 文件级标签（非逐条）: test_agents_directory.py 21/21 | 见左 | 无 | 间接覆盖 |
| P05-01 | 技能三种模式 | A·P0 | 按模块对应（非逐条）: test_agent_skill_policy.py 22/22, test_agent_skills_api.py 9/9 | 见左 | 无 UI 断言 | 模块测试通过 |
| P05-02 | 禁用后全入口校验 | A·P0 | 文件级标签（非逐条）: test_agent_skill_policy_e2e.py 7/7 | 见左 | 无 | 间接覆盖 |
| P05-03 | 同名来源消失 | A·P0 | 文件级标签（非逐条）: test_agent_skill_policy_e2e.py 7/7 | 见左 | 无 | 间接覆盖 |
| P05-04 | 会话收紧与工具依赖 | A·P0 | 按模块对应（非逐条）: test_agent_skill_policy_e2e.py 7/7, test_skill_tools.py 26/26 | 见左 | 无 UI 断言 | 模块测试通过 |
| P05-05 | 专属技能发布 | B·P1 | 按模块对应（非逐条）: test_agent_skills_api.py 9/9 | 见左 | 无 UI 断言 | 模块测试通过 |
| P06-01 | 同项目私有召回 | A·P0 | 按模块对应（非逐条）: test_memory_scope_isolation.py 20/20, test_memory_capture.py 9/9, test_packaged_ui_agent_memory.py 1/1 | 见左 | 打包 UI 浏览器断言通过（视口见用例，无 1280/390 双视口截图留证） | 模块测试通过 |
| P06-02 | 全局分享与删除 | A·P0 | 按模块对应（非逐条）: test_agent_memory_api.py 8/8, test_memory_tools.py 6/6 | 见左 | 无 UI 断言 | 模块测试通过 |
| P06-03 | 记忆模式切换 | A·P0 | 按模块对应（非逐条）: test_memory_capture.py 9/9, test_memory_scope_isolation.py 20/20, test_agent_memory_api.py 8/8 | 见左 | 无 UI 断言 | 模块测试通过 |
| P06-04 | 审核与并发删除 | B·P0 | 按模块对应（非逐条）: test_memory_draft.py 8/8, test_agent_memory_api.py 8/8 | 见左 | 无 UI 断言 | 模块测试通过 |
| P06-05 | 固定与预算 | B·P1 | 按模块对应（非逐条）: test_memory_pool.py 9/9, test_memory_tools.py 6/6 | 见左 | 无 UI 断言 | 模块测试通过 |
| P07-01 | 公共知识库 | A·P0 | 无 runtime 测试按用例编号对应 | 0/0 | 无 | 无 |
| P07-02 | 目录与撤销 | A·P0 | 1 个 · test_session_agent_identity.py | 1/1 | 仅逻辑/静态渲染 | 通过（1） |
| P08-01 | 团队引用与移除 | A·P0 | 1 个 · test_team_topics.py | 1/1 | 仅逻辑/静态渲染 | 通过（1） |
| P08-02 | 同身份多实例 | C·P0 | 3 个 · test_packaged_ui_team_topics.py, test_team_topics.py; vitest: teamTopicHelpers.test.ts, commandMenu.test.ts（vitest 全量通过） | 3/3 | 打包 UI 浏览器断言通过（视口见用例，未做 1280/390 双视口截图留证） | 通过（3） |
| P08-03 | 两群隐私边界 | C·P0 | 3 个 · test_packaged_ui_team_topics.py, test_team_topics.py; vitest: TeamShell.topics.test.tsx, teamTopicHelpers.test.ts（vitest 全量通过） | 3/3 | 打包 UI 浏览器断言通过（视口见用例，未做 1280/390 双视口截图留证） | 通过（3） |
| P09-01 | 点名与转发 | C·P0 | 1 个 · test_team_topics.py | 1/1 | 仅逻辑/静态渲染 | 通过（1） |
| P09-02 | 主持与自由讨论 | C·P1 | 1 个 · test_team_topics.py; vitest: teamTopicHelpers.test.ts（vitest 全量通过） | 1/1 | 仅逻辑/静态渲染 | 通过（1） |
| P09-03 | 断线与去重 | C·P0 | 1 个 · test_team_p0.py | 1/1 | 仅逻辑/静态渲染 | 通过（1） |
| P09-04 | 多人部分失败 | C·P0 | 2 个 · test_packaged_ui_team_topics.py, test_team_topics.py; vitest: teamTopicHelpers.test.ts（vitest 全量通过） | 2/2 | 打包 UI 浏览器断言通过（视口见用例，未做 1280/390 双视口截图留证） | 通过（2） |
| P09-05 | 停止与迟到结果 | C·P0 | 2 个 · test_packaged_ui_team_topics.py, test_team_topics.py | 2/2 | 打包 UI 浏览器断言通过（视口见用例，未做 1280/390 双视口截图留证） | 通过（2） |
| P10-01 | 键盘与窄屏 | A·P1 | 按模块对应（非逐条）: test_packaged_ui_agents_directory.py 10/10, test_packaged_ui_team_topics.py 6/6 | 见左 | 打包 UI 浏览器断言通过（视口见用例，无 1280/390 双视口截图留证） | 模块测试通过 |
| P10-02 | 断线和空态 | A·P1 | 按模块对应（非逐条）: test_packaged_ui_agents_directory.py 10/10 | 见左 | 打包 UI 浏览器断言通过（视口见用例，无 1280/390 双视口截图留证） | 模块测试通过 |
| P11-01 | 升级两次 | A·P0 | 1 个 · test_agent_p11_upgrade.py | 1/1 | 仅逻辑/静态渲染 | 通过（1） |
| P11-02 | 中断恢复与回退 | A·P0 | 2 个 · test_agent_p11_upgrade.py | 2/2 | 仅逻辑/静态渲染 | 通过（2） |
| P11-03 | 性能与日志 | A·P1 | 文件级标签（非逐条）: test_agent_p11_upgrade.py 3/3 | 见左 | 无 | 间接覆盖 |
| P12-01 | 同项目本能隔离 | A·P0 | 按模块对应（非逐条）: test_instincts_isolation.py 20/20, test_packaged_ui_instincts.py 3/3 | 见左 | 打包 UI 浏览器断言通过（视口见用例，无 1280/390 双视口截图留证） | 模块测试通过 |
| P12-02 | 学习和应用独立 | A·P0 | 按模块对应（非逐条）: test_instincts_isolation.py 20/20 | 见左 | 无 UI 断言 | 模块测试通过 |
| P12-03 | 手动编辑和停用 | A·P0 | 按模块对应（非逐条）: test_instincts_p0.py 7/7, test_instincts_closeout.py 7/7 | 见左 | 无 UI 断言 | 模块测试通过 |
| P12-04 | 本能管理入口 | A·P0 | 无 runtime 测试按用例编号对应 | 0/0 | vitest: instinctsHref.test.ts（vitest 全量通过） | 仅前端单测 |
| P12-05 | 观察与冲突 | A·P0 | 按模块对应（非逐条）: test_instincts_p0.py 7/7, test_instincts_l2.py 15/15 | 见左 | 无 UI 断言 | 模块测试通过 |
| P12-06 | 演化和导出 | B·P0 | 1 个 · test_packaged_ui_instincts.py; vitest: instincts.test.ts（vitest 全量通过） | 1/1 | 打包 UI 浏览器断言通过（视口见用例，未做 1280/390 双视口截图留证） | 通过（1） |
| P12-07 | 旧库迁移 | A·P0 | 3 个 · test_agent_p11_upgrade.py, test_instincts_isolation.py, test_packaged_ui_instincts.py; vitest: instincts.test.ts（vitest 全量通过） | 3/3 | 打包 UI 浏览器断言通过（视口见用例，未做 1280/390 双视口截图留证） | 通过（3） |
| P12-08 | 关闭与归档 | A·P0 | 按模块对应（非逐条）: test_instincts_isolation.py 20/20, test_instincts_closeout.py 7/7 | 见左 | 无 UI 断言 | 模块测试通过 |
| P13-01 | 公共任务主路径 | A·P0 | 1 个 · test_packaged_ui_task_origin_tags.py | 1/1 | 打包 UI 浏览器断言通过（视口见用例，未做 1280/390 双视口截图留证） | 通过（1） |
| P13-02 | 标签筛选与计数 | A·P0 | 1 个 · test_packaged_ui_task_origin_tags.py; vitest: taskCenter.test.ts（vitest 全量通过） | 1/1 | 打包 UI 浏览器断言通过（视口见用例，未做 1280/390 双视口截图留证） | 通过（1） |
| P13-03 | 来源分类 | A·P0 | 1 个 · test_task_origin.py; vitest: taskCenter.test.ts（vitest 全量通过） | 1/1 | 仅逻辑/静态渲染 | 通过（1） |
| P13-04 | 重名与身份保留 | A·P0 | 1 个 · test_packaged_ui_task_origin_tags.py | 1/1 | 打包 UI 浏览器断言通过（视口见用例，未做 1280/390 双视口截图留证） | 通过（1） |
| P13-05 | 公共查看不扩大控制 | A·P0 | 3 个 · test_packaged_ui_task_origin_tags.py, test_task_origin.py, test_tasks_origin_api.py | 3/3 | 打包 UI 浏览器断言通过（视口见用例，未做 1280/390 双视口截图留证） | 通过（3） |
| P13-06 | 翻页和重连 | A·P1 | 1 个 · test_packaged_ui_task_origin_tags.py; vitest: taskCenter.test.ts（vitest 全量通过） | 1/1 | 打包 UI 浏览器断言通过（视口见用例，未做 1280/390 双视口截图留证） | 通过（1） |
| P14-01 | 父角色独立覆盖 | A·P0 | 文件级标签（非逐条）: test_packaged_ui_agents_directory.py 10/10, test_agents_directory.py 21/21 | 见左 | 无 | 间接覆盖 |
| P14-02 | 多类型与恢复继承 | A·P0 | 按模块对应（非逐条）: test_agents_directory.py 21/21; vitest: agentDirectory.test.ts（vitest 全量通过） | 见左 | 无 UI 断言 | 模块测试通过 |
| P14-03 | 供应商默认和失效 | A·P0 | 按模块对应（非逐条）: test_agents_directory.py 21/21 | 见左 | 无 UI 断言 | 模块测试通过 |
| P14-04 | 类型表加载失败 | A·P0 | 文件级标签（非逐条）: test_agents_directory.py 21/21 | 见左 | vitest: agentDirectory.test.ts（vitest 全量通过） | 间接覆盖 |
| P14-05 | 工具与技能上限 | A·P0 | 文件级标签（非逐条）: test_agent_skill_policy_e2e.py 7/7 | 见左 | 无 | 间接覆盖 |
| P14-06 | 全局类型影响 | A·P0 | 文件级标签（非逐条）: test_agents_directory.py 21/21 | 见左 | vitest: agentDirectory.test.ts（vitest 全量通过） | 间接覆盖 |
| P14-07 | 子会话与个人会话 | A·P0 | 按模块对应（非逐条）: test_subagent_p3.py 20/20, test_subagent_scheduler.py 69/69 | 见左 | 无 UI 断言 | 模块测试通过 |
| P14-08 | 复制时选择绑定 | B·P1 | 2 个 · test_agents_directory.py, test_packaged_ui_agents_directory.py; vitest: agentDirectory.test.ts（vitest 全量通过） | 2/2 | 打包 UI 浏览器断言通过（视口见用例，未做 1280/390 双视口截图留证） | 通过（2） |
| P14-09 | 团队成员派子任务 | C·P0 | 1 个 · test_team_topics.py | 1/1 | 仅逻辑/静态渲染 | 通过（1） |

## 统计

- 通过（按用例编号对应的自动化实跑通过）：30
- 模块/文件级间接覆盖（非逐条）：18
- 集成树无对应断言（端到端未验证）：20
