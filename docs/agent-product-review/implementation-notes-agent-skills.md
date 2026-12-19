# P05 独立技能 · 实现说明（2026-12-19）

对应《技术方案》v1.3 §5 / §8.3 与《端到端测试用例》P05-01…05、P14-05。本文只记录
落地形态与取舍，设计口径以方案为准。

## 1. 决策只有一份：`resolve_effective_policy`

`ginno_runtime/skills/policy.py`。所有运行时入口（索引 `world_state.SkillsSection`、
`use_skill` / `list_skills`、斜杠 `commands/resolver`、sticky 重验 `graph._skill_extra_allow`
与 `shell_handoff._skill_allows`、工作流节点 `workflows/nodes/builtin`、`/help`、
`GET /api/skills?agent_id=`）都通过 `SkillLoader(scope=SkillScope(...))` 消费它：

```
candidates = builtin < global < agent 专属 < project < session 挂载（旧优先级）
optional   = inherit 全集 / selected 精确绑定 / none 空集      （豁免内置不计入 optional）
visible    = ((optional − deny) ∩ skill_cap − 会话禁用) ∪ 豁免内置（BUILTIN_SKILLS，按名）
```

- 鉴权先于加载：枚举只读 frontmatter；被策略排除的技能 `get()` 返回 None，正文打开 0 次。
- `selected` 的 ref 为 `{scope, source_id, name[, version]}`；来源缺失 / 版本不符 / 同名多绑
  一律拒绝并给出原因码，**不回退同名**；选择原样保留供重绑。
- `skill_cap`（子任务上限，`session["skill_cap"]`）用 `is not None` 判断：键缺席 = 未设，
  `[]` = 上限为零个。派发时由 `parent_skill_cap()` 按父会话解析并固化到子会话 meta。
- turn 入口（`api/stream/turn.py`）每轮把决策写成 `AgentState.skill_policy` 快照；图内 sticky
  追加式通道读取时重验（`sticky_skill_refs` 记录激活时的来源与正文摘要），被关闭的技能不复活。

## 2. 存储

- `AgentConfig.skill_policy = {mode, refs, deny}`（缺省 `{}` = inherit，已有配置默认继承）。
  `create/update_agent` 严格校验；`_read` 容错降级；`fork_agent` 丢弃对他人专属目录的绑定。
- 专属技能目录 `~/.ginno/agents/<id>/skills/<name>/SKILL.md`，只在该 agent 的作用域里枚举。
- `PUT /api/agents/{id}` 是合并语义：不带 `skill_policy` 的老客户端不会覆盖它。

