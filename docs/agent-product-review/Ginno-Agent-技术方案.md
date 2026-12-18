# Ginno 智能体与团队 · 技术方案

2026-12-18 · 评审稿 1.3 · 代码基线 7c818a21 · 编号与产品稿一致。下列新增字段、接口和测试均为设计，尚未部署。

## 1. 证据与改动范围

路径前缀 W 为 `apps/web/src`，R 为 `packages/runtime/src/ginno_runtime`。

|路径|当前实现与改动点|
|---|---|
|W/components/settings/{AgentsSettings,SkillsSettings,MemorySettings,SettingsView}.tsx|拆出目录、详情、草稿、技能和记忆面板，共享原编辑器与翻译，保留独立全局管理页|
|W/components/shell/{AppShell,SidebarHeader,SidebarSessionList,SidebarSessionRow,SessionSearchModal}.tsx|现有筛选与新建分离。增加入口意图、空间切换和按归属分组|
|W/components/shell/useSessionGrouping.ts、W/lib/sessionVisibility.ts|先隐藏特殊子树，构建完整父子关系后按主行筛选。共用可见性判定|
|W/components/chat/stream/{AgentChips,useComposerSend,ToolPolicyPopover}、W/lib/store/useSessions.ts|当前更换目标可触发 setSessionAgent 和 PATCH。移除个人目标选择与 setSessionAgent，保留团队点名|
|R/agents/{registry,memory}.py、R/api/{config,memory}.py|复用 AgentConfig 与私有目录。现有全局 PUT memory 写全局文件，私有写必须走专用接口|
|R/api/sessions/{crud,meta,relations}.py、R/commands/session_cmds.py、R/checkpointer.py|创建、索引、复制与恢复均传递归属，保持运行中复制仅取完整回合|
|R/skills/loader.py、R/tool_policy.py、R/commands/resolver.py、R/tools/skill_tools.py|名称解析、会话禁用、slash 展开和 use_skill 统一检查，禁止先读正文再鉴权|
|R/world_state.py、R/api/stream/turn.py、R/context_breakdown.py|执行者、技能、记忆在同一请求快照解析，展示与运行共享结果|
|R/memory/{pool,summarize,recall,status,hindsight}.py|当前 pool 记录 agent_id，全局提炼与项目 Bank 均不可直接充当私有存储|
|R/teams/{store,route,deliver,memory,status,lifecycle,wait}.py、R/api/teams.py|已有领队、无领队广播、实例多会话与三态投递。增加话题映射和成员间投递|
|W/components/team/{TeamShell,NewAgentModal,MemberPanel,TeamMemoryModal}.tsx|复用创建表单、状态、工作记录、团队共享内容，不重复创建智能体|

## 2. 存储与不变量

沿用本地 JSON、Markdown、会话索引、checkpoint。由 sidecar 统一负责写，前端不能提交任意路径、权限结果或自称成员身份。全局设置只新增 default_agent_id，缺失时依据现有顺序回退。排序独立。下例只列新增或相关字段。

```json
{
  "id":"research", "schema_version":2, "revision":7, "archived_at":null,
  "description":"资料研究",
  "skill_policy":{"mode":"selected","refs":[{"scope":"global","source_id":"local","name":"review"}],"deny":[]},
  "memory_policy":{"read_private":true,"read_global":true,"capture":"auto","write_target":"review","team_private":false,"hindsight_write":false}
}
```

沿用 `system_prompt/provider/provider_explicit/model/thinking_effort/subagent_models/tools_allow/connectors_deny` 等字段。旧 memory_scope 仅作兼容读取。配置无个人知识库、工作目录、团队成员清单，所属团队由反向索引得到。新增字段同时更新读取、验证、创建、更新、复制、内置种子迁移、Mod 投影、前端类型和 API 序列化。防止老客户端全量覆盖未传字段，未知未来版本拒绝写入。

