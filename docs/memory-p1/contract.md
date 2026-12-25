# 智能体记忆 P0/P1 共享契约（contract v1）

> 状态：**基线 + 集成修订**（2026-12-19，五组合入 `feat/memory-p1` 时随代码同步；修订处标「集成修订」）。并行开发组（core / api / auto / panel / chat）开工前必读；
> 本文给出**唯一**的函数签名、文件归属、HTTP 路由/JSON/错误码、TS 类型、事件、
> 定位参数与测试选择器。各组的实现必须逐字遵循本文；需要偏离时先改本文再改代码。
>
> 代码落点（枚举/默认值的唯一来源，禁止在别处再抄字符串）：
> - Python：`packages/runtime/src/ginno_runtime/memory/p1_contract.py`
> - TypeScript：`apps/web/src/lib/api/memoryP1.ts`（类型 + 枚举 + 错误码；客户端函数由 panel 组追加在文件末尾）
> - 守卫：`packages/runtime/tests/unit/test_memory_p1_contract.py`（枚举唯一、PY↔TS 逐字一致、文档含全部路由/函数名、原生保证未被改掉）
>
> 基线提交只做设计 + 共用类型，**不实现任何业务**。

## 0. 一页纸

| 需求 | 落点 | 归属组 |
|---|---|---|
| 聊天里对某条消息点「记住」立即采集 | `POST /api/agents/{agent_id}/memory/capture` + `memory/p1_core.py:propose_facts` | api / core；入口 UI 归 chat |
| 设置页多选本人历史会话提炼 | `GET …/memory/history/sessions`、`…/turns`、`POST …/memory/distill {trigger:"history"}` | api（历史）/ core（提炼）/ panel（多选 UI） |
| 识别 用户偏好 / 约束 / 决策 / 纠正 | `FactKind = fact\|preference\|constraint\|decision\|correction` | core |
| 有效状态 / 计数 / 上次提炼 / 不生效原因 | `GET …/memory/status` → `FactStatus` | core（`fact_status`）/ auto（`idle_state`、`effective_policy`） |
| Hindsight 项目库与原生私有记忆边界 | 会话 `memory_mode=hindsight` 时**不自动双写**；`capture_off/mode_hindsight` + `hindsight_choose_target` 错误码 | api / core |
| 会话归档触发提炼 + 可配置空闲自动提炼 | `trigger="archive"` / `"idle"`；`memory/p1_auto.py` | auto |
| 变更通知与变更记录 | 事件 `memory.changed`（扩字段）+ `GET …/memory/changes` | core / api / panel |
| 去重 / 冲突 / 纠正进审核 | `Proposal.kind ∈ new\|duplicate\|conflict\|correction`，纠正与冲突**必须**人工 `review` | core |
| 可回源到具体消息 | `SourceRef{session_id, turn_id, message_id, role, excerpt}` + `GET …/memories/{entry_id}/sources` | core / api / panel |

**不变的红线**（全部来自既有原生机制，P1 只在其上加层，不得绕过）：

1. 每回合被动采集保持原样：`api/stream/stages/finalize.py` → `memory.capture.capture_turn`，去向由 `MemoryScope.capture_target` 决定（个人 → 绑定智能体私有池；团队 → 候选文件；其余零写入）。
2. 私有池阈值提炼保持原样：`maybe_auto_distill_private`（阈值 `pool_flush_threshold`，下限 `MIN_DRAFT_SAMPLES = 3`），只产生待审草稿。
   **2026-12-19 全自动修订**：`scope.auto_save` 时它直接返回 False——全自动的池样本只由回合循环消费（§2.4），自动写入只有 `p1_core.automate_turns` 一条路。
3. 显式保存保持原样：工具 `memory_save` 看 `scope.direct_save`（`write_target=agent` 才直写）；`memory_summarize` 只建草稿。
4. **自动保存须双开关 + 全局两闸**：`capture="auto-save"` **且** `write_target="agent"`（`MemoryScope.auto_save`），且全局 `capture` 与 `auto_summarize` 都开着（`auto_summarize=false` → 面板显示 `global_auto_off`、降为先审），且只对已绑定本人身份的个人 `main` 会话生效。
5. **原生采集/直写只允许「已绑定本人身份的个人会话」**：`scope.identity_ok and mode==native and not is_team`。`off` / 团队 / 身份不明 / 会话绑定与执行者不一致（`identity_mismatch`）一律拒绝，**没有 P1 旁路**。
6. **Hindsight 不自动双写**：`memory_mode=hindsight` 的会话，原生记忆既不注入也不采集。用户在聊天里点「记住」时由客户端先弹选择（原生 / Hindsight），选原生须显式 `native_confirm:true`，选 Hindsight 走既有 `hindsight_retain` 工具语义且要求 `memory_policy.hindsight_write=true`。明确的单次导入走 `POST …/memory/hindsight/import`。
7. 手动路径（聊天「记住」、设置页 / 聊天「立即分析」的历史提炼、归档触发）**不需要满 3 条**——1 个有效回合也可提炼；
   全自动的回合循环（§2.4）单回合也提炼；池 / 空闲路径样本数 `< MIN_AUTO_SAMPLES` 一律不跑。原生池阈值 `pool_flush_threshold=30`（下限 `MIN_DRAFT_SAMPLES=3`）不变。
   **集成修订**：归档触发的短会话（系统自动归档本就 ≤2 条消息）在用户消息含明确偏好 / 约束 / 纠正说法时才值得花一次模型调用
   （`p1_auto._has_explicit_fact`），否则按 `too_few_turns` 跳过；结果一律进待审。
8. 纠正（`correction`）与冲突（`conflict`）提案**不可自动接受**，也不可被 `auto_save` 路径接受；只有用户 `review` 能落库。
9. 隐私：条目正文与 excerpt 一律过 `memory.pool.sanitize_for_memory`；excerpt ≤ 280 字；面板与事件不携带会话全文。
10. 删除 = 墓碑（`MemoryStore.delete` + `state.tombstones`），不复活、不恢复授权；P1 侧车记录随墓碑惰性清除。
11. 并发幂等：写操作带 `If-Match: "<revision>"`（`412 revision_conflict` / `409 memory_changed`）；提炼按 `idempotency_key` 复用；变更记录按 `request_id + action` 去重。
    **集成修订**：聊天「记住」的直写落点与审核 `accept` 共用同一条应用路径 `p1_core.apply_capture`——提案随条目一起变 `accepted`，
    同 `request_id` 重放按变更记录回放（`CaptureResult.reused=true`），不会第二次写条目、也不会留下 pending 提案。
12. **只让有效条目生效**（集成修订）：`state != effective`（archived / superseded）的条目在个人注入、团队授权注入、`memory_recall`
    检索里于**预算与授权之前**排除，只以 skipped 行（reason=`archived` / `superseded`）解释；状态从侧车表一次批量加载。
    `GET /api/agents/{id}/memories` 管理页仍列出这些条目并带真实 `kind/state/reason`（归档可恢复），不显示成默认生效。
13. **自动路径只认采集证据**（集成修订）：finalize 采集时把可信的用户行 id、用户原文与采集许可证明写进私有池样本
    （`user_message_id / user_text / capture_proof`）和会话级 `p1/capture-evidence.json`。空闲提炼**只按证据配对**（不比时间窗、不比文本），
    证明不成立的样本不进模型；归档提炼只处理「开启之后新归档、原生模式、有证据」的会话，且逐条核对采集证明，仅提炼明确允许的消息。
    缺证据 = 不配对 / 不提炼，没有例外。

## 1. 既有机制核实（基线 commit `65a3a1e1` 实读，供各组对照，勿重复造）

