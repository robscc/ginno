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
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from ginno_runtime import jsonx as json

from .. import paths
from .. import providers as prov_mod
from .. import settings_store
from .memory import ensure_agent_memory


MEMORY_CAPTURE_VALUES = ("auto", "review", "auto-save", "off")
MEMORY_WRITE_TARGETS = ("agent", "review")
DEFAULT_MEMORY_POLICY: dict[str, Any] = {
    "read_private": True,
    "read_global": True,
    "capture": "auto",
    # 默认先审：显式保存与被动采集都只成为候选，经提炼待审由用户接受。
    "write_target": "review",
    "team_private": False,
    "hindsight_write": False,
}


def validate_memory_policy(value: Any, *, strict: bool = True) -> dict[str, Any]:
    """Normalize ``memory_policy``; unknown keys rejected, bad values → ValueError (strict)
    or default (lenient read)."""
    if value is None or value == {}:
        return dict(DEFAULT_MEMORY_POLICY)
    if not isinstance(value, dict):
        if strict:
            raise ValueError("memory_policy must be an object")
        return dict(DEFAULT_MEMORY_POLICY)
    out: dict[str, Any] = {}
    for key, default in DEFAULT_MEMORY_POLICY.items():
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


def _memory_policy_from(data: dict[str, Any]) -> dict[str, Any]:
    """New field wins; otherwise map the legacy ``memory_scope``."""
    if "memory_policy" in data:
        return validate_memory_policy(data.get("memory_policy"), strict=False)
    policy = dict(DEFAULT_MEMORY_POLICY)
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
    # 记忆边界（agent-product-review 技术方案 §6）：读私有 / 读全局 / 自动采集 /
    # 写入去向 / 团队实例可读私有 / Hindsight 项目 Bank 写入。缺省 = 现状行为。
    memory_policy: dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_MEMORY_POLICY))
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


def validate_subagent_models(value: Any, strict: bool = True) -> dict[str, dict[str, str]]:
    """Normalize + validate the per-type override map (design §2.1).

    strict=True（create/update API 路径）：未知类型名 / 非法绑定直接抛错，
    拼写错误当场暴露。strict=False（_read 手改文件容错）：坏条目丢弃 +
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

    known = load_subagent_types()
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
            validate_model_binding(provider, model)
            out[name] = {"provider": provider, "model": model}
        except ValueError as e:
            if strict:
                raise
            logging.getLogger(__name__).warning(
                "agent subagent_models entry dropped: %s", e
            )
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
    cfg.memory_policy = _memory_policy_from(data)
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
        return data

    settings_store.update(_mut)


def list_agents() -> list[AgentConfig]:
    ensure_seeded()
    out: list[AgentConfig] = []
    for p in sorted(paths.agents_dir().glob("*.json")):
        cfg = _read(p.stem)  # 与 _read 同一套解析（含 subagent_models 容错清洗）
        if cfg is not None:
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


def create_agent(data: dict[str, Any]) -> AgentConfig:
    data = dict(data)
    if "subagent_models" in data:
        data["subagent_models"] = validate_subagent_models(data.get("subagent_models"))
    if "memory_policy" in data:
        data["memory_policy"] = validate_memory_policy(data.get("memory_policy"))
    cfg = AgentConfig(**{k: v for k, v in data.items() if k in AgentConfig.__dataclass_fields__})
    if not cfg.id:
        raise ValueError("agent id required")
    if _agent_path(cfg.id).exists():
        raise ValueError(f"agent {cfg.id} already exists")
    validate_model_binding(cfg.provider, cfg.model)
    _write(cfg)
    return cfg


def update_agent(agent_id: str, data: dict[str, Any]) -> AgentConfig:
    existing = _read(agent_id)
    if not existing:
        raise ValueError(f"agent {agent_id} not found")
    data = dict(data)
    if "subagent_models" in data:
        data["subagent_models"] = validate_subagent_models(data.get("subagent_models"))
    if "memory_policy" in data:
        data["memory_policy"] = validate_memory_policy(data.get("memory_policy"))
    elif "memory_scope" in data and data["memory_scope"] != existing.memory_scope:
        data["memory_policy"] = _memory_policy_from(data)
    merged = existing.to_dict()
    merged.update({k: v for k, v in data.items() if k in AgentConfig.__dataclass_fields__})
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
    p = _agent_path(agent_id)
    if p.exists():
        p.unlink()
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
    data = src.to_dict()
    data["id"] = new_id
    data["name"] = name or f"{src.name} (fork)"
    try:
        return create_agent(data)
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