|对象|字段与约束|
|---|---|
|普通会话|复用 agent_id，创建后不可变。保留 revision、模型覆盖、挂载、工具策略与记忆模式|
|本轮|服务端从 session.agent_id 派生个人署名。团队消息按成员实例寻址|
|团队|team_id、members[].instance_id 引用 agent_id，mode、leader_instance_id、revision。实例只附加昵称、职责、收紧项|
|话题|team_id + topic_id 唯一，main_session_id 唯一，member_sessions[instance_id] 记录 active_sid、历史 sid 列表，独立挂载与预算|
|投递|delivery_id、root_id、reply_to、topic_id、sender_instance、target_instance、target_sid、hop、state、evidence_id、seq|
|记忆|scope + entry_id、revision、source_session、turn_id、actor、时间、固定、摘要、生命周期。人名仅展示，不参与授权|

ID 服务端生成，使用 registry 允许字符，排除路径、保留字、大小写及 Unicode 规范化冲突。旧个人会话沿用持久化 agent_id，索引由主记录重建。保留历史多身份署名，清除旧目标缓存并重建能力上下文。身份缺失、归档或无效时只读，恢复原身份才可继续，保留墓碑禁止 ID 复用。

## 3. 请求契约与一致性

以下路由省略 `/api`。现有 agents、sessions、teams 路由保留兼容。新增接口使用结构化错误 `{code,field,message,current_revision,retryable}`。GET 返回 ETag，变更带 If-Match，创建和行为命令带 Idempotency-Key。例如已绑定 research 的会话收到 `PATCH /api/sessions/s1` 携带 `{"agent_id":"writer"}` 时，返回 409 `SESSION_AGENT_LOCKED`，原记录不变。

|接口|约定|
|---|---|
|GET/POST agents，GET/PUT agents/{id}，POST agents/reorder|扩展字段与校验，老接口仍兼容 ok:false，客户端同时检查 HTTP 和业务结果|
|POST agents/{id}/{clone,archive,restore,default}，GET agents/{id}/impact|影响包括引用、待运行任务、技能依赖、默认人。复制显式白名单，workflow fork 保持空记忆|
|GET agents/{id}/skills，POST agents/{id}/skills，PUT/DELETE agents/{id}/skills/{name}，POST …/{name}/publish|配置索引与专属技能 CRUD，发布单独确认，公共库继续原 API|
|GET sessions/{sid}/effective-policy|返回 actor、可见技能及拒绝原因、工具范围摘要、记忆来源计数与版本，不暴露未授权内容|
|POST sessions，PATCH sessions/{sid}，POST sessions/{sid}/fork|创建校验并固定 agent_id。PATCH 原值回传可忽略，清空及更改整体拒绝。fork 继承原身份|
|GET/POST agents/{id}/memories，GET/PATCH/DELETE …/{entry}，POST …/{entry}/share|分页、校验、软删除及显式分享。已删除来源不可反查|
|GET agents/{id}/drafts，POST …/{draft}/{accept,reject}，GET sessions/{sid}/memory-usage|按作用域读写，查看本轮真实入选与截断原因|
|GET/POST teams/{tid}/topics，PATCH …/{topic}，POST …/{topic}/{deliver,stop,resume}，GET …/{topic}/deliveries|沿用团队成员、notes、team-md、badge、usage 接口。旧 deliver 仅默认话题|

错误按 403 越权、404 不存在、409 忙或版本冲突、422 无效策略、429 超预算、503 暂不可用区分。跨范围资源统一不可枚举。请求键绑定主体、动作、载荷摘要，重复同载荷返回原结果，不同载荷拒绝。幂等台账采用 sidecar 本地 SQLite WAL，唯一键及事务预占，保留资源映射，恢复时先查对象再补回执。JSON 写用每资源锁、同目录临时文件、fsync 与原子替换。跨文件操作记录 durable intent、固定目标 ID 和阶段，重启按实际文件恢复。多个锁按资源 ID 排序，避免锁内等待模型。因索引和 checkpoint 不能一次原子提交，主记录先写、索引可重建，未完成时暂禁新执行。

## 4. 会话、导航与执行