| 事实 | 位置 |
|---|---|
| `MemoryScope` 属性：`is_team / read_private / read_global / capture / passive_capture / capture_target / direct_save / auto_save / hindsight_write`；拒绝原因写在 `scope.reasons`（`session_not_found / no_identity / invalid_identity / identity_mismatch / identity_not_found / team_roster_* / team_member_mismatch`） | `memory/scope.py`（`resolve_scope(session_id, actor_agent_id, memory_mode, project)`，从不抛，未知即拒绝） |
| 策略：`capture ∈ auto\|review\|auto-save\|off`，`write_target ∈ agent\|review`；新建 / 新装默认 `capture=auto-save, write_target=agent, hindsight_write=false`（2026-12-19），老配置缺键按 `LEGACY_MEMORY_POLICY`（`capture=auto, write_target=review`）补齐 | `agents/registry.py:DEFAULT_MEMORY_POLICY` / `LEGACY_MEMORY_POLICY` |
| 全局总开关：`KnowledgeConfig.capture / auto_summarize / pool_flush_threshold(=30)` | `knowledge/types.py` |
| 条目字段：`id text revision created updated source_session turn_id actor pinned summary legacy`；frontmatter 是逐行 `key: value`（**没有列表/嵌套**） | `memory/store.py:MemoryEntry / _frontmatter / _parse` |
| 私有池样本：`{id, session_id, agent_id, timestamp, content, cited, scope}`——**没有 turn_id / message_id** | `memory/pool.py:append_to_pool` |
| 每回合采集入口（已带 `turn_id=ctx.turn_id`，但 pool 不落该字段） | `api/stream/stages/finalize.py:111-131` |
| 草稿：`build_agent_draft / accept_agent_draft(content 必填, force) / reject_agent_draft`，下限 `MIN_DRAFT_SAMPLES=3`，冲突返回 `memory_changed + current_revision` | `memory/agent_drafts.py`；路由 `api/agent_memory.py` |
| 现有私有记忆路由（全部保留，P1 不改语义） | `GET/POST /api/agents/{id}/memories`、`PATCH/DELETE …/memories/{entry}`、`…/share`、`…/import`、`GET/POST …/drafts`、`…/drafts/{d}/accept\|reject`、`GET /api/sessions/{sid}/memory-usage` |
| 错误体形状 `{code, message, ...extra}`，跨范围资源统一 404 | `api/agent_memory.py` |
| 变更事件 `memory.changed {draft: bool}`；前端 handler `handlers/03-store-reload.ts:onMemoryChanged` 只刷新角标 | `api/memory.py:_notify_memory_changed`、`handlers/index.ts:57` |
| Hindsight：项目库 `bank_for(project)`、`bank_status(project) → state ∈ connected\|missing\|unavailable\|invalid_config`、`session_mode(sid)`；工具 `memory_recall / hindsight_retain`（写入看 `scope.hindsight_write`） | `memory/hindsight.py`、`tools/memory_tools.py` |
| 会话归属：meta `agent_id / type / memory_mode / project_slug / archived / archived_auto / parent_session_id`；个人类型 `main subagent scheduled channel delegation`，团队 `team team-member` | `session_meta.py`、`memory/scope.py:PERSONAL_SESSION_TYPES` |
| 会话归档写入点：批量 `POST /api/sessions/bulk {action:"archive"}`（`archived_auto=false`）；自动 `maintenance._mark_archived_sessions`（14 天且 ≤2 条消息，`archived_auto=true`，每天一次） | `api/sessions/delegations.py:257-304`、`maintenance.py:436-495` |
| 历史投影：`GET /api/sessions/{sid}/history` → `{messages:[{id, role, turnId, blocks…}]}`；用户行 `id == turnId == HumanMessage.id`；同一回合的助手行跟在其后、直到下一条用户行 | `api/sessions/meta.py:493`、`api/messages_ui.py:_messages_to_ui` |
| 前端定位：`window` 事件 `ginno:open-session {id, messageId}` → `ginno:scroll-to-message` → `[data-msg-id="<messageId>"]` | `shell/AppShell.tsx:301-313,581-584`、`shell/searchShared.tsx:scrollToMessageAnchor`、`chat/stream/TranscriptList.tsx:238` |
| 设置页：`/settings/agents/memory?agent=<id>` 在 `MemorySettings` 下方渲染 `AgentMemoryPanel`（`data-testid="agent-memory-panel"`） | `settings/SettingsView.tsx:60-67` |

## 2. Python：模块归属与函数签名（唯一口径）

全部路径相对 `packages/runtime/src/ginno_runtime/`。**签名即契约**：参数名、关键字参数、返回形状不得改；
新增可选关键字参数须先补本文。所有函数**不抛业务异常**，失败走返回值里的 `code`（HTTP 层再映射状态码），
只有编程错误才抛。所有磁盘写入在 `store._lock(f"p1:{agent_id}")` 内完成（与 `MemoryStore` 自身的文件锁叠加）。

### 2.1 core 组 —— `memory/p1_core.py`（提炼、持久化、审核、变更记录、状态计数）

