# 团队空间 v1.3 · 协定接口（agent13-team 分支）

2026-12-19 · 实施依据：《Ginno-Agent-产品方案》P08–09、P14-09 与《技术方案》§7、§8.3。
本文是**跨分支协定**：团队页 + 团队运行时（本分支）与 session 分支（公共侧栏 / 按智能体
分组）、memory 分支（私有记忆隔离）之间的接缝。代码基线见提交记录。

## 1. 范围

| 做了 | 没做（归属） |
|---|---|
| 话题（独立公共流 + 按需成员会话）、成员实例寻址、点名 / 主持 / 自由模式、预算、去重、停止与续开、回执台账、P14 团队派发收紧、团队页话题条 / 模式 / 停止遮罩 / 回执面板 | 公共侧栏对 `type="team"` 话题会话的呈现（session 分支）；团队实例的私有记忆隔离（memory 分支）；Composer 的硬禁用 prop |

## 2. 数据与不变量（`packages/runtime/src/ginno_runtime/teams/`）

* 编制 `teams/<id>.json` 新增字段：`mode`（`"" | mention | moderator | free`）、`moderator_instance_id`、
  `topics[]`、`deliveries[]`、`idempotency{}`、`departed[]`；成员新增 `duty`、`restrict_tools`、`deny_tools`。
  **旧编制没有这些字段时行为与升级前逐字一致**（隐式默认话题 `main`、generation 0、旧路由）。
* 话题：`{topic_id, title, main_session_id, state(active|paused|stopped), paused_reason, generation,
  budget{max_responses=6,max_hop=3,used}, member_sessions{iid:{active_sid,sids[]}}}`。
  默认话题 `main` 的公共流 = `team.main_session_id`。
* 投递：`{delivery_id, root_id, reply_to, topic_id, sender("user"|instance_id), target_instance, target_sid,
  hop, state(pending|queued|delivered|stalled|failed|stopped), evidence_id, action_key, body_hash, generation, chain}`。
* 幂等：`action_key` 相同 + 载荷摘要相同 → 返回原回执（`replay: true`，不投递不扣预算）；同键不同载荷 → 409
  `IDEMPOTENCY_CONFLICT`；只有 **failed** 的投递允许同键重试。WS 广场的 `action_key = plaza:{turn_id}:{目标}`。
* 预算：每次真正预占记 1；failed（确定没发）退回；stalled 不退（可能已生效）。触顶 → 话题 `paused`。
* 停止：`generation += 1`，`pending/queued` 投递标 `stopped`，并发闸队列按话题出队，对在途会话置位
  `_TURN_STOP[sid]`（与用户 ⏹ 同一协作式信号）。迟到结果：投递标 `stopped` + `late_result`，公共流写一条
  `ginno_team_reply.stopped=true` 的标记消息，**不写正文、不置 done**。续开：`generation += 1`、`budget.used=0`、不重放。

## 3. HTTP 接口（省略 `/api`）

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `teams` | 新增 `mode`（非法 422 `INVALID_MODE`） |
| PATCH | `teams/{id}` | 新增 `mode`、`moderator_instance_id`（非编制实例被忽略） |
| POST | `teams/{id}/members` | 新增 `duty`、`restrict_tools`、`deny_tools` |
| PATCH | `teams/{id}/members/{iid}` | 新增同上三字段；`agent_id` 不可改 |
| GET/POST | `teams/{id}/topics` | 话题列表 / 新建（自动建 `type="team"` 公共流会话） |
| PATCH/DELETE | `teams/{id}/topics/{tid}` | 改标题 / 删话题（默认话题 409 `DEFAULT_TOPIC`） |
| POST | `teams/{id}/topics/{tid}/stop`、`…/resume` | 停止 / 续开；返回 `topic`（含 `deliveries`） |
| GET | `teams/{id}/topics/{tid}/deliveries` | 回执台账 |
| POST | `teams/{id}/deliver` | 新增 `topic_id`（缺省 `main`）、`action_key` |

团队载荷（`GET /api/teams`、`team.changed` 事件）新增 `topics[]`（每条含 `deliveries[-60:]`）、`mode`、
`departed[]`；成员行新增 `label`（`昵称 ·短ID`）、`short_id`、`duty`、`restrict_tools`、`deny_tools`。

## 4. 会话类型与可见性（给 session 分支）

| 会话 | `type` | `parent_session_id` | 期望呈现 |
|---|---|---|---|
| 团队默认话题公共流 | `team` | 无 | 只在 /team 空间；普通列表 / 搜索 / 计数排除（现有 `sessionVisibility` 已排除 `team`） |
| **话题公共流** | `team` | **无**（避免被当 subagent 计深度） | 同上；**不要**当成新的「团队主行」重复出现——按 `team.topics[].main_session_id` 归到所属团队 |
| 成员默认会话 | `team-member` | 团队主会话 | 现状不变 |
| **话题成员会话** | `team-member` | **话题公共流** | 随团队子树；成员工作记录按需展开（`topic.member_sessions`），不进个人会话列表 |
| 成员派发的子任务 | `subagent` | 发起它的成员会话 | 随父行；meta `subagent.model_source` / `origin_instance_id` 可用于展示发起成员 |

`store.team_of_session(sid)` 对话题公共流也返回 `(team, None)`（即「主会话语义」），话题由
`store.topic_of_session(team, sid)` 区分。

## 5. WS 与工具

* 结构化 mention 新增 `kind="instance"`（`id = instance_id`）：只在**本团队公共流**里可解析；文本里的
  `@instance:`、引用、粘贴内容永不触发投递。前端 @ 菜单的团队成员条目已改为该 kind（`id` 不再是 agent_id）。
* 广场事件不变：`team.delivered`（新增 `delivery_id` / `topic_id` / `target_label` / `replay`）、
  `team.reply`（新增 `instance_label` / `topic_id` / `delivery_id` / `reply_to` / `hop` / `stopped`）、`team.changed`。
  未新增事件类型，`handleDispatch` 清单不变。
* 成员工具（仅 `mode` 非空的群，非领队成员）：`list_members`（只读名单 + 自己 + 话题预算）、
  `send_to_member(target_instance_ids, body, reply_to)`。领队工具 `deliver_to_member` / `assign_task` 改走
  带台账的统一入口。旧群（`mode == ""`）成员工具仍为 `[]`。

## 6. 记忆边界（给 memory 分支）

* 话题公共流与成员话题会话沿用 `teams/memory.turn_context`：注入 `TEAM.md` + 实例 `notes.md`；
  **话题之间不共享成员工作记录**（各自独立会话、空上下文起步）。
* 本分支未改记忆读写。P08-03「两群均无私有 M / 本能 I、群消息不写入个人记忆」由 memory 分支的
  `MemoryScope` 落地；本分支提供的钩子：`store.team_of_session` / `topic_of_member_session` 可判定执行环境
  为「团队实例」。

## 7. P14 团队派发

`subagent_scheduler/spawn.py`：`resolve_dispatch_model(parent, st)` 供预览与派发共用（父 `agent_id` 即成员
实例对应智能体 → 天然沿用其按类型覆盖）；`_intersect_tool_limits(type_allow, team_limits)` 把类型白名单与成员
`restrict_tools` 求交、再减 `deny_tools`；求交后为空 → 拒绝派发（`TEAM_LIMITS`），不让空集合被旧接口解释成「全部」。
子任务 meta 记 `model_source`（parent/type/agent）与 `origin_instance_id`。
