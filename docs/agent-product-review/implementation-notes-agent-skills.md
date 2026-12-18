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

## 5. 已知未覆盖

- 团队上限（方案里的「团队上限」）暂无团队侧输入，`SkillScope` 预留为无约束。
- 会话挂载技能（`skill_dirs`）仍沿用旧契约：不参与斜杠展开，经 `use_skill` 加载（已受同一决策约束）。
- 斜杠菜单 / 搜索的前端数据源仍是 `GET /api/skills?project_slug=`（全量）；API 已支持
  `agent_id` / `session_id` 过滤，待 composer 侧传入。被关闭技能即使被手敲 `/name` 也会以带原因的
  notice 拒绝（不进 turn、不读正文）。
- 待办 provider 发现（`todos/providers.py`）与安装器 / mods 管理面仍是无作用域的全量视图。