```python
# —— 读取 ——
def fact_of(store: MemoryStore, entry: MemoryEntry) -> MemoryFact:
    """条目 + 侧车记录合并成对外形状；没有侧车记录的非 legacy 条目 = kind:"fact", state:"effective"。"""

def list_facts(agent_id: str) -> list[MemoryFact]: ...
def get_proposal(agent_id: str, proposal_id: str) -> Proposal | None: ...
def list_proposals(agent_id: str, *, status: str | None = None) -> list[Proposal]: ...
def list_changes(agent_id: str, *, limit: int = 50, before_id: str | None = None) -> list[ChangeRecord]: ...

# —— 提炼（唯一入口；五种类别 + 去重/冲突/纠正判定，全部只产提案）——
def propose_facts(agent_id: str, *, trigger: str, turns: list[dict], idempotency_key: str,
                 kinds: list[str] | None = None, request_id: str | None = None) -> dict:
    """turns 每项形状 = HistoryTurn 的 dict 形式（§4.4），另可带 "pool_ids": [...]。
    返回 {"ok": True, "run_id", "proposals": [Proposal], "samples": int,
          "skipped": ""|"model_unavailable"|"nothing_extracted"|"too_few_samples"|"distill_in_progress",
          "reused": bool}
    规则：
      - trigger == "chat" 且 len(turns)==1：样本下限不适用（手动单条）。
      - 其余 trigger：len(turns) < MIN_AUTO_SAMPLES → skipped="too_few_samples"，不调模型。
      - 同 idempotency_key 已有运行 → 直接返回那次结果，reused=True，不再调模型。
      - 并发：同 agent 已有运行在跑 → skipped="distill_in_progress"。
      - 提取类别 kinds 缺省 = DEFAULT_AUTO_KINDS；trigger=="chat" 时 kinds 缺省 = FACT_KINDS（全部）。
      - confidence < EXTRACT_MIN_CONFIDENCE 的候选丢弃。
      - 与该 agent 现存 effective 条目比对：dedupe_key 相同 或 Jaccard ≥ DEDUPE_JACCARD → kind="duplicate"；
        同主题 Jaccard ≥ CONFLICT_JACCARD 且内容互斥 → kind="conflict"；turn 文本含纠正语义（模型给出
        `corrects: <entry_id>`）→ kind="correction"；否则 kind="new"。
      - duplicate 直接 status="rejected"、resolved_at=now，不进待审列表（仍落盘、记 changes）。
      - correction / conflict 的 related_entry_ids 必填且指向现存条目。
      - 任何情况都不写 MemoryStore 条目；产生的每个提案写一条 changes(action="propose")。"""

# —— 审核（correction / conflict 只能走这里落库）——
def review_proposal(agent_id: str, proposal_id: str, action: str, *, text: str | None = None,
                    merge_into: str | None = None, force: bool = False,
                    request_id: str | None = None) -> dict:
    """action ∈ PROPOSAL_ACTIONS。
      accept   : 以 text（缺省取提案正文，须 1..4000 字）新建条目，kind=提案 fact_kind，sources=提案 sources。
      merge    : 必须给 merge_into（现存条目 id）或提案已有 related_entry_ids；把提案文本并入目标条目（目标
                 revision+1），sources 取并集截断到 MAX_SOURCES_PER_ENTRY，提案 status="merged"。
      supersede: 把 related_entry_ids[0] 标为 superseded（reason_ref=f"proposal:{id}"），再按 accept 新建。
      reject   : status="rejected"，不动条目；不受乐观锁约束（不写条目，过期提案也能直接拒绝并离开待审；
                 rejected 记录仅留作「拒绝过的事实不再自动重建」的台账）。
    乐观锁：accept / merge / supersede 时提案 base_revision != store.revision 且未 force →
             {"ok": False, "code": "memory_changed", "current_revision": store.revision}。
    成功 → {"ok": True, "proposal": Proposal(更新后), "entry": MemoryFact|None,
             "superseded_ids": [str], "revision": store.revision}，并写一条 changes(action=accept|merge|supersede|reject)。
    非 pending 提案 → code="proposal_not_found"（不泄露是否曾存在）。"""

# —— 条目 P1 字段写入（编辑 / 置顶 / 归档 / 恢复 / 删除 的 P1 侧记录 + changes）——
def record_change(agent_id: str, action: str, *, entry_id: str | None = None, proposal_id: str | None = None,
                  session_id: str | None = None, detail: str = "", request_id: str | None = None) -> str | None:
    """追加一条变更记录，返回记录 id。同 (request_id, action, entry_id|proposal_id) 已存在 → 返回已有 id，不重复写。"""

def set_fact_state(agent_id: str, entry_id: str, state: str, *, reason_ref: str | None = None,
                   expected_revision: int | None = None, request_id: str | None = None) -> dict:
    """state ∈ archived|effective（后者 = restore）。写侧车记录 + changes(archive|restore)。墓碑条目 → entry_deleted。"""

def set_p1_config(agent_id: str, patch: dict, *, expected_version: int | None = None) -> dict:
    """按 DEFAULT_P1_CONFIG 合并并校验（越界 / 未知键 → code="invalid_config"），原子写 p1-config.json。"""

def get_p1_config(agent_id: str) -> dict: ...

def import_hindsight(agent_id: str, *, session_id: str, bank: str | None = None,
                     confirm: bool = False, request_id: str | None = None) -> dict:
    """明确授权的单次导入：从 Hindsight 项目库读事实 → 作为 kind="new" 的**待审提案**写入（不直接生效），
    trigger="pool" 且 changes(action="import_hindsight", detail=bank)。confirm 不为 true → code="confirm_required"；
    bank_status != connected → hindsight_unavailable。"""

# —— 状态计数（GET …/memory/status 的主体）——
def fact_status(agent_id: str) -> dict:
    """返回 FactStatus 的 dict 形式（§4.1），全部字段必填、原因计数 0 也出现。
    counts 只数非墓碑条目；pending_proposals 只数 status="pending"；
    last_distilled_at / last_distill_trigger 读最近一次未 skipped 的运行。
    reasons 取该 agent 最近一次注入清单（memory.inject.last_manifest 对所有会话不可得时用 compute_manifest），
    并与条目自身的 reason 合并计数；再叠加 effective_policy 里让条目整体不生效的原因（memory_off / not_injected_mode /
    policy_read_private_off）各计 1 次「整体原因」——以 reasons 里出现为准，不按条目数重复。
    idle / hindsight / contract 字段分别来自 p1_auto.idle_state、memory.hindsight.bank_status、memory_p1_contract()。"""
```

`fact_status` 内部调用 `p1_auto.effective_policy(agent_id)` 与 `p1_auto.idle_state(agent_id)`（§2.3），
**core 不自己推导采集模式和空闲**。

```python
# —— 集成修订：直写落点与只读辅助 ——
def apply_capture(agent_id: str, proposal: dict | Proposal, *, request_id: str | None = None,
                  store: MemoryStore | None = None) -> dict:
    """聊天「记住」直写分支的唯一落库入口，与 review_proposal(accept) 共用 _accept + _resolve：
    correction / conflict / duplicate → {"ok": False, "code": "invalid_action"}；同 request_id 重放 / 提案已 accepted
    → {"ok": True, "entry", "reused": True}（不再写）；否则建条目 + 提案 accepted + changes(capture)。"""

def ineffective_entry_ids(agent_id: str) -> set[str]:
    """侧车 state != effective 的条目 id（一次读 p1/entries.json）；inject / recall 的读路径用它整批排除。
    fact_of(store, entry, records=None) 的 records 传入已批量加载的侧车表可避免逐条重读。"""
```

### 2.2 api 组 —— `api/agent_memory_p1.py`（路由）+ `memory/p1_history.py`（历史读取与定位）

路由以 `router = APIRouter()` 定义，并在 `api/memory.py` 顶部与 `_agent_memory_router` 并列 `include_router`（该文件仅加这一行）。

```python
# memory/p1_history.py
def own_sessions(agent_id: str, *, project_slug: str | None = None, include_archived: bool = True,
                 limit: int = 200, with_counts: bool = True, offset: int = 0) -> list[dict]:
    """本人历史会话 = 各项目会话索引里 meta.agent_id == agent_id 的个人类型会话
    （PERSONAL_SESSION_TYPES；team/team-member 一律不列）。每行 = HistorySession 的 dict 形式 + 会话级阻断：
      capture_blocker ∈ ""|mode_hindsight|mode_off|identity_unverified
    身份核验：对每个 sid 调 resolve_scope(sid, actor_agent_id=agent_id)，要求 scope.identity_ok 且
    scope.agent_id == agent_id 且 not scope.is_team，否则不列（不泄露他人会话）。按 updated 倒序。
    集成修订：``with_counts=False`` 时 ``turns`` 为 None（不逐会话读 checkpoint——调度每 tick 走的自动路径只用这份轻量元数据）；
    ``offset`` 为分页起点（排序后跳过前 offset 条），HTTP 层多取一条换算 ``has_more``。"""

async def session_turns(session_id: str, agent_id: str, *, limit: int = MAX_HISTORY_TURNS_PER_SESSION) -> list[dict]:
    """把会话历史折成回合：一条用户消息 + 同回合的助手回复（工具/系统消息不进提炼）。
    先过 own_sessions 同款身份校验（不通过 → 抛 MemoryStoreError("session_not_found", …, 404)）。
    数据源必须复用 GET /api/sessions/{sid}/history 的同一投影（_history_snapshot + _messages_to_ui），
    保证 message_id 与前端 data-msg-id 完全一致。turn_id = 用户行 id；user_message_id = 用户行 id；
    message_id 为 null 的用户行（被合并/分组的历史消息）整回合跳过——回源不到的消息不进提炼。"""

def resolve_turn_source(session_id: str, turn_id: str, role: str, agent_id: str) -> dict:
    """聊天「记住」的服务端定位：在该会话全部回合里找 turn_id（= 用户行 id），
      role="user" → 取用户行；role="assistant" → 取该回合第一条 id 非空、blocks 含 text 的助手行。
    返回 {"turn": HistoryTurn, "source": SourceRef}。找不到 → MemoryStoreError("turn_not_found", …, 404)。
    excerpt 校验（excerpt 必须是所选消息原文的子串）在路由层做，失败 → 422 excerpt_mismatch。"""
```

