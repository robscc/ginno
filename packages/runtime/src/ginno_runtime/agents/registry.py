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

# --------------------------------------------------------------------------- #
# 拆出的子模块（re-export：本模块对外符号面保持不变）
# --------------------------------------------------------------------------- #
from .config import (  # noqa: F401 — re-export
    DEFAULT_MEMORY_POLICY,
    LEGACY_MEMORY_POLICY,
    MEMORY_CAPTURE_VALUES,
    MEMORY_WRITE_TARGETS,
    AgentConfig,
    _memory_policy_from,
    validate_memory_policy,
)
from .ids import (  # noqa: F401 — re-export
    _AGENT_ID_RE,
    _RESERVED_AGENT_IDS,
    _TOMBSTONE_DIR,
    _agent_path,
    _tombstone_path,
    generate_agent_id,
    id_is_taken,
    validate_agent_id,
)
from .seeds import (  # noqa: F401 — re-export
    _DEV_PROMPT,
    _LEGACY_RESEARCH_PROMPT,
    _LEGACY_WORKFLOW_DEV_PROMPT,
    _MEMORY_SEED,
    _RESEARCH_PROMPT,
    _SEED,
    _SEED_NAMES_ZH,
    _WORKFLOW_DEV_PROMPT,
    _localized_seed,
)
from .validation import (  # noqa: F401 — re-export
    AgentArchivedError,
    AgentModelBindingError,
    AgentRevisionConflict,
    _binding_unchanged,
    _require_known_provider,
    _with_skill_policy,
    validate_instinct_policy,
    validate_model_binding,
    validate_subagent_models,
)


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