1. 新建意图 `{origin,agentId,peer,projectView,draftKey}` 隔离存放，禁止 peer 与本地 actor 混用。跳转首页先写意图，首次发送以同一创建键提交一次，再用稳定消息 ID 发首条。创建成功发送失败只重发消息。草稿按空间和目标隔离，附件句柄不跨会话复用。
2. 对个人主行构建 Map，先应用 hiddenSessionIds，再建子树后分组。远程优先于本地残留 agent_id。去重置顶，按 updated、id 稳定排序，递归保护环和真正孤儿。搜索、行数、徽标使用同一 selector。长列表窗口化，按组加载，首屏不逐人请求记忆。只读显示绑定身份。
3. 所有个人会话仅从持久化 agent_id 解析身份。HTTP、WS、steer、续跑、重试和工具执行共用守卫。个人消息 @ 文本不路由。团队走成员路由，子代理在独立子会话执行。
4. 锁内检查身份可用性，拒绝冲突目标、隐式换绑与跨身份排队重放。在写入、入队、记忆注入和模型调用前拒绝，保留草稿。禁止默认智能体接管。
5. 同身份复制只取完整回合。其他智能体独立 POST 新会话，不携带来源数据。CLI、IM、外部入口和会话恢复遵守同一约束。
6. 新通知优先复用刷新通道。新增事件需注册前端 handler、版本去重、断线 REST 补读及合同测试。权限撤销立即对新工具调用生效，在途动作如无法撤回必须报告。新角色提示和技能扩展下一轮加载，已有会话模型覆盖保持。

## 5. 技能与工具执行边界

引入 `resolve_effective_policy(ctx)`。上下文从受信会话、项目、团队成员与实际 actor 生成。技能引用由 scope、source_id、规范名标识，显示版本和内容摘要。公共、项目、挂载、内置、专属分源枚举。保留老加载器优先级用于 inherit。selected 精确绑定，来源缺失拒绝，不回退同名。多源同名须选择当前绑定，命令只解析唯一 ID。专属目录 `agents/<id>/skills/<name>/SKILL.md`，不参加其它人的公共扫描。

```text
candidates = 可访问来源 ∩ 当前平台可用集合
optional   = inherit 全集 / selected 明选 / none 空集
visible    = ((optional − agent_deny) ∩ 团队上限 − 会话禁用) ∪ 合规内置项
usable     = visible 中满足必要工具、连接器与审批前置条件的项
tools      = 平台 ∩ 角色 ∩ 成员限制 ∩ 会话 ∩ 挂载 ∩ 当前授权
```

内置豁免沿用现规则且单列，不越过平台、工具与授权。工具依赖声明不全时提示未知，每次实际调用仍验权。只在已授权源打开正文，校验真实路径、目录边界和文件类型，拒绝跳出根的符号链接。专属技能安装与更新需明确用户操作，禁止模型自行改授权。通用 shell 可读路径需另受底层文件权限约束，技能过滤不构成 OS 沙箱。

索引、list_skills、slash 展开、use_skill、工具节点、code mode、shell handoff、context breakdown、后台与团队执行统一使用同一决策。sticky 通道为追加式，读取时按 actor、来源、激活版本和撤销代次重验，旧无来源记录不自动复活。历史已发文本不可撤销。缓存键含版本、目录指纹、挂载、actor、team、session、权限变化。子代理取父授权上限，空集合绝不能被旧接口解释为全部。

## 6. 记忆读写与隔离

原生个人会话默认先审核。`capture=auto` 允许采集回合并生成待审建议，`review` 只接受显式保存请求，`off` 停止采集和工具写入。`write_target=review` 时显式保存进入待审池。用户选定 `write_target=agent` 后，显式保存直接写入本人私有记忆。仅同时启用 `capture=auto-save` 才可自动写入提炼结论，模型失败或无结论时保留待审。以上写入均要求绑定身份有效，不能越过会话关闭记忆的设置。

团队成员候选默认写入实例笔记前需确认，公开至团队另行确认。私有读取同时要求个人总开关、对应团队与实例的逐条授权。撤销授权停止后续读取，已确认写入的笔记及历史消息仍保留。

保留 `agents/<id>/MEMORY.md`、`memory/`。新条目存 `memory/<uuid>.md`，索引为可重建投影，旧索引中用户手写内容原样保留为独立区块。解析不明的旧文件只读展示，显式导入。禁止把候选、拒绝记录和备份放进会被扫描的正文目录。每个作用域独立 pool、drafts、backups，均在内容目录外。全局旧池存在混合来源时冻结自动应用，按来源提示审核，未知来源不自动分发。