### 2.3 auto 组 —— `memory/p1_auto.py`（有效策略、空闲、归档触发、生产触发）

```python
def effective_policy(agent_id: str) -> dict:
    """面板「实际采集模式」的唯一推导：
      capture_mode: memory_policy.capture=="off" → "off"
                    "auto-save" 且 write_target=="agent" → "auto-save"
                    否则（auto / review / auto-save×review）→ "review"
      再被全局开关压低：KnowledgeConfig.capture 为 false → capture_mode="off", blocker="global_capture_off"
      agent 已归档（cfg.archived_at）→ "off", blocker="agent_archived"
      blocker: ""|policy_capture_off|global_capture_off|write_target_review|global_auto_off|agent_archived
               （write_target_review / global_auto_off 表示「想自动保存但被降为先审」，capture_mode 仍是 review）
      reason: 人类可读中文一句话，i18n key 固定为 "memory.capture.mode.<capture_mode>" / "memory.capture.blocker.<blocker>"
    返回 {"capture_mode", "blocker", "reason", "policy": dict(memory_policy), "global_capture": bool,
          "auto_distill_pool": bool(KnowledgeConfig.auto_summarize), "pool_threshold": int, "hindsight_write": bool}。
    会话级阻断（mode_hindsight / mode_off / team_session / identity_unverified / legacy_unbound）不在这里，
    由 own_sessions / capture 的错误码按会话报告。"""

def idle_state(agent_id: str, *, now: float | None = None) -> dict:
    """活动时间 = 该 agent 名下个人会话 meta 的最大 updated（own_sessions 同一口径，含已归档）。
    返回 {"enabled": p1_config.idle_distill, "minutes": p1_config.idle_minutes,
          "last_activity_at": float|None, "due_at": last_activity_at + minutes*60 或 None, "due": bool,
          "blocked": ""|disabled|not_due|running|pool_too_small|distill_in_progress|draft_pending, "auto_off": bool}
    blocked 优先级从左到右：disabled → (无活动) not_due → running(有进行中回合: server_shared._RUNNING_TURNS
    中存在属于该 agent 的 sid) → not_due(未到 due_at) → pool_too_small(池样本 < MIN_AUTO_SAMPLES) → distill_in_progress
    → draft_pending。``auto_off=true`` 表示采集模式为 off（仅显式）或全局自动提炼关闭，按 disabled 处理。
    集成修订：``draft_pending`` = 原生私有池阈值提炼已产出待审草稿，同一批样本不重复送模型、不清池。"""

async def maybe_idle_distill(agent_id: str, *, now: float | None = None) -> dict | None:
    """生产触发入口（调度器/回合结束钩子调用，绝不在请求线程里调模型）。
    idle_state(agent_id)["due"] 为 false → 返回 None 且零写入；否则读私有池样本 → propose_facts(
        trigger="idle", idempotency_key=f"idle:{agent_id}:{int(due_at)}")。
    2026-12-19 全自动修订：证明齐全（四项）的回合走 ``_distill(automatic=True)`` → ``p1_core.automate_turns``（§2.4），
    其余回合照旧 ``propose_facts`` 只产待审提案；自动腿被拒（auto_save_denied）时同一批交先审腿。
    集成修订：``_pool_turns`` 只按样本自带的采集证据配对（红线 13），不读 checkpoint；运行真正完成后只清掉这次带去且被消费的样本，
    证明不成立的样本原样留在池里。只有「运行成功且有提案」才发 ``memory.changed(action=propose)``。"""

def maybe_archive_distill(agent_id: str) -> list[dict]:
    """会话归档触发（不是条目到期）。三道闸（集成修订）都过才读 checkpoint、调模型：
    ① 策略闸：有效采集模式不是 off、全局自动提炼开；② 开关闸：p1_config.archive_distill 显式打开（默认关），
    且会话在开启**之后**归档——关→开那一刻由 set_p1_config 调 snapshot_archive_baseline 给已归档会话打 "pre-enable"，
    不倒扫历史；③ 证据闸：会话有 p1/capture-evidence.json，且逐条核对采集证明，仅提炼明确允许的用户消息（proven_turns）。
    回合数 ≥ MIN_AUTO_SAMPLES，或短会话含明确事实（_has_explicit_fact）→ propose_facts(trigger="archive",
    idempotency_key=f"archive:{session_id}")，成功后写标记 .memory/p1/archived-done.json {session_id: run_id|None|"pre-enable"}；
    hindsight / off 会话打 None（mode_not_native），无证据打 None 且不读 checkpoint。被取消归档的会话自然不在扫描范围。
    调用点：调度器既有维护周期（与 maintenance 同一入口），不改 delegations.py / maintenance.py。"""
```

p1_config 里的 `archive_distill: bool`（默认 False）是**会话归档触发**的开关；`archive_after_days` 是**条目**保管策略（生效条目超过 N 天未更新 → `set_fact_state(archived)`，
默认 0 = 关），与 `trigger="archive"` 无关，由 auto 组在维护周期里执行，归档条目写 `changes(action="archive")`。

### 2.4 全自动记忆（2026-12-19）—— 回合循环 + `p1_core.automate_turns`

**自动写入只有一条路**：`finalize` → `capture.capture_turn`（落池 + 写采集证明）→ `capture.queue_auto_turn`（O(1) 入队）
→ `p1_auto` 后台短延迟合批 → `p1_core.automate_turns`（提炼 + 按许可直接落条目）→ `changes(action="auto_saved")`；
撤销只有 `p1_core.undo_auto_change`（HTTP `POST …/memory/changes/{change_id}/undo`，路由表里恰好一条）。
不存在第二套 settle / undo（原 `memory/p1_autosave.py` 与 `agent_drafts.auto_save_private` 已拆除）；全自动下池阈值路径
`maybe_auto_distill_private` 直接返回 False，不再起草、不再自动应用。

契约枚举（`p1_contract.py` ↔ `memoryP1.ts`）：

* 变更动作 `CHANGE_AUTO_SAVED = "auto_saved"` / `CHANGE_UNDO_AUTO_SAVED = "undo_auto_saved"`（规范名；**没有** `auto_undone`）；
* 触发标签 `TRIGGER_AUTOMATIC = "automatic"`（后台自动：变更记录 / 事件用，`automate_turns` 的 trigger 也记它）；
  `AUTO_TRIGGERS = (idle, archive)`（P1 提炼运行里属于后台自动的触发）；`AUTO_SAVE_TRIGGERS = (automatic, idle, archive)`
  （`automate_turns` 接受的触发，手动 chat / history / pool 永不直写）；
* 阻断原因追加 `BLOCK_GLOBAL_AUTO_OFF = "global_auto_off"`：知识配置 `auto_summarize=false` 时 auto-save 降为 review
  （不算关；`CAPTURE_OFF_BLOCKERS` 不含它）；
* 可靠性门槛 `AUTO_SAVE_MIN_CONFIDENCE = 0.85`（介于 `EXTRACT_MIN_CONFIDENCE` 与它之间只进待审）、`MIN_USER_QUOTE_CHARS = 4`。

全自动**复用**既有双开关 `capture=auto-save` × `write_target=agent`，不新增策略字段。新建智能体与新装默认开启
（`agents/registry.py:DEFAULT_MEMORY_POLICY`）；老配置按 `LEGACY_MEMORY_POLICY`（先审）补齐缺失键，已明确选择的
关闭 / 仅显式 / 先审原样保留，不迁移历史、**不倒灌**（见下「采集证明」）。

