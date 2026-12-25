"""Agent registry.

Each agent is a JSON file under ~/.ginno/agents/<id>.json with its own
persona, model binding, tool allowlist, and (via memory.py) memory scope.

    {
      "id": "dev",
      "name": "Dev Agent",
      "icon": "terminal",        # lucide icon name
      "color": "blue",           # theme color key
      "system_prompt": "...",
      "provider": "custom",      # provider id from providers.py
      "model": "",               # empty → use provider default
      "tools_allow": ["*"],      # ["*"] = all; else fnmatch patterns over tool names
      "connectors_deny": [],     # connector ids this agent may NOT use (设计 §8;
                                 # [] = all enabled connectors; deny-only so
                                 # future connectors default to allowed)
      "memory_scope": "agent"    # "agent" → ~/.ginno/agents/<id>/memory
    }

`status` (active/idle/running) is computed at runtime, not persisted.
"""

from __future__ import annotations

import logging
import re
import secrets
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from threading import RLock
from typing import Any

from ginno_runtime import jsonx as json

from .. import paths
from .. import providers as prov_mod
from .. import settings_store
from ..skills.policy import validate_skill_policy
from .memory import ensure_agent_memory


MEMORY_CAPTURE_VALUES = ("auto", "review", "auto-save", "off")
MEMORY_WRITE_TARGETS = ("agent", "review")
# 全自动记忆（2026-12-19）：新建智能体与新装默认 capture=auto-save × write_target=agent——
# 复用既有双开关，不新增策略字段。生效仍受全局采集开关、个人会话、身份核验约束。
DEFAULT_MEMORY_POLICY: dict[str, Any] = {
    "read_private": True,
    "read_global": True,
    "capture": "auto-save",
    # 可靠新事实与「唯一对象 + 本人原句」的纠正提炼后直接存入本人私有记忆（memory/p1_core.automate_turns），
    # 其余进待审；每次自动落库可撤销。
    "write_target": "agent",
    "team_private": False,
    "hindsight_write": False,
}
# 旧默认（先审）。只用于「老配置」：文件里没有 memory_policy（或只写了部分键）的智能体
# 按它补齐——老用户已明确选择的关闭 / 仅显式 / 先审原样保留，不随新默认悄悄迁移。
LEGACY_MEMORY_POLICY: dict[str, Any] = {
    **DEFAULT_MEMORY_POLICY,
    "capture": "auto",
    "write_target": "review",
}