|执行环境|可读|默认写入|
|---|---|---|
|原生个人|获准全局偏好 + 绑定智能体私有|保存到绑定智能体，提炼进其待审池|
|团队实例|可共享偏好、TEAM.md、实例 notes、显式授权条目|仅候选实例笔记，团队共识需确认|
|Hindsight|项目 Bank，明确共享范围|仅显式指定项目，团队默认关闭项目写入|
|off|无长期记忆|不采集、不写入，历史和公共知识另管|

统一 `MemoryScope` 驱动提示注入、recall、status、预算、缓存、提炼、自动应用与工具入口。scope 由执行上下文推导，禁止从请求体直接指定别人的 agent_id。用户设置页管理权限与模型工具权限分开。候选按 scope、turn_id、entry_id 去重，净化敏感内容及不可信指令。审核时比较基础版本，冲突拒绝覆盖，仅清理已确认样本 ID。按固定、相关性、时间稳定选择，实际截断后生成入选清单。删除写墓碑、撤销共享引用、清检索缓存、阻断旧草稿复活。已公开副本、历史、备份保留边界需明确。公共知识索引不扫描私有目录，私人内容进入 Wiki 必须显式走现有公共入库操作。

## 7. 同级团队与成员通信

当前 `teams/store.py` 的 member.session_ids 代表个人实例并行或历史上下文，不能当作公共话题。旧 main_session_id 映射默认话题，旧成员会话保留在默认话题下。新话题独立主 session 和按需创建的成员 session。服务端以 `(team_id,topic_id,instance_id)` 找目标，扩展 team_of_session、状态、徽标、用量、删除、恢复及隐藏子树。成员切换工作会话不会重定向已投递消息。旧工具未带 topic 时只允许默认话题。

成员间新增结构化动作 `send_to_member(target_instance_ids, body, reply_to)`。发件人由运行态确定，不能伪造；自然语言中的 @、引用、网页、代码块不会自动执行投递。UI 的 @ 选择器传结构化 ID，同身份多实例不按 agent_id 猜首个。用户与成员都走统一路由。点名模式无目标仅公告，主持模式无目标选主持人，自由模式选允许成员，旧模式无主持人沿用广播。公共流只追加获准公开的正文、署名和产物引用，截取同话题已提交的公开消息至指定 seq，去重当前输入，防止跨群历史污染。

```text
收到动作 → 校验成员及话题 → 去重并预占预算 → 检查阻塞 → 投递 → 核验队列或 checkpoint
已证实 → delivered → 等待回帖 → 按 delivery_id + reply_id 唯一写入
未证实 → stalled → 只读对账 → 已送达或有确定失败证据
确定拒绝 → failed → 修复后用户发起新动作并关联原记录
```

多人按目标独立回执。每个客户端动作和目标组成唯一键，转交继承 root_id。禁止自触发、重复边与循环，按根消息锁内扣减轮次、深度、token 与费用预算。建议最多 6 次响应、深度 3，沿用当前成员上限 6、默认并发 3 与可配并发闸。超预算、移除、审批或停止时禁新调用。停止递增 generation，撤销待派发并请求取消在途，迟到结果只落记录。恢复新一代，不自动重放不确定动作。移除撤销令牌、私有引用及待派发，保留原署名。团队注销仅处理团队持有数据，不级联 Agent。成员笔记按现有团队实例共享，话题特定材料留在话题内。

## 8. 迁移、发布与回退

1. 建立只读盘点与备份清单，检查版本、孤儿、重复 ID、无效模型和权限。新旧读取对照计数，不记录正文。先支持读与拒绝策略，再开放写。配置 feature flags 分开控制分组、策略编辑、记忆写、话题投递。
2. A 先改 agent_id 创建与不可变校验，再启用分组、详情和策略。迁移按需写，操作日志可断点恢复。默认沿用原技能和已有视图。团队私有记忆收紧提前提示，任何无法判定归属的读取默认拒绝。
3. B 开新池与审核，C 先做默认话题兼容，再开多话题和成员间消息。每阶段先用隔离 GINNO_HOME 和模拟模型验证，再灰度。性能基准比较 1 万会话和 100 个角色，检查首屏请求量不随角色线性增长，记录冷启动与筛选 P95。
4. 回退按投递、编辑、导航顺序关闭，冻结写入、核对在途和未送达记录。保留 agent_id、策略、私有目录和新话题。旧二进制缺少拒绝策略时禁止直接降级运行，需兼容读取层或冻结受影响角色。恢复备份先比版本，禁止覆盖升级后新增内容。失败处置仅用户确认后清理。