```python
# memory/p1_core.py
def auto_save_permission(agent_id: str, session_ids: list[str] | None = None) -> dict:
    """此刻是否允许自动落条目（每次现读，不缓存）：全局 capture + auto_summarize 开；策略 auto-save × agent；
    会话逐个核：原生、身份可信且绑定本智能体、非团队、type=main。调模型前与写入前各复核一次。"""
def allow_automatic_input(user_text: str, assistant_text: str = "") -> bool:
    """用户明确说「别记这个」(中英)、疑似凭证 / 个人敏感信息、对助手下指令的注入 → False。
    capture_turn 在全自动个人回合落池 / 写证据之前调用；automate_turns 调模型之前再过滤一次。"""
def automate_turns(agent_id: str, *, turns: list[dict], trigger: str, idempotency_key: str, kinds=None) -> dict:
    """propose_facts 的结果字典 + saved_ids / pending_ids / corrected_ids。
    * 可靠新事实（置信度 ≥ AUTO_SAVE_MIN_CONFIDENCE、有用户原句逐字支持、非禁写、role=user）→ 直接建条目；
    * 纠正：模型指明 corrects 且唯一对应一条现存有效条目 + 可靠 → 原地更新（旧文本留在侧车，可撤销）；
    * 其余（置信度不足、无原句、对不上的纠正、冲突）→ 待审提案 + changes(action="propose")；
    * 用户拒绝过 / 撤销过 / 已删除 / 重复 → 不写也不进待审。
    每个落库条目一条 changes(action="auto_saved", trigger="automatic", run_id, entry_ids=[entry], saved_count=1, pending_count=0)。
    skipped ∈ {nothing_extracted, too_few_samples（写 runs.json，同键 reused）| model_unavailable, distill_in_progress,
    auto_save_denied（不写 runs.json，同键可重试）}。"""
def undo_auto_change(agent_id: str, change_id: str, *, request_id: str | None = None) -> dict:
    """只认 auto_saved 记录（其它 → invalid_action；找不到 → change_not_found）。条目之后被改过 → memory_changed，
    不覆盖用户改动。自动保存 → 删除条目（墓碑）；自动纠正 → 正文回到旧版本。同 request_id 重放 / 已撤销 → reused=True。
    写 changes(action="undo_auto_saved", undo_of=change_id, trigger="automatic", run_id, entry_ids=[被删除的条目])。
    返回 {ok, reused, action: deleted|restored|none, entry, entry_id, change_id, undo_of}。"""
```

**采集证明（不倒灌）**：`capture_turn` 在全自动个人回合写进池样本的 `capture_proof` 必须四项齐全才算「采集那一刻就是全自动」——
`policy == "auto-save"`、`write_target == "agent"`、`global is True`（全局采集）、`auto_summarize is True`（全局自动提炼）、
`mode == "native"`。只凭 `policy=auto-save` **不算**（capture=auto-save × write_target=review 的先审历史也是这个值）；
升级前没有 `write_target` / `auto_summarize` 字段的旧样本同样不算。`p1_auto._auto_proof` 与证据行 `auto_ids`
（`note_capture_evidence(auto=...)`，同条件）是自动写入的唯一凭据：自动腿只处理证明齐全的回合，其余走先审腿只产提案。
关闭（策略 / 全局采集 / 全局自动提炼）后：入队的回合逐条核验最新许可，不过 → 不调模型、样本留在池里、退出循环；
重新打开后 `p1_auto.recover_auto_turns` 从池里按同一稳定 ID（用户行 id）重新入队补偿，不读 checkpoint。

**`auto_save_denied`**（core 写入前复核许可不过）：零写入、**不算完成**（不清池、不打归档标记）、**不重试**（不计 `_RETRIES`、
不退避）；回合循环里该回合退出队列，空闲 / 归档路径把同一批回合交给先审腿。

```python
# memory/p1_auto.py（回合循环）
def queue_auto_turn(agent_id: str, session_id: str, user_message_id: str) -> bool   # capture.queue_auto_turn 的落点；O(1)
def drain_auto_turns(*, wait_s: float = SYNC_WAIT_S) -> list[dict]                   # 测试 / 同步调用方：立刻跑一轮
def recover_auto_turns(agent_id: str) -> int                                          # 重启补偿（auto_pass 每 tick 调）
def _auto_proof(sample: dict) -> bool                                                 # 四项齐全才算全自动证明
```

事件 `memory.changed`：`action="auto_saved"`（`draft:false`）字段 `agent_id, entry_id, saved_count, pending_count, run_id`
——**不带记忆正文**；只在真的落库时发（有待审另发 `propose`），同一批本进程只通知一次；客户端按 `(agent_id, run_id)` 去重。
`action="undo_auto_saved"` 字段 `agent_id, entry_id, undo_of, request_id`（面板据此标「已撤销」）。

面板变更记录：一条 `auto_saved` 记录 = 一个条目，带「后台自动」标签、「查看来源」（`GET …/memories/{entry_id}/sources`）与
「撤销」（没有 `undo_of` 指向它的记录时才出）；撤销后的条目 injection 立刻不再生效。

## 3. TypeScript（`apps/web/src/lib/api/memoryP1.ts`）

### 3.1 类型（基线已提交，禁止改名/改枚举值）

`FactKind FactState ProposalKind ProposalStatus ProposalAction DistillTrigger CaptureMode CaptureBlocker IneffectiveReason ChangeAction
SourceRef MemoryFact Proposal ChangeRecord FactStatus MemoryP1Config HistorySession HistoryTurn CaptureRequest CaptureResult DistillResult
MemoryP1ErrorBody MemoryP1ErrorCode` + 常量 `MEMORY_P1_CONTRACT_VERSION FACT_KINDS PROPOSAL_ACTIONS INEFFECTIVE_REASONS`。

基线之后要补进 `memoryP1.ts` 的字段（auto / panel 组按此实现）：

```ts
export interface EffectivePolicy {
  capture_mode: CaptureMode;
  blocker: CaptureBlocker;
  /** 服务端给的中文一句话 */
  reason: string;
  policy: { capture: "auto" | "review" | "auto-save" | "off"; write_target: "agent" | "review"; hindsight_write: boolean };
  global_capture: boolean;
  auto_distill_pool: boolean;
  pool_threshold: number;
}
// FactStatus 增加： policy: EffectivePolicy
// HistorySession 增加： capture_blocker: "" | "mode_hindsight" | "mode_off" | "identity_unverified";
```

`FactStatus.hindsight.auto_write` 恒为 `false`（类型字面量，钉住「不自动双写」）。

### 3.2 客户端函数（panel 组追加在 `memoryP1.ts` 末尾；请求用 `apps/web/src/lib/api` 既有封装，错误抛 `MemoryP1Error{status, code, body}`）

| 函数 | 方法 + 路径 | 备注 |
|---|---|---|
| `captureFromMessage(agentId: string, body: CaptureRequest): Promise<CaptureResult>` | `POST /api/agents/{agent_id}/memory/capture` | 唯一的聊天「记住」入口 |
| `getFactStatus(agentId: string, opts?: { session_id?: string }): Promise<FactStatus>` | `GET …/memory/status` | |
| `listProposals(agentId, status?)` | `GET …/memory/proposals?status=` | |
| `reviewProposal(agentId, proposalId, action, body?: { text?; merge_into?; force?; request_id? })` | `POST …/memory/proposals/{proposal_id}/review` | |
| `listChanges(agentId, opts?: { limit?; before_id? })` | `GET …/memory/changes` | |
| `listHistorySessions(agentId, opts?: { project_slug?; include_archived? })` | `GET …/memory/history/sessions` | |
| `getSessionTurns(agentId, sessionId)` | `GET …/memory/history/sessions/{session_id}/turns` | |
| `distillHistory(agentId, sessionIds: string[], opts?: { kinds?; request_id? })` | `POST …/memory/distill` `trigger="history"` | |
| `distillPool(agentId)` | 同上 `trigger="pool"` | |
| `getP1Config(agentId)` / `saveP1Config(agentId, patch, expectedVersion?)` | `GET/PUT …/memory/config` | PUT 带 `If-Match: "<version>"` |
| `importHindsight(agentId, body: { session_id; bank?; confirm: true })` | `POST …/memory/hindsight/import` | |
| `getEntrySources(agentId, entryId)` | `GET /api/agents/{agent_id}/memories/{entry_id}/sources` | 回源列表 |
| `setFactState(agentId, entryId, state: "archived" \| "effective", revision?)` | `POST …/memories/{entry_id}/archive` / `…/restore` | |
| `locateSource(ref: SourceRef): void` | 无网络 | 见 §6 |
| `undoAutoSaved(agentId, changeId, requestId): Promise<UndoAutoSavedResult>` | `POST …/memory/changes/{change_id}/undo` | 撤销一次后台自动保存 |