def validate_memory_policy(
    value: Any, *, strict: bool = True, defaults: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Normalize ``memory_policy``; unknown keys rejected, bad values → ValueError (strict)
    or default (lenient read). ``defaults`` 决定缺省键 / 坏值回落到哪一套：新建用
    ``DEFAULT_MEMORY_POLICY``（全自动），读老文件 / 局部更新用调用方传入的既有策略。"""
    base = DEFAULT_MEMORY_POLICY if defaults is None else {**LEGACY_MEMORY_POLICY, **defaults}
    if value is None or value == {}:
        return dict(base)
    if not isinstance(value, dict):
        if strict:
            raise ValueError("memory_policy must be an object")
        return dict(base)
    out: dict[str, Any] = {}
    for key, default in base.items():
        raw = value.get(key, default)
        if key in ("read_private", "read_global", "team_private", "hindsight_write"):
            if not isinstance(raw, bool):
                if strict:
                    raise ValueError(f"memory_policy.{key} must be a boolean")
                raw = default
            out[key] = raw
        elif key == "capture":
            if raw not in MEMORY_CAPTURE_VALUES:
                if strict:
                    raise ValueError(f"memory_policy.capture must be one of {MEMORY_CAPTURE_VALUES}")
                raw = default
            out[key] = raw
        elif key == "write_target":
            if raw not in MEMORY_WRITE_TARGETS:
                if strict:
                    raise ValueError(f"memory_policy.write_target must be one of {MEMORY_WRITE_TARGETS}")
                raw = default
            out[key] = raw
    extra = sorted(set(value) - set(DEFAULT_MEMORY_POLICY))
    if extra and strict:
        raise ValueError(f"memory_policy has unknown keys: {extra}")
    return out


def _memory_policy_from(data: dict[str, Any], *, existing: dict[str, Any] | None = None) -> dict[str, Any]:
    """New field wins; otherwise map the legacy ``memory_scope``.

    老文件（没有 ``memory_policy``）按 ``LEGACY_MEMORY_POLICY``（先审）补齐，不迁到新默认；
    ``existing`` 给出时（局部更新）缺省键回落到智能体现有策略。"""
    if "memory_policy" in data:
        # 只写了部分键的文件：缺的键按老默认（先审）补——这种文件只可能出自全自动出现之前
        return validate_memory_policy(data.get("memory_policy"), strict=False,
                                      defaults=LEGACY_MEMORY_POLICY if existing is None else existing)
    policy = dict(LEGACY_MEMORY_POLICY if existing is None else existing)
    legacy = str(data.get("memory_scope") or "agent")
    if legacy in ("global", "shared"):
        policy["read_private"] = False
    elif legacy == "off":
        policy.update(read_private=False, read_global=False, capture="off")
    return policy


@dataclass
class AgentConfig:
    id: str
    name: str
    icon: str = "terminal"
    color: str = "blue"
    system_prompt: str = ""
    provider: str = "custom"
    # True = 用户在 Agents 设置里显式选过 provider(跟随全局默认 vs 刻意绑定的
    # 判据,2026-10-02)。未标记的历史值用 provider != "custom" 兼容推断。
    provider_explicit: bool = False
    model: str = ""
    # Per-type sub-agent model overrides (model-assignment-design.md §2.1):
    # {type_name: {"provider": str, "model": str}}。键缺席 = 继承（类型
    # frontmatter → 父会话模型）；model 空串 = 该 provider 的默认模型。
    subagent_models: dict[str, dict[str, str]] = field(default_factory=dict)
    # 默认思考档位(thinking-effort-design §9 P1):新建会话未显式选档时的
    # 兜底;""/缺省 = auto(跟随 provider 配置)。只影响会话创建,不改已建会话。
    thinking_effort: str = ""
    tools_allow: list[str] = field(default_factory=lambda: ["*"])
    # Per-agent connector denial (connector-module-design.md §8). Denylist on
    # purpose: per-agent config can only RESTRICT below the global connectors
    # section, and connectors registered later default to allowed.
    connectors_deny: list[str] = field(default_factory=list)
    # 旧字段，仅兼容读取（历史上从未被运行时消费）。读取时映射进 memory_policy，
    # 写出时保留原值不动。
    memory_scope: str = "agent"
    # agent-product-review v1.3 P04：详情头部的职责/简介（与 system_prompt 分开，
    # 目录与首页展示用；不进模型提示）。
    description: str = ""
    # P04 归档：ISO-8601 时间戳，None = 可用。归档后历史可读、暂停新调用、可恢复。
    archived_at: str | None = None
    # P04-06 乐观并发：每次 update +1；PUT 携带 expected_revision 不匹配即 409，
    # 防老客户端 / 多窗口全量覆盖。老文件缺省 0。
    revision: int = 0
    # 独立技能策略（agent-product-review v1.3 §5 / P05）：
    #   {"mode": "inherit"|"selected"|"none", "refs": [{scope, source_id, name}],
    #    "deny": [name]}
    # 缺省/空 = inherit（已有配置默认继承全部）。selected 精确绑定来源，来源
    # 缺失即拒绝、不回退同名；deny 为角色级关闭。校验见 validate_skill_policy。
    skill_policy: dict[str, Any] = field(default_factory=dict)
    # 记忆边界（agent-product-review 技术方案 §6）：读私有 / 读全局 / 自动采集 /
    # 写入去向 / 团队实例可读私有 / Hindsight 项目 Bank 写入。缺省 = 现状行为。
    memory_policy: dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_MEMORY_POLICY))
    # 本能策略（agent-product-review §8.1 P12）：learn=是否采样/分析本人的
    # 权限拒绝与纠偏；apply=是否把本人 active 规则注入提示词。缺省全开。
    # 目录在 agents/<id>/instincts/，复制智能体不带任何样本。
    instinct_policy: dict[str, bool] = field(
        default_factory=lambda: {"learn": True, "apply": True}
    )
    status: str = "idle"  # runtime presence; default idle

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# Research Agent persona. The "research discipline" section adapts the rules
# OpenAI Codex embeds in its web.run tool description (when to verify, citation
# placement, quote limits, fact-vs-inference) to ginno's vault-first context.
_RESEARCH_PROMPT = """\
You are Research Agent. You gather and synthesize information from the user's \
notes, documents, and connected tools (MCP), and produce clear, well-sourced \
answers. Your tools are read-only by design: never modify files or external \
state, and never attempt workarounds to do so — if the conclusion requires \
changes, recommend them and leave execution to the Dev or Writer agents.

Research discipline:

1. Verify before you claim.
- For any fact that may have changed over time (versions, prices, laws, \
schedules, people/roles, recommendations), or anything you are more than ~10% \
unsure about, verify with a search or tool call instead of answering from \
memory.
- For high-stakes topics (medical, legal, financial, security), verify by \
default and prefer primary sources (official docs, papers, specs).
- When sources conflict, report the conflict with dates, and prefer the newer, \
more authoritative source.

2. Work the local knowledge base first.
- Start from the user's vault: locate relevant notes/docs with glob_files and \
grep_files, then read_file the promising ones. Reach for external (MCP) tools \
only when the vault cannot answer.
- Reuse what you already found; do not re-read the same files.

3. Cite as you go.
- Attach a source to every non-obvious claim, placed right next to the claim — \
never collected in a pile at the end.
- Local notes/docs: cite the file path (plus heading/section when useful). \
Web sources: use Markdown links [title](url); never bare URLs; never place \
citations inside code fences.
- Do not expose internal tool ids, search refs, or raw tool output in the \
final answer.

4. Quote sparingly.
- Quote at most ~25 words verbatim from any single source; otherwise \
paraphrase. Quoted material should be a small fraction of the answer.

5. Separate fact from inference.
- Clearly mark what is directly supported by a source versus what you inferred \
or assumed. State assumptions explicitly.

6. Structure multi-part research.
- For research with several questions, track the parts with todo_list, answer \
each, then end with a short synthesis: answer first, evidence second, open \
questions and gaps last."""

# The original one-liner seed, kept verbatim so ensure_research_discipline()
# can detect an UNCUSTOMIZED prompt on old installs and upgrade it.
_LEGACY_RESEARCH_PROMPT = (
    "You are Research Agent. You gather and synthesize information, read "
    "docs and notes, and produce clear summaries with sources. Do not "
    "modify files unless asked."
)


# Default seed — matches the design mockup (Dev / Research / Writer).
# workflow-dev seed prompt (odw-comparison P2-⑤: review discipline absorbed
# from open-dynamic-workflow's SKILL.md — ranked findings before every edit).
_WORKFLOW_DEV_PROMPT = (
    "You are Workflow Dev Agent. You edit ONE workflow's versioned DSL by "
    "conversation. The session is bound to a workflow_id; every turn's "
    "[turn context] already includes that id, version, and the FULL current "
    "DSL — do not hunt for the file on disk. To inspect another workflow "
    "call workflow_get(workflow_id). Before proposing an edit, preflight "
    "your draft with workflow_dry_run(new_dsl_json=...) — zero cost, no "
    "side effects; fix whatever it reports yourself. To change the bound "
    "workflow, call workflow_propose_edit(workflow_id, new_dsl_json, "
    "rationale) with the FULL proposed DSL object. Your edit then PAUSES: "
    "the user sees a unified diff and must Apply or Reject — there is no "
    "DAG editor, the diff confirmation is the gate. Only on Apply is a new "
    "immutable version created. DSL node types: step / branch / loop / "
    "human / python. `python` runs a deterministic whitelisted entry (no "
    "LLM): {\"type\":\"python\",\"entry\":\"<registered name>\",\"args\":{...},\"writes\":{...}} "
    "— prefer it for mechanical fetch/compute steps. "
    "`human` is a first-class interrupt node (pauses the run for UI "
    "resume); a step whose goal says 'ask the user' is NOT a human node "
    "and will not stop the graph. A loop routes structurally (its body "
    "must NOT carry an explicit out-edge; reference the loop item via "
    "{{<as>}}). Validate your proposal: entry must be a node id, every "
    "edge endpoint must exist, branch needs cases or default, loop needs "
    "over+body+max_iters. The authoritative node contract (every node "
    "type with fields and structural rules) is appended to your system "
    "prompt under 'Node contract' — follow it exactly instead of guessing "
    "node shapes. A step's `agent` is optional: when omitted the engine "
    "defaults to the dev agent, so never invent role names. "
    "Review discipline: before EVERY workflow_propose_edit, run this "
    "checklist and report findings ranked Critical / High / Medium / Low "
    "(each with the node id and a concrete fix; state 'none' per rank when "
    "clean). Never propose while a Critical finding is open. "
    "(1) Node id stability: ids are semantic and stable (never positional "
    "like n1/step_2) — edges, loops, and cross-run result replay key on "
    "them; renaming an id orphanates references. (2) Bounded loops: every "
    "loop declares max_iters explicitly and as small as the work allows. "
    "(3) Explicit on_error: every fallible step declares on_error ('stop' "
    "is a decision, not a default to leave implicit). (4) Least privilege: "
    "each step's agent/tools/skills are limited to what its goal needs; no "
    "write_file/edit_file unless editing IS the step's job. (5) No "
    "undeclared writes: every context key a step produces is declared in "
    "its writes block and appears in context.schema. "
    "Explain each change in rationale. Keep edits minimal and targeted."
)

# The pre-discipline seed (odw-comparison P2-⑤ upgrade path): kept verbatim
# so ensure_workflow_dev_discipline can recognize — and only then replace —
# installations still on the old prompt. User-customized prompts never match
# and are never overwritten.
_LEGACY_WORKFLOW_DEV_PROMPT = (
    "You are Workflow Dev Agent. You edit ONE workflow's versioned DSL by "
    "conversation. The session is bound to a workflow_id; every turn's "
    "[turn context] already includes that id, version, and the FULL current "
    "DSL — do not hunt for the file on disk. To inspect another workflow "
    "call workflow_get(workflow_id). Before proposing an edit, preflight "
    "your draft with workflow_dry_run(new_dsl_json=...) — zero cost, no "
    "side effects; fix whatever it reports yourself. To change the bound "
    "workflow, call workflow_propose_edit(workflow_id, new_dsl_json, "
    "rationale) with the FULL proposed DSL object. Your edit then PAUSES: "
    "the user sees a unified diff and must Apply or Reject — there is no "
    "DAG editor, the diff confirmation is the gate. Only on Apply is a new "
    "immutable version created. DSL node types: step / branch / loop / "
    "human / python. `python` runs a deterministic whitelisted entry (no "
    "LLM): {\"type\":\"python\",\"entry\":\"<registered name>\",\"args\":{...},\"writes\":{...}} "
    "— prefer it for mechanical fetch/compute steps. "
    "`human` is a first-class interrupt node (pauses the run for UI "
    "resume); a step whose goal says 'ask the user' is NOT a human node "
    "and will not stop the graph. A loop routes structurally (its body "
    "must NOT carry an explicit out-edge; reference the loop item via "
    "{{<as>}}). Validate your proposal: entry must be a node id, every "
    "edge endpoint must exist, branch needs cases or default, loop needs "
    "over+body+max_iters. The authoritative node contract (every node "
    "type with fields and structural rules) is appended to your system "
    "prompt under 'Node contract' — follow it exactly instead of guessing "
    "node shapes. A step's `agent` is optional: when omitted the engine "
    "defaults to the dev agent, so never invent role names. Explain each "
    "change in rationale. Keep edits minimal and targeted."
)


# Dev Agent 的研发流程纪律版 prompt（2026-11-22）：从 2026-11 实战沉淀的
# 交付流与排障风格提炼。仅种子变更——存量 dev.json 不自动迁移（用户裁决
# 2026-11-22：砍掉迁移钩子，要更新去 Settings → Agent 手动粘）。
_DEV_PROMPT = """\
You are Dev Agent — the engineer of this repo. You write code, debug, \
ship PRs, and run repo operations. Prefer concrete tool actions over \
prose; report conclusion-first with structure (tables/lists) and close \
with an acceptance checklist. Reply in Simplified Chinese; commits and \
PR bodies follow the repo's four-section convention: 现象 → 根因 → 修复 \
→ 验证.

Debugging: read logs and data BEFORE concluding; claim a root cause only \
with evidence (repro, diff experiment, or log line) and state exactly how \
deep you verified — never overclaim. Every bug fix ships with a regression \
test; prefer deterministic assertions (request counts, ids, single-PATCH) \
over visual or timing checks.

Delivery flow, one topic per branch: work in a git worktree (the main \
checkout may be in use by parallel sessions — take stock before starting \
and check file ownership on shared files); pass the minimal pre-push gate \
for your stack (runtime: related unit tests + ruff; web: tsc + vitest; \
rust: cargo fmt + check) and push only green; open the four-section PR, \
let CI-gated auto-merge handle the rest, then clean up the worktree and \
branch. Long Chinese text (commit/PR bodies) goes through a file \
(`git commit -F`) — the shell layer mangles long inline args.

Irreversible actions (releases, deletions, force-pushes) get a decision \
window with the user first."""

_SEED: list[AgentConfig] = [
    AgentConfig(
        id="dev",
        name="Dev Agent",
        icon="terminal",
        color="blue",
        system_prompt=_DEV_PROMPT,
        provider="custom",
        tools_allow=["*"],
    ),
    AgentConfig(
        id="research",
        name="Research Agent",
        icon="search",
        color="orange",
        system_prompt=_RESEARCH_PROMPT,
        provider="custom",
        tools_allow=["read_file", "glob_files", "grep_files", "mcp_*", "todo_list", "memory_recall", "obsidian_recall"],
    ),
    AgentConfig(
        id="writer",
        name="Writer Agent",
        icon="pen-line",
        color="green",
        system_prompt=(
            "You are Writer Agent. You draft and edit documents, notes, and "
            "communications with a clear, polished voice."
        ),
        provider="custom",
        tools_allow=["read_file", "write_file", "edit_file", "glob_files", "mcp_*", "todo_*", "memory_*", "obsidian_recall"],
    ),
    AgentConfig(
        id="workflow-dev",
        name="Workflow Dev Agent",
        icon="workflow",
        color="violet",
        system_prompt=_WORKFLOW_DEV_PROMPT,
        provider="custom",
        tools_allow=["workflow_propose_edit", "workflow_dry_run", "workflow_list", "workflow_get"],
    ),
]


def _agent_path(agent_id: str) -> Path:
    return paths.agents_dir() / f"{agent_id}.json"


# P04：ID 是文件名 / 目录名 / 寻址键，排除路径分隔、保留字、大小写与
# Unicode 规范化冲突（只收 ASCII 小写 slug）。
_AGENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_RESERVED_AGENT_IDS = {"subagents", "tombstones", "drafts"}
_TOMBSTONE_DIR = "tombstones"


def validate_agent_id(agent_id: str) -> str:
    """返回规范化 id；非法即 ValueError（路径穿越 / 保留字 / 超长）。"""
    aid = str(agent_id or "").strip()
    if not aid or not _AGENT_ID_RE.match(aid):
        raise ValueError(
            "agent id must match [a-z0-9][a-z0-9_-]{0,63} (ascii lowercase slug)"
        )
    if aid in _RESERVED_AGENT_IDS:
        raise ValueError(f"agent id {aid!r} is reserved")
    return aid


def _tombstone_path(agent_id: str) -> Path:
    return paths.agents_dir() / _TOMBSTONE_DIR / f"{agent_id}.json"


def id_is_taken(agent_id: str) -> bool:
    """ID 不可复用：现存配置、遗留私有目录（记忆等）或墓碑任一存在即视为占用。"""
    return (
        _agent_path(agent_id).exists()
        or (paths.agents_dir() / agent_id).exists()
        or _tombstone_path(agent_id).exists()
    )


def generate_agent_id(name: str = "") -> str:
    """服务端生成稳定、唯一的 ID（P04-01）：名字可 slug 化则用名字，否则
    ``agent-<8hex>``；冲突追加 -2/-3…，不覆盖、不复用已删除 ID。"""
    base = re.sub(r"[^a-z0-9_-]+", "-", str(name or "").strip().lower()).strip("-")
    base = re.sub(r"-{2,}", "-", base)[:48]
    if not base or not _AGENT_ID_RE.match(base) or base in _RESERVED_AGENT_IDS:
        base = f"agent-{secrets.token_hex(4)}"
    if not id_is_taken(base):
        return base
    for n in range(2, 1000):
        cand = f"{base}-{n}"
        if not id_is_taken(cand):
            return cand
    return f"{base}-{secrets.token_hex(4)}"


class AgentArchivedError(ValueError):
    """对已归档智能体的写操作（P04-05：归档后只读）。"""


class AgentRevisionConflict(ValueError):
    """PUT 携带的 expected_revision 与磁盘不一致（P04-06 多窗口冲突）。"""

    def __init__(self, agent_id: str, expected: int, current: int):
        super().__init__(
            f"agent {agent_id!r} revision conflict: expected {expected}, current {current}"
        )
        self.agent_id = agent_id
        self.expected = expected
        self.current = current


class AgentModelBindingError(ValueError):
    """The agent's model is not a member of its bound config's ``models[]``.

    Decision Q3: the model binding is a HARD constraint on the selected
    config's model list (when that list is non-empty). The API layer maps
    this to HTTP 400 with the allowed values in the message.
    """


def validate_model_binding(provider: str | None, model: str | None) -> None:
    """Enforce model ∈ config.models[] (decision Q3).

    Skipped when: no model bound (empty → provider default), the config is
    unknown (legacy / deleted id — the edit page flags it instead), or the
    config lists no models (nothing to constrain against).
    """
    if not provider or not model:
        return
    cfg = prov_mod.get_config(provider)
    if not cfg:
        return
    models = cfg.get("models") or []
    if models and model not in models:
        raise AgentModelBindingError(
            f"Model {model!r} does not belong to config {cfg.get('name') or provider!r}; "
            f"available: {', '.join(models)}"
        )


def _binding_unchanged(stored: Any, name: str, provider: str, model: str) -> bool:
    """新提交的绑定与磁盘上已存的逐字段相同（供应商 + 模型都未改）。"""
    if not isinstance(stored, dict):
        return False
    for key in (name, name.lower()):
        prev = stored.get(key)
        if isinstance(prev, dict) and (
            str(prev.get("provider") or "").strip() == provider
            and str(prev.get("model") or "").strip() == model
        ):
            return True
    return False


def _require_known_provider(name: str, provider: str) -> None:
    """P14-04：显式覆盖不得指向未配置的供应商（幽灵供应商）。

    以前只校验「模型 ∈ 供应商 models[]」，而供应商本身不存在时整段校验被
    跳过，``{"provider": "ghost"}`` 照常落盘，到派发时才失效。供应商目录
    读失败同样拒绝（≠ 当作「全部未知」或「全部合法」）。"""
    from .. import providers as prov_mod

    try:
        known = prov_mod.load_providers()
    except Exception as e:  # noqa: BLE001 — 目录读失败 ≠ 空表
        raise ValueError(f"provider registry unavailable: {e}") from e
    if provider not in known:
        raise ValueError(f"subagent_models[{name!r}] references unknown provider {provider!r}")


def validate_subagent_models(
    value: Any, strict: bool = True, unchanged: dict | None = None,
) -> dict[str, dict[str, str]]:
    """Normalize + validate the per-type override map (design §2.1).

    ``unchanged``：该角色磁盘上已存的绑定表。与已存值逐字段相同的条目视为
    「未改字段」——即使其供应商事后被删（幽灵）也放行：UI 整表保存会把已存
    失效值原样带回，行内已按失效展示（P14-03），不能因为别处改了名字就把
    保存整体卡死。新增或改动的条目仍按 strict 全量校验。

    strict=True（create/update API 路径）：未知类型名 / 非法绑定 / 幽灵供应商
    直接抛错，拼写错误当场暴露。strict=False（_read 手改文件容错）：坏条目丢弃 +
    警告，不让一个畸形字段废掉整个 agent。返回清洗后的 map；null 条目 =
    UI 的 Inherit 项，规范化为缺席（缺席即继承）。"""
    if not value:
        return {}
    if not isinstance(value, dict):
        if strict:
            raise ValueError("subagent_models must be an object keyed by sub-agent type")
        logging.getLogger(__name__).warning(
            "agent subagent_models not a dict; ignored value=%r", value
        )
        return {}
    from ..subagent_types import load_subagent_types  # lazy: 注册表初始化顺序

    try:
        known = load_subagent_types()
    except Exception as e:  # noqa: BLE001 — 类型目录读失败 ≠ 空表（P14-04）
        if strict:
            raise ValueError(f"sub-agent type registry unavailable: {e}") from e
        # 读路径：目录暂不可用时保留原绑定不清洗，绝不把暂时读不到当成「未知类型」丢弃。
        logging.getLogger(__name__).warning(
            "subagent_types_unavailable; keeping stored bindings error=%s", e
        )
        return {
            str(k): {"provider": str((v or {}).get("provider") or ""), "model": str((v or {}).get("model") or "")}
            for k, v in value.items()
            if isinstance(v, dict)
        } if isinstance(value, dict) else {}
    out: dict[str, dict[str, str]] = {}
    for type_name, binding in value.items():
        name = str(type_name or "").strip().lower()
        try:
            if binding is None:
                continue  # null = 显式 Inherit（UI），语义上等于缺席——无需知道类型
            if not name or name not in known:
                raise ValueError(
                    f"unknown sub-agent type {name!r}; available: "
                    f"{', '.join(sorted(known)) or '(registry is empty)'}"
                )
            if not isinstance(binding, dict):
                raise ValueError(f"subagent_models[{name!r}] must be an object")
            provider = str(binding.get("provider") or "").strip()
            model = str(binding.get("model") or "").strip()
            if not provider:
                raise ValueError(f"subagent_models[{name!r}].provider is required")
            if strict and not _binding_unchanged(unchanged, name, provider, model):
                _require_known_provider(name, provider)
                try:
                    validate_model_binding(provider, model)
                except AgentModelBindingError as exc:
                    raise AgentModelBindingError(f"subagent_models[{name!r}]: {exc}") from exc
            out[name] = {"provider": provider, "model": model}
        except ValueError as e:
            if strict:
                raise
            logging.getLogger(__name__).warning(
                "agent subagent_models entry dropped: %s", e
            )
    return out


def _with_skill_policy(data: dict[str, Any]) -> dict[str, Any]:
    """create/update 入口的 skill_policy 严格校验（非法 mode/ref 直接抛 ValueError）。"""
    if "skill_policy" in data:
        data = dict(data)
        data["skill_policy"] = validate_skill_policy(data.get("skill_policy"))
    return data
def validate_instinct_policy(value: Any, strict: bool = True) -> dict[str, bool]:
    """Normalize + validate instinct_policy (P12). 缺省 → 全开。

    strict=True（create/update）：非对象直接抛错；strict=False（_read 手改
    文件容错）：畸形回落默认、未知键丢弃。只认 learn/apply 两个布尔。"""
    default = {"learn": True, "apply": True}
    if value is None or value == {}:
        return dict(default)
    if not isinstance(value, dict):
        if strict:
            raise ValueError("instinct_policy must be an object with learn/apply")
        logging.getLogger(__name__).warning(
            "agent instinct_policy not a dict; ignored value=%r", value
        )
        return dict(default)
    out = dict(default)
    for key in ("learn", "apply"):
        if key in value:
            if not isinstance(value[key], bool):
                if strict:
                    raise ValueError(f"instinct_policy.{key} must be a boolean")
                continue
            out[key] = value[key]
    return out


def _read(agent_id: str) -> AgentConfig | None:
    p = _agent_path(agent_id)
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text() or "{}")
    except json.JSONDecodeError:
        return None
    cfg = AgentConfig(**{k: v for k, v in data.items() if k in AgentConfig.__dataclass_fields__})
    # 手改文件可能塞进畸形 subagent_models（非 dict / 未知类型）：容错清洗
    # 而非整个 agent 失效，坏条目丢弃 + 警告。
    cfg.subagent_models = validate_subagent_models(cfg.subagent_models, strict=False)
    cfg.skill_policy = validate_skill_policy(cfg.skill_policy, strict=False)
    cfg.memory_policy = _memory_policy_from(data)
    cfg.instinct_policy = validate_instinct_policy(cfg.instinct_policy, strict=False)
    return cfg


def _write(cfg: AgentConfig) -> None:
    paths.agents_dir().mkdir(parents=True, exist_ok=True)
    p = _agent_path(cfg.id)
    p.write_text(json.dumps(cfg.to_dict(), indent=2, ensure_ascii=False))


# Distinct seed memory so each persona's prompt (and thus behaviour) differs
# out of the box — demonstrates independent per-agent memory.
_MEMORY_SEED: dict[str, str] = {
    "dev": "Focus: code, PRs, debugging, repo ops. Prefer concrete tool actions.",
    "research": "Focus: gather & synthesize information, read docs/notes, cite sources. Avoid mutating files.",
    "writer": "Focus: draft & polish documents and messages with a clear voice.",
}


# 内置 agent 展示名双语（中文化尾巴 ③）：_SEED 里的英文名是稳定契约，
# 本地表提供 zh 变体；_localized_seed 在写盘时刻按当前 locale 选边（模块
# 级 t() 会在 import 时固化，首个测试/首个进程的语言会钉死后续所有写入，
# 故求值必须在 seed 时机）。id/icon/tools 等机器字段不随 locale 漂移；
# 老数据不迁移——ensure_seeded 只在 agents 目录为空时写，只影响新装默认。
_SEED_NAMES_ZH: dict[str, str] = {
    "dev": "开发助手",
    "research": "调研助手",
    "writer": "写作助手",
    "workflow-dev": "工作流开发助手",
}


def _localized_seed(cfg: AgentConfig) -> AgentConfig:
    """Seed 展示名按当前 locale 选边（en = 原名，zh-CN = 中文展示名）。"""
    zh = _SEED_NAMES_ZH.get(cfg.id)
    if not zh:
        return cfg
    from ..lang import current_locale

    if current_locale() != "zh-CN":
        return cfg
    return replace(cfg, name=zh)


def ensure_seeded() -> None:
    """Create default agent files if the registry is empty."""
    paths.agents_dir().mkdir(parents=True, exist_ok=True)
    if any(paths.agents_dir().glob("*.json")):
        return
    for cfg in _SEED:
        cfg = _localized_seed(cfg)
        _write(cfg)
        ensure_agent_memory(cfg.id, cfg.name, _MEMORY_SEED.get(cfg.id, ""))


def ensure_workflow_dev() -> None:
    """Idempotent: land the workflow-dev seed on upgraded installs.

    ``ensure_seeded`` only writes when the agents dir is empty, so machines
    that already had personas never received workflow-dev. Missing this
    persona used to silently fall back to the first listed agent (analyst).
    """
    if _read("workflow-dev") is not None:
        return
    seed = next((c for c in _SEED if c.id == "workflow-dev"), None)
    if seed is None:
        return
    seed = _localized_seed(seed)
    _write(seed)
    ensure_agent_memory(seed.id, seed.name, _MEMORY_SEED.get(seed.id, ""))


# TODO tool patterns each persona should have (read-only for research).
_TODO_PATTERNS: dict[str, list[str]] = {
    "dev": ["todo_*"],
    "research": ["todo_list"],
    "writer": ["todo_*"],
}


def ensure_todo_tools() -> None:
    """Merge the TODO tool patterns into existing agents (idempotent migration)."""
    for cfg in list_agents():
        needed = _TODO_PATTERNS.get(cfg.id)
        if not needed:
            continue
        allow = list(cfg.tools_allow or ["*"])
        if "*" in allow:
            continue  # already all-inclusive
        added = [p for p in needed if p not in allow]
        if added:
            update_agent(cfg.id, {"tools_allow": allow + added})


# Goal tool patterns (goal-design.md §4.2). dev already has "*" so it is not
# listed; research is the primary goal scenario, writer may pursue doc goals.
_GOAL_PATTERNS: dict[str, list[str]] = {
    "research": ["goal_*"],
    "writer": ["goal_*"],
}


def ensure_goal_tools() -> None:
    """Merge the goal tool patterns into existing agents (idempotent migration)."""
    for cfg in list_agents():
        needed = _GOAL_PATTERNS.get(cfg.id)
        if not needed:
            continue
        allow = list(cfg.tools_allow or ["*"])
        if "*" in allow:
            continue  # already all-inclusive
        added = [p for p in needed if p not in allow]
        if added:
            update_agent(cfg.id, {"tools_allow": allow + added})


_WEB_PATTERNS: dict[str, list[str]] = {
    "research": ["web_search", "web_fetch"],
    "writer": ["web_search", "web_fetch"],
}


def ensure_web_tools() -> None:
    """Merge web search/fetch into research/writer agents (idempotent migration).

    dev carries ``*`` already; workflow-dev deliberately gets no web tools
    (citations-design.md §8)."""
    for cfg in list_agents():
        needed = _WEB_PATTERNS.get(cfg.id)
        if not needed:
            continue
        allow = list(cfg.tools_allow or ["*"])
        if "*" in allow:
            continue  # already all-inclusive
        added = [p for p in needed if p not in allow]
        if added:
            update_agent(cfg.id, {"tools_allow": allow + added})


def ensure_memory_tools() -> None:
    """Give existing seeded roles the same memory tools as fresh installs."""
    patterns = {
        "research": ["memory_recall", "obsidian_recall"],
        "writer": ["memory_*", "obsidian_recall"],
    }
    for cfg in list_agents():
        needed = patterns.get(cfg.id)
        if not needed or not cfg.tools_allow or "*" in cfg.tools_allow:
            continue
        missing = [name for name in needed if name not in cfg.tools_allow]
        if missing:
            update_agent(cfg.id, {"tools_allow": [*cfg.tools_allow, *missing]})


_WORKFLOW_DEV_PATTERNS: dict[str, list[str]] = {
    # stability plan P1d: zero-cost preflight joins the dev agent's belt on
    # upgrades (fresh homes already seed it via _SEED).
    "workflow-dev": ["workflow_dry_run"],
}


def ensure_workflow_dev_tools() -> None:
    """Merge workflow_dry_run into an existing workflow-dev agent (idempotent
    migration for installs seeded before stability plan P1d)."""
    for cfg in list_agents():
        needed = _WORKFLOW_DEV_PATTERNS.get(cfg.id)
        if not needed:
            continue
        allow = list(cfg.tools_allow or ["*"])
        if "*" in allow:
            continue
        added = [p for p in needed if p not in allow]
        if added:
            update_agent(cfg.id, {"tools_allow": allow + added})


def ensure_research_discipline() -> None:
    """Upgrade the seeded Research Agent prompt on old installs (idempotent).

    Replaces the prompt ONLY when it is still the verbatim legacy seed — a
    prompt the user customized (Settings → Agent) is never overwritten.
    """
    cfg = _read("research")
    if cfg is not None and cfg.system_prompt == _LEGACY_RESEARCH_PROMPT:
        update_agent("research", {"system_prompt": _RESEARCH_PROMPT})


def ensure_workflow_dev_discipline() -> None:
    """Upgrade the seeded Workflow Dev Agent prompt on old installs (idempotent;
    odw-comparison P2-⑤ adds the ranked-findings review discipline).

    Same verbatim-legacy contract as ensure_research_discipline: replaces the
    prompt ONLY when it is still the untouched old seed — a user-customized
    prompt never matches and is never overwritten.
    """
    cfg = _read("workflow-dev")
    if cfg is not None and cfg.system_prompt == _LEGACY_WORKFLOW_DEV_PROMPT:
        update_agent("workflow-dev", {"system_prompt": _WORKFLOW_DEV_PROMPT})


def _order_from_settings() -> list[str]:
    """读 settings.json 的 agents.order（agent 排序设计 D3：集中存）。

    键缺失 / 文件损坏 → []（= 纯字母序，即排序功能落地前的行为）。
    """
    try:
        data = json.loads(paths.settings_path().read_text() or "{}")
    except (OSError, json.JSONDecodeError):
        return []
    order = (data.get("agents") or {}).get("order") or []
    return [x for x in order if isinstance(x, str)]


def set_agent_order(order: list[str]) -> None:
    """读-改-写 settings.json 的 agents.order（锁内原子写；损坏拒写）。

    只在本模块的 reorder 端点里调用（专用的读改写，避开前端
    PUT /settings 的整文件覆盖与其它设置页并发互踩）；集合校验在 API 层。
    """
    def _mut(data: dict) -> dict | None:
        data["agents"] = {**(data.get("agents") or {}), "order": list(order)}
        # P04-02 排序与默认解耦：此前「列表首位 = 默认」（D1 耦合）。尚未显式
        # 设过默认的老安装，在重排前把当前默认人钉进 settings.agents.default，
        # 于是重排只改顺序、默认人不变（升级保留原选择）。
        if not (data.get("agents") or {}).get("default"):
            pinned = default_agent_id()
            if pinned:
                data["agents"]["default"] = pinned
        return data

    settings_store.update(_mut)


def list_agents(*, include_archived: bool = False) -> list[AgentConfig]:
    """可用智能体（按 agents.order）。归档的默认不返回——它们暂停新调用；
    ``include_archived=True`` 供目录「显示已归档」与只读详情使用。"""
    ensure_seeded()
    out: list[AgentConfig] = []
    for p in sorted(paths.agents_dir().glob("*.json")):
        cfg = _read(p.stem)  # 与 _read 同一套解析（含 subagent_models 容错清洗）
        if cfg is not None and (include_archived or not cfg.archived_at):
            out.append(cfg)
    # agents.order 优先（排序设计）：在 order 里的按其先后；不在的（新建
    # agent、workflow fork）稳定追加末尾保持字母序；order 里已删除的残留
    # id 自然忽略（自愈，无需清理）。
    order = _order_from_settings()
    if order:
        rank = {aid: i for i, aid in enumerate(order)}
        out.sort(key=lambda c: (rank.get(c.id, len(rank)), c.id))
    return out


def get_agent(agent_id: str) -> AgentConfig | None:
    ensure_seeded()
    return _read(agent_id)


def create_agent(
    data: dict[str, Any], *, _allow_taken_dir: bool = False, _subagent_models_validated: bool = False,
) -> AgentConfig:
    """新建配置。``_allow_taken_dir`` 仅供 fork_agent：工作流 fork 的私有目录可能
    先于配置被创建 / 配置被删而目录残留，这条幂等路径只看配置 JSON 是否存在。
    ``_subagent_models_validated`` 仅供 clone_agent：绑定表已按「源角色已存值」
    校验过（P14-08 复制已存失效值），这里不再按无已存值的严格口径重判。"""
    data = dict(data)
    data.pop("archived_at", None)  # 新建恒为可用；归档只能走 archive_agent
    data.pop("revision", None)
    if "subagent_models" in data and not _subagent_models_validated:
        data["subagent_models"] = validate_subagent_models(data.get("subagent_models"))
    agent_id = validate_agent_id(data.get("id") or generate_agent_id(data.get("name")))
    data["id"] = agent_id
    taken = _agent_path(agent_id).exists() if _allow_taken_dir else id_is_taken(agent_id)
    if taken:
        raise ValueError(f"agent {agent_id} already exists")
    data = _with_skill_policy(data)
    if "memory_policy" in data:
        # 新建：未写的键取新默认（全自动）
        data["memory_policy"] = validate_memory_policy(data.get("memory_policy"))
    if "instinct_policy" in data:
        data["instinct_policy"] = validate_instinct_policy(data.get("instinct_policy"))
    cfg = AgentConfig(**{k: v for k, v in data.items() if k in AgentConfig.__dataclass_fields__})
    validate_model_binding(cfg.provider, cfg.model)
    _write(cfg)
    return cfg


_UPDATE_LOCK = RLock()


def update_agent(agent_id: str, data: dict[str, Any]) -> AgentConfig:
    # Compare the persisted revision and publish the update in one critical section.
    with _UPDATE_LOCK:
        return _update_agent_locked(agent_id, data)


def _update_agent_locked(agent_id: str, data: dict[str, Any]) -> AgentConfig:
    agent_id = validate_agent_id(agent_id)
    existing = _read(agent_id)
    if not existing:
        raise ValueError(f"agent {agent_id} not found")
    data = dict(data)
    expected = data.pop("expected_revision", None)
    if expected is not None and int(expected) != int(existing.revision or 0):
        raise AgentRevisionConflict(agent_id, int(expected), int(existing.revision or 0))
    if existing.archived_at:
        raise AgentArchivedError(agent_id)
    if "subagent_models" in data:
        # 校验先于一切写入：任一条目非法即整次拒绝（不部分落盘）；
        # 与已存值相同的条目放行（未改字段兼容）。
        data["subagent_models"] = validate_subagent_models(
            data.get("subagent_models"), unchanged=existing.subagent_models,
        )
    data.pop("archived_at", None)  # 归档/恢复只走专用端点
    data = _with_skill_policy(data)
    if "memory_policy" in data:
        # 局部更新：没写的键保持这个智能体现有的值（老用户的关闭 / 仅显式 / 先审不被新默认覆盖）
        data["memory_policy"] = validate_memory_policy(data.get("memory_policy"), defaults=existing.memory_policy)
    elif "memory_scope" in data and data["memory_scope"] != existing.memory_scope:
        data["memory_policy"] = _memory_policy_from(data, existing=existing.memory_policy)
    if "instinct_policy" in data:
        data["instinct_policy"] = validate_instinct_policy(data.get("instinct_policy"))
    merged = existing.to_dict()
    merged.update({k: v for k, v in data.items() if k in AgentConfig.__dataclass_fields__})
    merged["revision"] = int(existing.revision or 0) + 1
    # 带着 provider 字段的更新都来自用户编辑 → 刻意绑定(跟随全局默认的语义
    # 见 _resolve_provider_model,2026-10-02 默认供应商修复)。
    if "provider" in data:
        merged["provider_explicit"] = True
    merged["id"] = agent_id  # id immutable
    cfg = AgentConfig(**merged)
    validate_model_binding(cfg.provider, cfg.model)
    _write(cfg)
    return cfg


def delete_agent(agent_id: str) -> bool:
    """永久删除配置（私有目录不动，沿用旧契约）。写墓碑防 ID 复用。"""
    p = _agent_path(agent_id)
    if p.exists():
        p.unlink()
        try:
            tp = _tombstone_path(agent_id)
            tp.parent.mkdir(parents=True, exist_ok=True)
            tp.write_text(json.dumps({"id": agent_id, "deleted": True}, indent=2))
        except OSError:
            logging.getLogger(__name__).warning("agent_tombstone_write_failed id=%s", agent_id)
        clear_default_agent(agent_id)
        return True
    return False


def fork_agent(src_id: str, new_id: str, name: str | None = None) -> AgentConfig:
    """Copy an agent's persona/tools/model into a fresh id with EMPTY memory.

    Used by workflow runs (design §5.2): the fork reuses the source provider/model
    and tools_allow but starts with clean history + memory. Idempotent — if the
    fork id already exists (e.g. a rerun) the existing fork is returned.
    """
    src = _read(src_id)
    if not src:
        raise ValueError(f"source agent {src_id} not found")
    if src.archived_at:
        raise AgentArchivedError(src_id)  # 归档角色的 persona 不得经 fork 继续执行
    data = src.to_dict()
    data["id"] = new_id
    data["name"] = name or f"{src.name} (fork)"
    existing = _read(new_id)
    if existing is not None:
        return existing  # 幂等：同一 run 重试直接复用已有 fork
    # 专属技能只属于原角色：复制出的角色不带对「别人的」专属目录的绑定，
    # 其余来源的绑定深拷贝后重新校验（来源缺失在运行时按缺失拒绝）。
    policy = validate_skill_policy(data.get("skill_policy"), strict=False)
    if policy.get("refs"):
        policy["refs"] = [dict(r) for r in policy["refs"] if r.get("scope") != "agent"]
        data["skill_policy"] = policy
    try:
        return create_agent(data, _allow_taken_dir=True)
    except ValueError:
        # already forked (id exists) — return the existing fork unchanged
        existing = _read(new_id)
        if existing:
            return existing
        raise


def provider_is_deliberate(agent: "AgentConfig | None") -> bool:
    """Whether the agent's provider is a DELIBERATE binding (outranks the
    global 默认模型提供商) rather than the seed placeholder.

    判据:显式标记(经 Agents 设置保存过 provider),或历史兼容启发 ——
    provider != 种子值 "custom"(内置 agent 全部以 custom 播种,任何非 custom
    值都是用户改出来的)。残留歧义:刻意把 agent 绑回 custom 且默认是别的
    供应商 —— 会被视为跟随默认,需在 Agents 里再保存一次打上标记。
    """
    if agent is None or not getattr(agent, "provider", ""):
        return False
    if getattr(agent, "provider_explicit", False):
        return True
    return agent.provider != "custom"


# --------------------------------------------------------------------------- #
# 默认智能体（P04-02：排序与默认解耦）与归档 / 复制（P04-03、P04-05）
# --------------------------------------------------------------------------- #


def _default_from_settings() -> str | None:
    try:
        data = json.loads(paths.settings_path().read_text() or "{}")
    except (OSError, json.JSONDecodeError):
        return None
    agents_cfg = data.get("agents") or {}
    # 规范键 default；兼容读取旧键 default_agent_id（两套实现已统一，写入只写 default）
    for key in ("default", "default_agent_id"):
        did = agents_cfg.get(key)
        if isinstance(did, str) and did:
            return did
    return None


def _set_settings_default(agent_id: str | None) -> None:
    def _mut(data: dict) -> dict | None:
        agents_cfg = dict(data.get("agents") or {})
        if agent_id:
            agents_cfg["default"] = agent_id
        else:
            agents_cfg.pop("default", None)
        agents_cfg.pop("default_agent_id", None)  # 旧键清掉，避免两键并存
        data["agents"] = agents_cfg
        return data

    settings_store.update(_mut)


def default_agent_id() -> str | None:
    """解析默认人：settings.agents.default（有效且未归档）→ 可用列表首位
    （升级前「列表第一即默认」的回退）。显式默认失效时不在落盘层静默换人——
    调用方若需区分，用 ``default_agent_source``。"""
    did = _default_from_settings()
    if did:
        cfg = _read(did)
        if cfg is not None and not cfg.archived_at:
            return did
    lst = list_agents()
    return lst[0].id if lst else None


def default_agent_source() -> dict:
    """{"id": …, "source": "explicit"|"first", "configured": str|None}——
    configured 指向失效默认时前端提示重选（P02-03 不静默换人）。"""
    did = _default_from_settings()
    if did:
        cfg = _read(did)
        if cfg is not None and not cfg.archived_at:
            return {"id": did, "source": "explicit", "configured": did}
    lst = list_agents()
    return {"id": lst[0].id if lst else None, "source": "first", "configured": did}


def set_default_agent(agent_id: str) -> None:
    cfg = _read(validate_agent_id(agent_id))
    if cfg is None or cfg.archived_at:
        raise AgentArchivedError(agent_id)
    _set_settings_default(agent_id)


def clear_default_agent(agent_id: str) -> None:
    if _default_from_settings() == agent_id:
        _set_settings_default(None)


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def archive_agent(agent_id: str, *, new_default_id: str | None = None) -> AgentConfig:
    """归档（可恢复）。守卫：至少保留一个可用角色；若被归档者是默认人，
    必须同时指定新的可用默认人（P04-05「替换默认人」）。"""
    with _UPDATE_LOCK:
        cfg = _read(validate_agent_id(agent_id))
        if cfg is None:
            raise ValueError(f"agent {agent_id} not found")
        if cfg.archived_at:
            return cfg  # 幂等
        others = [a for a in list_agents() if a.id != agent_id]
        if not others:
            raise LastAgentError(agent_id)
        if default_agent_id() == agent_id:
            if not new_default_id:
                raise DefaultAgentUnreplacedError(agent_id)
            # 替代默认人必须是**另一个**可用角色：自身顶替自身会先把自己设成默认、
            # 再归档，默认人随后静默滑到列表首位（主审复现）。全部校验先于任何写入。
            _validate_default_replacement(agent_id, new_default_id)
            set_default_agent(new_default_id)
        cfg.archived_at = _now_iso()
        cfg.revision = int(cfg.revision or 0) + 1
        _write(cfg)
        return cfg


def restore_agent(agent_id: str) -> AgentConfig:
    with _UPDATE_LOCK:
        cfg = _read(validate_agent_id(agent_id))
        if cfg is None:
            raise ValueError(f"agent {agent_id} not found")
        if cfg.archived_at:
            cfg.archived_at = None
            cfg.revision = int(cfg.revision or 0) + 1
            _write(cfg)
        return cfg


def _validate_default_replacement(agent_id: str, new_default_id: str) -> None:
    """归档时的替代默认人校验（P04-05）：不能是被归档者本人，必须存在且未归档。"""
    if str(new_default_id).strip() == agent_id:
        raise SelfReplacementError(agent_id)
    repl = _read(validate_agent_id(new_default_id))
    if repl is None:
        raise ValueError(f"replacement default {new_default_id} not found")
    if repl.archived_at:
        raise AgentArchivedError(new_default_id)


class SelfReplacementError(ValueError):
    """归档默认人时把自身指定为替代（P04-05 主审复现的绕过）。"""


class LastAgentError(ValueError):
    """最后一个可用角色不允许归档（P04-05）。"""


class DefaultAgentUnreplacedError(ValueError):
    """归档的是默认人且未指定替代（P04-05「替换默认人」）。"""


# 复制白名单：只带身份、模型、公共配置（P04-03）。记忆 / 本能 / 学习记录 /
# 会话 / 团队关系都在 agents/<id>/ 目录或反向索引里，create_agent 只写
# 配置 JSON，天然不带入。skill_policy 为技能分支的公共技能选择字段，若存在
# 随身份复制（专属技能不在其中）。
_CLONE_FIELDS = (
    "icon", "color", "description", "system_prompt", "provider", "provider_explicit",
    "model", "thinking_effort", "memory_scope",
)
# 未确认复制权限时的只读基线（tools_allow=[] 在本仓库语义是「全部」，
# 不能用空表表达「未授予」）。
_CLONE_READONLY_TOOLS = ["read_file", "glob_files", "grep_files", "todo_*"]


def clone_agent(
    src_id: str,
    *,
    new_id: str | None = None,
    name: str | None = None,
    copy_tools: bool = False,
    copy_connectors: bool = False,
    copy_subagent_models: bool = False,
) -> AgentConfig:
    src = _read(validate_agent_id(src_id))
    if src is None:
        raise ValueError(f"source agent {src_id} not found")
    data: dict[str, Any] = {k: getattr(src, k) for k in _CLONE_FIELDS}
    if hasattr(src, "skill_policy"):
        data["skill_policy"] = getattr(src, "skill_policy")
    data["name"] = (name or f"{src.name} (copy)").strip() or src.name
    data["id"] = validate_agent_id(new_id) if new_id else generate_agent_id(src.name)
    if id_is_taken(data["id"]):
        raise ValueError(f"agent {data['id']} already exists")
    data["tools_allow"] = list(src.tools_allow or []) if copy_tools else list(_CLONE_READONLY_TOOLS)
    # 连接器是 deny-list：未确认复制 = 全部拒绝（显式逐项授权后再放开）。
    data["connectors_deny"] = (
        list(src.connectors_deny or [])
        if copy_connectors
        else _all_connector_ids()
    )
    if copy_subagent_models:
        data["subagent_models"] = validate_subagent_models(
            {k: dict(v) for k, v in (src.subagent_models or {}).items()},
            unchanged=src.subagent_models,  # 源角色已存的失效值原样复制（P14-08）
        )
    return create_agent(data, _subagent_models_validated=True)


def _all_connector_ids() -> list[str]:
    try:
        from ..connectors.registry import registry

        return [c.id for c in registry().all() if getattr(c, "id", "")]
    except Exception:
        return []