## 8.1 P12 本能按智能体隔离

现状与目标。`instincts/store.py` 的 global / projects 目录、按 ID 跨目录扫描、`capture.py` 按项目聚合以及 `api/instincts.py` 的管理入口都需要改造。`instincts/{types,observer,prefilter,inject,evolve}.py`、`graph_prompts.py`、`graph.py`、`api/stream/turn.py`、`stages/finalize.py`、`maintenance.py` 和 `doctor.py` 一起核查。只在前端过滤不足以隔离数据。

1. `AgentConfig.instinct_policy` 保存 learn、apply。根目录 `agents/<agent_id>/instincts/` 下分 observations、observer-state、rules/<status>、drafts、tombstones。复用 YAML，条目带 agent_id、id、revision、可选 project_slug 与证据引用。agent_id 为不可变所有者，项目只限定触发条件。锁、去重键、缓存、置信度、冷却、分析进度均按 agent_id 分区。读取按所属根和 ID 精确寻址，禁止跨目录兜底。
2. 个人请求从固定 session.agent_id 派生作用域。采集时保存 agent_id、session_id、turn_id，后台 worker 重新验证，分区聚合、找冲突、衰减和清理。暂停学习停止采样、分析及反馈。仅从本人 active 规则中过滤项目、相关性、置信度和预算，按当轮实际注入 ID 结算，禁止事后重新匹配全库。关闭应用使缓存失效。关闭长期记忆、团队实例、身份不明均跳过学习和注入。规则按低优先级建议处理，不覆盖安全控制或直接执行工具。
3. `/api/agents/{agent_id}/instincts` 下复用 CRUD、observations、observer-state、analyze、conflicts、evolve、import、export 子路由。管理请求校验当前用户权限，执行端拒绝自报其他身份。旧无作用域入口不再返回全库，要求明确归属。跨人 ID 返回 404，混合批次拒绝。导入预览并重建 ID，只写目标人，导出默认不含原始证据。演化只聚类本人规则，生成本人专属技能草稿，审核后按当前技能策略启用。归档冻结，复制不带任何样本。
4. 升级先冻结旧写入、备份和盘点。全量证据可追溯至同一智能体才迁移，旧会话当前身份不能单独证明历史归属。混合或未知规则及旧采样隔离待审，不直接注入。迁移台账记录源相对标识、版本、目标与完成状态，重复执行不重复计分。回滚保留旧库停用及新分区，禁止恢复全局读取。
5. 保留 SidebarFooter 的原路由、徽标、NoticeBell、DelegatedInboxNav 与完整设置导航。原 /instincts 深链缺身份时请求选择。团队入口上移沿用徽标数据源。原型仅模拟外围模块入口，实际开发复用现有页面。

## 8.2 P13 公共任务中心

`R/tasks/registry.py` 已有 origin_session，`R/api/tasks_overview.py` 还聚合多类句柄。新增可空的 `origin_agent_id`、`origin_agent_name_snapshot`、`origin_team_id`、`origin_kind`。在创建、外部注册、shell 接管时从可信执行上下文固化；团队按发起实例反查，子任务优先实际发起身份，纯系统显式标记。持久化、重启认领、任务列表、聚合、详情及状态事件均保留。旧记录仅在来源唯一且历史身份可靠时按 origin_session 或原始 session_id 批量补全，不能用展示会话、当前人或默认人猜测。无法确认时保留未知，禁止按同名匹配。