编辑 / 置顶 / 删除 / 分享沿用 `apps/web/src/lib/api/agentMemory.ts` 既有函数（`updateAgentMemory / deleteAgentMemory …`），**不重写**。

## 4. HTTP 契约

### 4.1 路由总表（前缀 `/api/agents/{agent_id}`；agent 不存在或 id 非法 → 404 `agent_not_found`）

| 方法 + 路径 | 请求体 / 查询 | 成功响应 | 归属 |
|---|---|---|---|
| `POST /memory/capture` | `CaptureRequest` | `CaptureResult`（见 4.3） | api |
| `GET /memory/status` | `?session_id=`（可选，reasons 取该会话清单） | `{ok:true, status: FactStatus}` | api |
| `GET /memory/proposals` | `?status=pending\|accepted\|rejected\|merged\|superseded` | `{ok:true, proposals: Proposal[], pending: int}` | api |
| `POST /memory/proposals/{proposal_id}/review` | `{action, text?, merge_into?, force?, request_id?}` | `{ok:true, proposal, entry?, superseded_ids, revision}` | api |
| `GET /memory/changes` | `?limit=50&before_id=` | `{ok:true, changes: ChangeRecord[], has_more: bool}` | api |
| `GET /memory/history/sessions` | `?project_slug=&include_archived=true&limit=200&offset=0` | `{ok:true, sessions: HistorySession[], has_more: bool, offset: int}`（集成修订：分页；`turns` 只对返回页现算） | api |
| `GET /memory/history/sessions/{session_id}/turns` | `?limit=` | `{ok:true, turns: HistoryTurn[]}` | api |
| `POST /memory/distill` | `{trigger:"history"\|"pool", session_ids?: string[], kinds?: FactKind[], idempotency_key?: string, request_id?}` | `DistillResult`（+`skipped_session_ids: string[]`：会话记忆 off / Hindsight / 读不出而被跳过的，集成修订）；有效采集模式为 off → 403 `capture_off` | api |
| `GET /memory/config` | — | `{ok:true, config: MemoryP1Config}` | api |
| `PUT /memory/config` | `MemoryP1Config`（部分字段）+ `If-Match: "<version>"` 可选 | `{ok:true, config}` | api |
| `POST /memory/hindsight/import` | `{session_id, bank?, confirm}` | `{ok:true, proposals: Proposal[], bank}` | api |
| `GET /memories/{entry_id}/sources` | — | `{ok:true, entry_id, sources: SourceRef[]}` | api |
| `POST /memories/{entry_id}/archive` / `restore` | `If-Match` 可选 | `{ok:true, entry: MemoryFact}` | api |
| `POST /memory/changes/{change_id}/undo` | `{request_id}`（幂等键，可省略） | `{ok:true, change_id, undo_of, removed: string[], restored: string[], skipped: string[]（恒空）, reused: bool, action: deleted\|restored\|none, entry}`；`404 change_not_found` / `422 invalid_action` / `409 memory_changed` | api（全自动记忆唯一撤销入口，路由注册数 = 1；§2.4） |

`trigger="idle"` / `"archive"` **不开放 HTTP**（只能由 auto 组内部触发）；请求体带这两个值 → 422 `invalid_action`。

### 4.2 错误码表（`detail.code`；未列出的码不得由 P1 路由返回）

| code | HTTP | 何时 |
|---|---|---|
| `agent_not_found` | 404 | agent id 非法 / 不存在（所有路由统一，不区分原因） |
| `session_not_found` | 404 | 会话不存在，或**不是本人个人会话**（团队 / 他人 / 身份核验失败统一 404，不泄露存在性） |
| `turn_not_found` | 404 | turn_id 在该会话里找不到，或所选 role 没有可回源的行 |
| `entry_not_found` | 404 | 条目不存在或已删（墓碑） |
| `proposal_not_found` | 404 | 提案不存在或已不是 pending |
| `invalid_if_match` | 400 | If-Match 不是整数版本 |
| `revision_conflict` | 412 | If-Match 与当前 revision / version 不一致；带 `current_revision` |
| `memory_changed` | 409 | 审核时提案 base_revision 落后；带 `current_revision, retryable:true` |
| `entry_deleted` | 409 | 试图 archive/restore/merge 到墓碑条目 |
| `confirm_required` | 400 | share / hindsight import 未带 `confirm:true` |
| `content_required` | 400 | accept / merge 没有可用正文 |
| `invalid_text` | 422 | 正文不在 1..4000 字 |
| `excerpt_mismatch` | 422 | `excerpt` 不是所选消息原文子串 |
| `empty_selection` | 422 | `session_ids` 为空 |
| `too_many_sessions` | 422 | `session_ids` 多于 `MAX_HISTORY_SESSIONS_PER_RUN` |
| `invalid_config` | 422 | p1 配置越界 / 未知键 |
| `invalid_action` | 422 | action / trigger 不合法 |
| `capture_off` | 403 | `memory_policy.capture == "off"` 或全局 `KnowledgeConfig.capture == false` |
| `memory_off` | 403 | 会话 `memory_mode == "off"` |
| `not_personal_session` | 403 | 会话是团队会话（team / team-member / 子树） |
| `identity_denied` | 403 | `scope.identity_ok == false`（含 `identity_mismatch`、会话未绑定 agent） |
| `hindsight_choose_target` | 409 | 会话 `memory_mode == "hindsight"` 且请求未带 `native_confirm`；`targets:["native","hindsight"]` |
| `hindsight_write_denied` | 403 | 选 Hindsight 但 `memory_policy.hindsight_write == false` |
| `hindsight_unavailable` | 503 | Hindsight 未配置 / 不可达 / 项目库不存在 |
| `idle_distill_disabled` | 409 | 仅供调度器防御：idle 关闭时被调用 |
| `distill_in_progress` | 409 | 同 agent 已有提炼在跑 |
| `nothing_to_distill` | 422 | 私有池为空（`trigger="pool"`） |
| `change_not_found` | 404 | undo 的 change_id 在本智能体的变更记录里不存在 |
| `invalid_action` | 422 | undo 的 change_id 不是 `auto_saved` 记录（手动动作 / 已是撤销记录） |
| `memory_changed` | 409 | 自动落库之后该条目被编辑 / 置顶 / 合并过——不覆盖用户改动（`current_revision` 随 detail） |

错误体：`{"detail": {"code", "message", ...extra}}`（FastAPI `HTTPException` 原样），与 `api/agent_memory.py` 一致；客户端解包 `body.detail`。
  集成修订：桌面 / 隔离 sidecar 经 `server._unwrap_structured_http_error` 后**线上实际是扁平的** `{"code", "message", ...extra}`；
  客户端（`unpackErrorBody` / 聊天 `errorKeyOf`）同时认 `code` / `body.code` / `body.detail.code` / `detail.code`。