## 3. HTTP 面（`api/agent_skills.py`，独立 router）

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/api/agents/{id}/skills?project_slug=` | 视图：policy、items（来源/版本/摘要/状态/原因/依赖缺口）、stale_refs、exclusive |
| PUT | `/api/agents/{id}/skills` `{policy}` | 整字段替换 skill_policy，回传同一视图 |
| POST | `/api/agents/{id}/skills/exclusive` `{name, body}` | 新建/覆盖专属技能 |
| DELETE | `/api/agents/{id}/skills/exclusive/{name}` | 删除专属技能 |
| POST | `…/exclusive/{name}/publish/preview` | 发布预览：敏感内容（脱敏）、重名冲突、受影响角色 |
| POST | `…/exclusive/{name}/publish` `{confirm, overwrite}` | 确认发布；未 confirm 拒绝；重名默认不覆盖 |

模型没有任何对应工具——技能授权只能由用户在设置页改。

## 4. 前端

`apps/web/src/components/settings/AgentSkillsPanel.tsx`（默认导出，props `{agentId}`，自行读取与
保存）。API client 在 `lib/api/agentSkills.ts`，文案在 `settings.agentSkills`（en / zh-CN）。
设置外壳接入方式：在角色详情处渲染 `<AgentSkillsPanel agentId={agent.id} />`。

## 5. 增量（2026-12-19 主审回修）

### 5.1 聊天侧作用域接通

- `GET /api/skills?agent_id=&session_id=&project_slug=` 是斜杠菜单 / 搜索的数据源；
  `GET /api/skills/session_view?session_id=&agent_id=` 是上下文管理面板的数据源，返回
  `skills`（可见）/ `recoverable`（仅被本会话禁用或精简模式挡住，面板可重新打开）/
  `locked`（角色策略 / 子任务上限 / 平台开关挡住——面板不展示开关，展示了也放不开父上限）/
  `agent_unresolved`。
- 前端 `lib/chatSkillScope.ts`：`chatSkillScope(session, target)` 推导作用域（已有会话：
  session_id + 项目；`agent_id` 取 @提及的角色，否则会话自身角色。新建草稿：没有
  session_id，只有 @了角色才带 agent_id，与运行时「无角色 = 不按角色解析」一致）。
  `store.reloadSkills(scope?)` 记住最近作用域并带序号守卫——旧请求迟到返回 null 丢弃，
  不串人；`skills.changed` / `agents.changed` / 权限面板保存成功（名单真的变了）都沿用
  当前作用域刷新，禁用后菜单即时更新，不等下一轮。
- `ToolPolicyPopover` 新增 props `agentId` / `onSkillsChanged`；行 = 可见（开）+ 可恢复（关）。

### 5.2 决策收口（policy.py / loader.py）

- `sticky_skill_allowed`：没有来源记录的旧 sticky 条目**不再自动激活**（本轮由 use_skill /
  斜杠刚放进 `active_skills` 的名字不受此限）；非法格式（段数不对 / 非字符串）、快照说
  可见但现场解析不到条目（来源刚被删 / 角色失效）一律拒绝。
- 角色层无法解析时不回退全量：`SkillLoader._agent_policy` 对未知角色（已删除 / 文件损坏
  到读不出）、已归档（`archived` 或设置分支的 `archived_at`）、策略字段损坏（读角色文件
  **原值**做 strict 校验——registry 读时会洗成继承）分别返回哨兵，`resolve_effective_policy`
  把可选集合清空并记 `agent_invalid`；豁免内置仍单列可见。缺省 / `{}` 的旧合法角色保持继承。

### 5.3 面板修正

- 「仅选中」模式的勾选态改读本地草稿 `policy.refs`（`refBound`），不再读服务端视图的
  `item.selected`（按已保存策略算）：此前取消勾选后复选框回弹、保存名单与所见不一致。

## 6. 与其它分支的接缝

- **设置外壳**（feat/agent13-settings）：面板根节点带 `data-agent-id`，满足外壳契约
  `agents/panels.ts`（默认导出、props `{agentId}`）与选择器
  `[data-agent-panel-slot='skills'] > [data-agent-id]`。合并时 `settings/AgentSkillsPanel.tsx`
  取本分支文件（对方是占位）。
- **`SkillLoader` / `skills/policy.py` / `api/config.py` / `agents/registry.py`**：本分支只新增
  （`skill_policy` 字段、`_with_skill_policy`、`/api/skills` 作用域参数与 `session_view`），
  对方分支改 registry 的 create/update/fork 与 `api/config.py` 其它段。实测在临时合并树
  （05833885 + 本增量 + feat/agent13-settings 5952fac3）上：registry.py 四处冲突均为「两边
  都保留」，其余自动合并；runtime 5993 passed、web tsc / vitest 2616 passed、打包 UI
  `test_packaged_ui_agent_skills.py` 两条与 `test_packaged_ui_agents_directory.py` 全部通过
  （GINNO_E2E_RUNTIME=source）。
- 对方分支的已知问题（未改对方文件）：窄屏下点击「已选中」的角色行不会进入详情态
  （`trySelect` 对 `id === selectedId` 直接 return），默认角色在窄屏上详情不可见；
  `test_packaged_ui_agent_skills.py` 用「先选别的角色再返回目录选 dev」绕开。

## 7. 已知未覆盖

- 团队上限（方案里的「团队上限」）暂无团队侧输入，`SkillScope` 预留为无约束。
- 会话挂载技能（`skill_dirs`）仍沿用旧契约：不参与斜杠展开，经 `use_skill` 加载（已受同一决策约束）。
- 没有角色（`agent_id` 为空）的会话与草稿不按角色解析，沿用「继承全部」的旧语义；设置页
  设置默认角色后，这类会话是否应按默认角色解析，待与设置分支（默认人）合并时定。
- 待办 provider 发现（`todos/providers.py`）与安装器 / mods 管理面仍是无作用域的全量视图。