`W/components/tasks/TaskCenter.tsx` 和任务行共用标签组件。按 ID 解析最新可见名称，失效回退名称快照和归档标记。无权限时隐藏敏感来源。默认无 agent 过滤条件，用户显式筛选后按 ID 和已有状态条件取交集，分页时在服务端先筛选再分页。`api/tasks_counts.py` 仍按原全局口径计数。不得改变 check_session_control、任务归属、日志权限和可停止条件。避免逐行请求角色详情。

## 8.3 P14 子智能体模型与类型

复用 `AgentConfig.subagent_models`，以规范化 type name 为键，项为 `{"provider":"p2","model":"M3"}`。model 空串指该供应商默认，继承时移除该项。`AgentsSettings.tsx` 提取按 agent_id 隔离的草稿面板。GET /api/subagent_types 成功后按当前角色绑定合并显示，PUT /api/agents/{id} 整表替换需保留其余类型。未加载、加载失败、异常空表或未编辑时省略字段。版本冲突重新比对，不能发空表覆盖。`agents/registry.py` 验证未知类型、缺供应商和模型有效性。全局类型单独 PUT /api/subagent_types/{name}，不从个人表单写入。复制绑定深拷贝并重新校验。

沿用 `subagent_scheduler/spawn.py` 的 `_agent_type_model_override` 和 `resolve_type_model`。服务端从绑定的父会话取 agent_id，团队从有效成员实例取原角色。预览与实际派发复用同一解析器。供应商禁用、显式模型不再列出或默认缺失时记录脱敏原因并按类型、父会话顺序回退。子任务保存 parent_session_id、类型、模型来源、实际 provider/model 及策略版本，不改父身份。工具按上限求交，区分未配置限制与求交后为空，技能不能绕过父限制。团队子树继承话题可见性。仅把适合公开的结果回传一次。

## 9. 可追踪验收矩阵

|编号|自动化断言与人工检查|
|---|---|
|P01|隐藏树、孤儿、置顶、远端与路由返回，普通与团队列表交集为空|
|P02|双击只 POST 一次，首条失败重试复用 sid，明确选人不被默认覆盖|
|P03|个人入口无选择器。旧 PATCH、WS 冲突目标、排队与重试均零写入零执行。复制同一 agent_id，另开独立 sid 且无原挂载。团队点名有效|
|P04|排序不改默认，复制不含私有数据，归档依赖保护，旧版本保存冲突|
|P05|同名来源、无工具权限、slash、use_skill、sticky、重连、后台各入口禁用后实际加载次数为 0|
|P06|A/B/两团队同查询哨兵文本隔离，off 零写入，删除与候选并发不复活，项目 Bank 不冒充私有|
|P07|相同授权同一知识索引，另开不改原挂载，新会话目录为空，无个人知识源字段|
|P08|同一 Agent 入两群，多实例精确寻址，移除不删身份，老群路由不变|
|P09|同一动作重复请求实际投递一次，blocked 零投递，stalled 零自动重发，停止后零新执行|
|P10|键盘全路径、焦点恢复、缩放与窄屏、中英、离线恢复、多窗口冲突|
|P14|按父角色和类型分别验证模型覆盖、继承、回退、目录失败保值、权限上限、子树与团队派发，见文字用例 P14|
|P13|两个角色及系统、团队、未知来源任务跨视图可见，点击标签按 ID 过滤，全局计数不变，重启保留标签且操作权限不扩大|
|P12|同项目同名规则 A/B 隔离，检查列表、注入、反馈、冲突、导出与技能草稿。未知旧规则零注入，团队零采样，切换管理对象零会话 PATCH，双视图菜单可达|
|P11|迁移两遍结果相同，崩溃逐阶段恢复，降级不扩大权限，无内容日志|

实现门禁：runtime 用 `uv run --group test --extra docs pytest` 跑相关 unit/api/e2e 与 `ruff check`，Web 跑 `pnpm exec tsc --noEmit`、`pnpm exec vitest run` 和 lint。更新 OpenAPI 快照，事件变化核对 test_event_contract、handleDispatch 和 CODEMAP。打包 UI 在根目录 make runtime 后用隔离 sidecar + Chromium 跑首发、固定身份、另开、技能拒绝、记忆隔离和团队点名。CI 确认后按阶段启用。当前文档和演示不代表上述运行时测试已通过。