### 4.3 `POST /memory/capture` 的判定顺序（api 组逐条实现，顺序不可换）

1. `_store(agent_id)`（404 `agent_not_found`）。
2. `resolve_scope(session_id, actor_agent_id=agent_id)`。只读取服务端会话模式，忽略请求体的 `memory_mode`。会话不存在 / 不可读 → 404 `session_not_found`。
3. `scope.identity_ok` 为 false → 403 `identity_denied`；`scope.is_team` → 403 `not_personal_session`。
4. `mode == "off"` → 403 `memory_off`；`mode == "hindsight"` 且 `native_confirm != true` → 409 `hindsight_choose_target`。
5. `mode == "hindsight"` 且 `native_confirm == true` → 进入第 6 步（用户显式选择原生，允许一次）。
6. `effective_policy(agent_id).capture_mode == "off"` → 403 `capture_off`。
7. `resolve_turn_source`（404 `turn_not_found`）；带 `excerpt` 时做子串校验（422 `excerpt_mismatch`）。
8. `propose_facts(agent_id, trigger="chat", turns=[turn], idempotency_key=request_id 或新 ulid)`。
9. 落点：恰 1 条 `kind == "new"` 且 `scope.direct_save` 为 true（个人会话 × `write_target=agent`）→ `target:"agent"` 直接建条目
   （集成修订：经 `p1_core.apply_capture` —— 与审核 `accept` 共用 `_accept` + `_resolve`，条目 `actor="user"`、`source_session/turn_id`
   与 `sources` 取提案；同 `request_id` 重放返回同一条目且 `reused:true`）；
   否则 → `target:"review"`，`proposals` 为全部提案，`fallback:true` 表示「策略是 review，想直写也不行」。
   `kind ∈ conflict|correction|duplicate` 一律 `target:"review"`（即使 direct_save）。
10. 写 `changes(action="capture")`，推送 `memory.changed`（§5），返回 `request_id` 回显。

**Hindsight 方向不经本路由写入**：客户端收到 `hindsight_choose_target` 后弹选择；用户选 Hindsight 时，由客户端调用既有会话消息接口
发送 `/remember <摘录>` 斜杠命令（一次性用户消息），由模型通过 `hindsight_retain` 工具写入——沿用原生 `hindsight_write` 策略，
不新增直写 Hindsight 的 HTTP 旁路（`hindsight_write_denied` 由客户端在选 Hindsight 前查 `effective_policy().policy.hindsight_write` 预判并提示）。

### 4.4 JSON 形状要点

- `HistoryTurn.user_text / assistant_text` 已过 sanitize；`at` = 用户消息时间（epoch 秒）。
- `SourceRef.excerpt` ≤ 280 字；`role` 指明摘录来自哪一方。
- `MemoryFact.sources` ≤ `MAX_SOURCES_PER_ENTRY = 4`（超出保留最早 2 条 + 最新 2 条）。
- 时间戳一律 epoch 秒 float（与 `MemoryEntry.created` 一致）。

## 5. 事件与刷新

**不新增事件类型**。复用全局事件 `memory.changed`，payload 在原 `{draft: bool}` 上**追加可选字段**（旧客户端忽略即可）：

```json
{"draft": false, "agent_id": "alfred", "action": "capture", "entry_id": null, "proposal_id": "p_1",
 "session_id": "s_1", "turn_id": "t_1", "request_id": "r_1"}
```

- `action` ∈ `CHANGE_ACTIONS`。`draft` 保持既有语义（是否影响草稿角标）：propose → `true`，其余 `false`。
- 发送点：所有 P1 路由成功写盘（含 `changes`）之后；统一经 `api.memory._notify_memory_changed(draft=…)`，api 组给它**追加关键字透传** `**extra: Any`（该函数唯一允许的改动，旧调用不变）。
- 投递范围 = 当时打开着的会话 socket（`_push_global_event`）。**事件只是加速器**：面板在打开时、`window focus` 时、收到事件时都重新 `getFactStatus`。
- 前端转发：`handlers/index.ts` 注册表与 `onMemoryChanged` 的角标刷新保持不动；chat 组在 `onMemoryChanged` 里**追加一行**
  `window.dispatchEvent(new CustomEvent("ginno:memory-changed", { detail: ev }))`；panel 组在面板内监听 `ginno:memory-changed`。
  不新增事件类型 → `handleDispatch.test.ts` 的 94 用例清单与 `test_event_contract.py` 快照都不需要更新。
- 聊天内提示：`captureFromMessage` 的调用方自己生成 `request_id`；toast 以 HTTP 结果为准。收到 `memory.changed` 且 `session_id == 当前会话`、
  `request_id` 不是自己的 → 给对应回合追加内联标记，不弹 toast：`action == "capture"` 且已落条目 → 「已记住」
  （`[data-testid="msg-remembered"]`）；`action == "capture"` 进待审或 `action == "propose"`（自动提炼 / 别的窗口）且带 `turn_id`
  → 「已加入待审」（`[data-testid="msg-remember-pending"]`）。集成修订：自动变更通知不只处理 capture。
- **聊天有两个记忆入口**（集成修订）：单条「记住」+ 当前会话「立即分析」（`[data-testid="msg-analyze-session-btn"]` →
  `POST …/memory/distill trigger="history"` 只选当前会话；Hindsight 会话不显示，会话记忆 off 禁用）。提示以 HTTP 结果为准：
  进待审的条数 / 没有提炼出内容 / **运行没完成（模型不可用、已有提炼在跑）不报成功** / 被策略拒绝的原因（带「去设置」）。
- **回源到不存在的消息**（集成修订）：按 §6 回落到最新之外，必须明确提示「原始消息已不在历史中……这不是该记忆的原始来源」
  （`chat.remember.sourceMissing`），不能让用户把高亮的最新消息误当成原始来源。

## 6. 消息定位参数（回源）

`SourceRef` → 打开原消息的唯一做法（`locateSource`）：

```ts
export function locateSource(ref: SourceRef): void {
  // message_id 可用 → 直接按 id 滚动高亮；只有 turn_id（旧池样本）→ 用 turn_id 当用户行 id 再试，仍找不到由 chat 组回落到最新
  const target = ref.message_id || ref.turn_id;
  window.dispatchEvent(new CustomEvent("ginno:open-session", { detail: { id: ref.session_id, messageId: target } }));
}
```

- `message_id` 必须**逐字等于** history 投影里的行 `id`（= `TranscriptList` 的 `data-msg-id`）；api 组通过复用 `_messages_to_ui` 保证，不要自己拼。
- `turn_id` = 用户行 `id`（客户端生成的 turnId，服务端 `HumanMessage.id`）。池样本里的 `turn_id` 来自 `ctx.turn_id`（执行 id，自动重试时会变），
  **P1 新数据一律存用户行 id**，不用池样本的 turn_id 做定位。
- 助手消息：一条回合可能有多个助手行（工具分段），`resolve_turn_source(role="assistant")` 取该回合**第一条 id 非空且含文本**的助手行。
- 聊天按钮传参：`session_id = 当前会话 id`；`turn_id = 用户行 m.turnId ?? m.id`，助手行用所属回合的用户行 id（TranscriptList 向消息操作条透传 `turnId`）；
  `role`；`excerpt = 选区文本 || undefined`。

## 7. 测试选择器与用例锚点

| 用途 | 选择器 |
|---|---|
| 面板根（既有） | `[data-testid="agent-memory-panel"][data-agent-id="<id>"]` |
| 实际采集模式行 | `[data-testid="mem-capture-mode"]`（`data-mode="review"`）+ `[data-testid="mem-capture-blocker"]` |
| 有效计数 | `[data-testid="mem-fact-counts"]`（`data-effective data-pending data-conflict data-archived`） |
| 不生效原因列表 | `[data-testid="mem-ineffective-reasons"]`，每行 `[data-reason="superseded"]` |
| 上次提炼 | `[data-testid="mem-last-distill"]`（`data-trigger="idle"`；无则文本「尚未提炼」） |
| 提案卡 | `[data-testid="mem-proposal"][data-kind="conflict"][data-proposal-id="<id>"]`；按钮 `mem-proposal-accept / -reject / -merge / -supersede` |
| 变更记录 | `[data-testid="mem-changes"]`，行 `[data-action="capture"]` |
| 历史多选 | `[data-testid="mem-history-session"][data-session-id="<sid>"]`；`mem-history-distill`、`mem-history-select-visible` |
| 空闲 / 归档配置 | `mem-p1-idle-enabled`、`mem-p1-idle-minutes`、`mem-p1-archive-days`、`mem-p1-config-save` |
| 回源 | 条目内 `[data-testid="mem-source"][data-session-id][data-message-id]` |
| 聊天「记住」 | `[data-testid="msg-remember"][data-turn-id][data-role]`；已记住 `[data-testid="msg-remembered"]`；待审 `[data-testid="msg-remember-pending"]` |
| 聊天「立即分析当前会话」 | `[data-testid="msg-analyze-session"][data-mode]` + `[data-testid="msg-analyze-session-btn"]` |
| 归档提炼开关 / 历史翻页 | `mem-p1-archive-distill`、`mem-history-more` |
| Hindsight 目标选择 | `[data-testid="mem-target-choice"]`，`mem-target-native` / `mem-target-hindsight` |

Python 测试文件归属：core → `tests/unit/test_memory_p1_core.py`；api → `tests/unit/test_memory_p1_api.py`；auto → `tests/unit/test_memory_p1_auto.py`；
chat e2e → `tests/e2e/test_memory_p1_chat.py`（**不得在 `tests/e2e/` 下新建 conftest.py**）。
既有不得回归：`test_memory_scope_isolation.py test_memory_scope_team_isolation.py test_memory_tools.py test_memory_pool.py test_memory_draft.py
test_hindsight_modes.py test_session_scope.py test_event_contract.py test_startup_tasks.py`。

## 8. 分组分工与禁区

| 组 | 负责 | 允许改动 | 禁止 |
|---|---|---|---|
| core | 提炼、提案/审核、侧车持久化、变更记录、`fact_status`、p1_config 读写函数 | `memory/p1_core.py`（新）、`tests/unit/test_memory_p1_core.py`；`memory/store.py` 只许加只读辅助，**不改 frontmatter 格式** | 不碰路由、调度器、前端 |
| api | 历史读取、定位、全部 P1 路由与错误码 | `api/agent_memory_p1.py`（新）、`memory/p1_history.py`（新）、`api/memory.py`（+1 行 include + `_notify_memory_changed` 关键字透传）、`api/sessions/meta.py`（如需复用投影只抽函数不改行为）、`tests/unit/test_memory_p1_api.py` | 不实现提炼逻辑、不直接写条目（capture 直写只调 `MemoryStore.create`） |
| auto | `effective_policy / idle_state / maybe_idle_distill / maybe_archive_distill`、`archive_after_days` 保管、调度接线、**回合循环**（`queue_auto_turn / drain_auto_turns / recover_auto_turns`） | `memory/p1_auto.py`（新）、`memory/capture.py`（`queue_auto_turn` / 采集证明）、`scheduler.py` / `maintenance.py`（各只加一个调用点）、`tests/unit/test_memory_p1_auto.py`、`tests/unit/test_memory_p1_auto_loop.py`、`tests/unit/test_startup_tasks.py`（登记启动任务时） | 自身不接受提案、不直写条目：自动写入全部委托 `p1_core.automate_turns`（§2.4），逐条核验最新许可与采集证明 |
| panel | 设置页：状态卡、提案审核、变更记录、历史多选提炼、P1 配置、回源；客户端函数 | `apps/web/src/lib/api/memoryP1.ts`（追加）、`components/settings/AgentMemoryPanel.tsx` 或其子目录、i18n 文案文件、对应 `*.test.tsx` | 不改 chat 组件、不改 handlers 注册表 |
| chat | 消息「记住」按钮与结果提示、Hindsight 目标选择、回源监听、`ginno:memory-changed` 转发 | `components/chat/stream/TranscriptList.tsx`、消息操作条组件（新/改）、`handlers/03-store-reload.ts`（+1 行）、`tests/e2e/test_memory_p1_chat.py` | 不改设置页、不改契约类型 |

跨组共享只有：`p1_contract.py`、`memoryP1.ts` §3.1 部分、本文。改它们 = 改契约，须在同一 PR 里更新 `test_memory_p1_contract.py`。

**数据目录**（core 组建，均在 Ginno 数据目录的 `agents/<id>/.memory/` 下，随 `MemoryStore.work_dir` 解析）：

| 文件 | 内容 | 写者 |
|---|---|---|
| `p1-config.json` | `MemoryP1Config` | core（`set_p1_config`），auto 读 |
| `p1/entries.json` | `{entry_id: {kind, state, dedupe_key, sources, reason, reason_ref, archived_at, last_used}}` | core |
| `p1/proposals.json` | `{proposal_id: Proposal}` | core |
| `p1/runs.json` | `{idempotency_key: {run_id, at, trigger, samples, proposal_ids, skipped}}` | core |
| `p1/changes.jsonl` | 追加式 `ChangeRecord` | core |
| `p1/archived-done.json` | `{session_id: run_id}` | auto |

条目正文仍在 `memory/<entry_id>.md`（`MemoryStore`，唯一权威）；侧车只是 P1 字段。条目被 `MemoryStore.delete` 打墓碑后，
`list_facts` 读取时顺手丢掉对应侧车记录（惰性 GC，不单独起任务）；`entries.json` 里指向墓碑的 id 不得再出现在任何响应里。

## 9. 已知取舍与待定

1. **助手回复的「记住」**：允许 `role:"assistant"`，条目 `actor` 仍记 `"user"`（是用户决定记住的），`SourceRef.role` 保留 `assistant` 供面板标注。
2. **`hindsight_choose_target` 用 409 而非 3xx**：客户端封装把 3xx 当重定向，409 与既有 `memory_changed` 一致。
3. **全局 `KnowledgeConfig.capture=false` 时聊天「记住」也被拒**（`capture_off`）：全局开关是总闸，不绕；面板用 `mem-capture-blocker` 提示去哪里打开。
4. **`archive_after_days` 默认 0**：自动归档条目会让「为什么没生效」更难解释，P1 默认关，由用户显式开。
5. **池样本的来源证据**（集成修订，取代原「没有 message_id」）：finalize 调 `capture_turn(..., user_message_id=ctx.ui_turn_id,
   user_text=ctx.turn_text)` 时，样本带 `user_message_id / user_text / capture_proof`，并写会话级 `p1/capture-evidence.json`；
   自动提炼只按它配对（红线 13）。升级前的旧样本没有证据：空闲任务跳过并保留样本。原始说明：
   从池提炼的提案 `sources[].message_id = null`，回源退化为按 `turn_id` 定位（§6）。给 `append_to_pool` 补 `turn_id/message_id` 属于范围外改动，由 api/core 组另提，不强制。
6. **`turn_not_found` 与 `session_not_found` 的边界**：会话存在但不是本人的 → `session_not_found`（404），不返回 `not_personal_session`；只有**已通过本人身份核验**的团队会话才返回 `not_personal_session`（403）。实践中 own_sessions 不列团队会话，所以后者主要防直调。
