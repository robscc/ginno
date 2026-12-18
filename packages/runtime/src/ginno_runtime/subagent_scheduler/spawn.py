"""Spawn path (contract 4/5, design §5.1/§5.3): depth + mod + concurrency
gates, child session creation through api.sessions, brief construction, and
the launch of the child's first managed turn."""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING

_NS = sys.modules[__package__]  # package namespace: all former module globals

if TYPE_CHECKING:
    from ..subagent_types import SubagentType


def _filter_privileged_mounts(folder_ids: list[str]) -> list[str]:
    """Drop runtime-home mounts from a subagent's inherited mount list.

    Privileged access (a read-only mount of the runtime data home) is a
    per-session user grant — delegation must not widen it
    (runtime-data-access-design.md §4.3). Unknown ids pass through untouched
    (they already degrade to ``missing`` markers downstream).
    """
    from .. import context_folders as cf

    kept: list[str] = []
    for fid in folder_ids:
        try:
            f = cf.get_folder(fid)
        except Exception:
            f = None
        if f is not None and cf.is_runtime_home_path(str(f.get("path") or "")):
            continue
        kept.append(fid)
    return kept


@dataclass(frozen=True)
class ResolvedSubagentModel:
    """子智能体模型解析结果（P14）。source: override=当前角色对该类型的
    有效覆盖 / type=全局类型默认 / parent=父会话实际模型。reason 仅在本人
    绑定失效时非空（脱敏：不含密钥，只有原因类别 + 原 provider/model）。"""

    provider: str
    model: str
    source: str
    reason: str = ""


def _override_invalid_reason(agent_id: str, type_name: str, binding: dict) -> tuple[str | None, str]:
    """返回 (失效原因, 解析出的 (provider, model) 的 JSON 串)——见 resolve_subagent_model。"""
    from .. import providers as prov_mod

    provider = str(binding.get("provider") or "").strip()
    if not provider:
        return "missing_provider", ""
    providers = prov_mod.load_providers()
    if not (providers.get(provider) or {}).get("enabled"):
        return f"provider_disabled:{provider}", ""
    explicit = str(binding.get("model") or "").strip()
    listed = (prov_mod.get_config(provider) or {}).get("models") or []
    if explicit and listed and explicit not in listed:
        return f"model_not_listed:{provider}/{explicit}", ""
    model = explicit or prov_mod.model_for_provider(providers, provider)
    if not model:
        return f"provider_no_default_model:{provider}", ""
    return None, json.dumps([provider, model])


def resolve_subagent_model(
    agent_id: str | None, st: "SubagentType | None", parent: tuple[str, str] | None,
) -> ResolvedSubagentModel:
    """派发与设置页预览共用的唯一解析器（技术稿 §8.3）。

    顺序：当前智能体对该类型的有效覆盖 → 全局类型默认 → 父会话实际模型。
    本人覆盖失效时记录原因并回落，不对失效供应商发请求。``parent`` 为 None
    表示没有父会话上下文（设置页预览）：无类型默认时 source=parent 且
    model 留空，提示「跟随父会话」。"""
    from ..subagent_types import resolve_type_model

    p_provider, p_model = parent if parent else ("", "")
    if agent_id and st is not None:
        from ..agents.registry import get_agent

        agent = get_agent(agent_id)
        binding = ((agent.subagent_models if agent is not None else None) or {}).get(st.name)
        if isinstance(binding, dict):
            reason, resolved = _override_invalid_reason(agent_id, st.name, binding)
            if reason is None:
                prov, mdl = json.loads(resolved)
                return ResolvedSubagentModel(prov, mdl, "override")
            _NS._log.warning(
                "agent_type_model_override_dropped agent=%s type=%s reason=%s",
                agent_id, st.name, reason,
            )
        else:
            reason = ""
        if st.model:
            prov, mdl = resolve_type_model(st, (p_provider, p_model))
            return ResolvedSubagentModel(prov, mdl, "type", reason)
        return ResolvedSubagentModel(p_provider, p_model, "parent", reason)
    if st is not None and st.model:
        prov, mdl = resolve_type_model(st, (p_provider, p_model))
        return ResolvedSubagentModel(prov, mdl, "type")
    return ResolvedSubagentModel(p_provider, p_model, "parent")


def _agent_type_model_override(agent_id: str | None, type_name: str) -> tuple[str, str] | None:
    """Agents 页 per-agent per-type 模型覆盖（model-assignment-design.md §2.2，
    解析链最高层）。失效时降级：警告 + 返回 None，落回类型 frontmatter /
    父会话模型。保留为薄封装（subagent_scheduler.__init__ 仍导出）。"""
    if not agent_id or not type_name:
        return None
    from ..subagent_types import get_subagent_type

    st = get_subagent_type(type_name)
    if st is None:
        return None
    r = resolve_subagent_model(agent_id, st, None)
    return (r.provider, r.model) if r.source == "override" else None


async def create_subagent(
    parent_session_id: str,
    goal: str,
    constraints: str = "",
    acceptance: str = "",
    origin: str = "agent",
    agent_type: str = "",
    fork: bool = False,
    thinking_effort: str = "",
    peer: str = "",
    plan_item: tuple[str, str] | None = None,
) -> dict:
    """Create + launch one child session. Never raises; ``ok: False`` results
    carry an ``[error]``-style message the tool returns verbatim.

    P3 contract 1/2: ``agent_type`` routes through the type registry (persona
    body prepended to the brief, toolset tightened by the intersected allow
    list, optional model override); ``fork`` seeds the child's initial history
    with a copy of the parent's checkpoint messages (ALL ids freshly minted)
    plus the standalone brief at the top. A fork child itself refuses
    ``fork=True``; fork does NOT change the depth rules.

    ``thinking_effort``(P2,thinking-effort-design §9):子代理默认不继承父会话
    档位(auto);深研子任务可显式带参覆盖。

    ``peer``(remote-session-design.md R2/A):非空时该子代理是**远端会话**——
    挂 A2A peer slug，每轮在那台远端节点执行，本地不跑图。worker 卡 /
    digest / 结果回注 / watch_worker 全部复用既有 subagent 基建，零改动。
    peer 不存在/禁用时 **fail-fast 返回 ok:False**，绝不静默改成本地子代理
    （否则用户以为派到了远端，实际在本机跑）。``fork`` 与 ``peer`` 互斥：
    fork 依赖本地 checkpoint 重放，远端图状态不在本机（定案 #12）。"""
    goal = (goal or "").strip()
    if not goal:
        return {"ok": False, "error": _NS.t("goal must not be empty", "goal 不能为空")}
    peer = (peer or "").strip()
    if peer:
        if fork:
            return {"ok": False, "error": _NS.t(
                "fork is not supported for remote-peer subagents (remote graph state is not local)",
                "远端 peer 子代理不支持 fork（远端图状态不在本机）",
            )}
        from ..a2a.peers import PeerStore

        _rec = PeerStore().find(peer)
        if _rec is None:
            return {"ok": False, "error": _NS.t(
                f"remote peer {peer!r} not found", f"远端 peer {peer!r} 不存在"
            )}
        if not _rec.enabled or not _rec.endpoint:
            return {"ok": False, "error": _NS.t(
                f"remote peer {peer!r} is disabled or has no endpoint",
                f"远端 peer {peer!r} 已禁用或未配置 endpoint",
            )}
    from ..api.sessions import _ensure_session  # lazy: cycle

    parent = _NS._SESSIONS.get(parent_session_id) or _ensure_session(parent_session_id)
    if parent is None:
        return {
            "ok": False,
            "error": _NS.t(
                f"unknown parent session {parent_session_id}",
                f"未知父会话 {parent_session_id}",
            ),
        }
    slug = parent["project_slug"]
    found = _NS._find_meta(parent_session_id)
    parent_meta = found[0] if found else {}

    depth = _NS.subagent_depth_of(parent_meta or parent) + 1
    if depth > _NS.SUBAGENT_MAX_DEPTH:
        return {
            "ok": False,
            "error": _NS.t(
                f"[error] Maximum nesting depth ({_NS.SUBAGENT_MAX_DEPTH + 1} "
                "layers) reached; no further delegation. Do the work yourself.",
                f"[error] 已达最大嵌套深度（{_NS.SUBAGENT_MAX_DEPTH + 1} 层），"
                "不能再委派子任务。请自己完成该工作。",
            ),
        }

    # Type registry (P3 contract 1). Unknown → [error] + the available list,
    # so the model can correct itself in the next call.
    st = None
    if (agent_type or "").strip():
        from ..subagent_types import describe_types, get_subagent_type

        st = get_subagent_type(agent_type)
        if st is None:
            _types = describe_types()
            avail = _NS.t(
                ", ".join(x["name"] for x in _types) or "(registry is empty)",
                "、".join(x["name"] for x in _types) or "（注册表为空）",
            )
            return {
                "ok": False,
                "error": _NS.t(
                    f"[error] Unknown subagent type: {agent_type.strip()}. "
                    f"Available types: {avail}",
                    f"[error] 未知 subagent 类型：{agent_type.strip()}。"
                    f"可用类型：{avail}",
                ),
            }
    # Fork lineage (P3 contract 2): a fork child cannot fork again. P1/P2
    # metas have no ``mode`` field and read as "standard".
    parent_mode = str(
        ((parent_meta.get("subagent") or {}).get("mode")) or "standard"
    )
    if fork and parent_mode == "fork":
        return {
            "ok": False,
            "error": _NS.t(
                "[error] A fork child cannot fork again. Use a standard spawn "
                "(no inherited context).",
                "[error] fork 子代不能再 fork。请使用标准 spawn（不继承上下文）。",
            ),
        }

    # Mods tap (claude-code-mods-design.md §5.3 agent.spawn): the chain may
    # answer {deny} to refuse the spawn outright. Placed after the cheap
    # validations (an invalid spawn should not burn a mod hook) and before any
    # state changes. P2 does not honor a model rewrite — observe or deny only.
    from ..mods.events import dispatch_agent_spawn

    verdict = await dispatch_agent_spawn(
        parent_session_id,
        st.name if st is not None else (agent_type or "").strip(),
        goal,
        origin=origin,
        depth=depth,
    )
    if verdict:
        reason = str(verdict.get("deny") or "denied by mod")
        mod_name = str(verdict.get("mod") or "")
        by = f" {mod_name}" if mod_name else ""
        await _NS._push_session_event(
            parent_session_id,
            "notice",
            {
                "message": (
                    f"Subagent spawn denied by mod {mod_name}: {reason}"
                    if mod_name
                    else f"Subagent spawn denied by a mod: {reason}"
                ),
                "i18n_key": "chat.mods.agentSpawnDenied",
                "params": {"mod": mod_name, "reason": reason},
            },
        )
        _NS._log.info(
            "subagent_spawn_denied_by_mod parent=%s mod=%s reason=%r goal=%r",
            parent_session_id, mod_name, reason, goal[:80],
        )
        return {
            "ok": False,
            "error": _NS.t(
                f"[error] Subagent spawn denied by mod{by}: {reason}",
                f"[error] 子代理启动被 mod{by}拒绝：{reason}",
            ),
        }

    cap = _NS.max_concurrent()
    async with _NS._SPAWN_LOCK:
        running = _NS._running_subagent_metas()
        if len(running) >= cap:
            listing = "\n".join(
                _NS.t(
                    f"- {m['id']} {((m.get('subagent') or {}).get('goal') or '')[:40]}"
                    f" ({_NS._subagent_status(m)})",
                    f"- {m['id']} {((m.get('subagent') or {}).get('goal') or '')[:40]}"
                    f"（{_NS._subagent_status(m)}）",
                )
                for m in running[:cap]
            )
            return {
                "ok": False,
                "limit": True,
                "error": _NS.t(
                    f"[error] Concurrent subagent cap reached ({cap}); do not "
                    f"retry immediately. Currently running:\n{listing}",
                    f"[error] 并发 subagent 已达上限（{cap}），"
                    f"勿立即重试。当前在跑清单：\n{listing}",
                ),
            }

        from ..api.sessions import CreateSessionRequest, create_session  # lazy: cycle

        provider, model_name = parent.get("model_provider"), parent.get("model_name")
        if st is not None:
            # 解析链（model-assignment-design.md §2.2 + 技术稿 §8.3）：角色
            # 对该类型的有效覆盖 → 类型 frontmatter 默认 → 父会话模型。与
            # 设置页「子智能体」预览（GET /api/agents/{id}/subagent-models）
            # 共用 resolve_subagent_model，失效覆盖在同一处降级。
            resolved = resolve_subagent_model(
                parent.get("agent_id"), st, (provider or "", model_name or "")
            )
            provider, model_name = resolved.provider, resolved.model
        title = goal.replace("\n", " ")[:40]
        req = CreateSessionRequest(
            project_slug=slug,
            workspace=str(parent.get("workspace") or ""),
            agent_id=parent.get("agent_id"),
            title=title,
            type="subagent",
            # Inherit the parent's model config + mounts; the workspace itself
            # stays per-session (create_session supersedes it by design). A
            # matched type may override the model (frontmatter), and the Agents
            # 页 per-agent override outranks it; the type also tightens tools.
            provider=provider,
            model=model_name,
            # 思考档位(P2):显式带参才覆盖;空 = auto(子代理默认不继承
            # 父会话档位,走 agent 默认 > provider 配置链)。
            thinking_effort=thinking_effort or None,
            # 特权挂载不随委派扩散(runtime-data-access-design.md §4.3):
            # 运行时数据 ro 挂载是用户对**这个会话**的授权决定,子代理
            # 需要时必须在它自己的会话里单独挂载。
            context_folders=_filter_privileged_mounts(
                list(parent_meta.get("context_folders") or [])
            ),
            primary_folder=parent_meta.get("primary_folder") or None,
            parent_session_id=parent_session_id,
            # 远端子代理（R2/A）：挂 peer slug → turn 在远端执行
            remote_peer=peer or None,
            restrict_tools=list(st.tools_allow) if st is not None else [],
            subagent={
                "goal": goal,
                "constraints": constraints or "",
                "acceptance": acceptance or "",
                "origin": origin,
                "status": "running",
                "result_summary": "",
                # P3 contract 2: "standard" | "fork"; absent (P1/P2 legacy
                # metas) reads as standard everywhere.
                "mode": "fork" if fork else "standard",
                "agent_type": st.name if st is not None else "",
            },
        )
        resp = await create_session(req)
        if not resp.get("ok"):
            return {
                "ok": False,
                "error": str(
                    resp.get("error")
                    or _NS.t("child session creation failed", "子会话创建失败")
                ),
            }
        child_id = resp["id"]

    if not fork and not peer:
        from ..cua_access import delegated

        delegated(child_id, parent_session_id)

    # Pre-arm the cooperative stop event BEFORE the turn task exists (the same
    # protocol the WS invoke loop uses): a user kill in the spawn window must
    # reach the turn. Consumed + popped by _run_managed_turn.
    stop_evt = _NS._TURN_STOP.setdefault(child_id, _NS.asyncio.Event())

    brief = _NS.build_subagent_brief(
        goal, constraints, acceptance, depth,
        fork=fork,
        persona_body=st.body if st is not None else "",
    )
    if fork:
        # Seed the fork child's checkpoint: brief at the TOP + the parent's
        # current messages (fresh ids). Failure degrades to a standard spawn
        # (the brief still runs as the first turn) — a fork must never fail
        # the whole spawn.
        try:
            await _NS._seed_fork_history(parent_session_id, child_id, slug, brief)
            first_text = _NS._fork_start_text()
        except Exception:
            _NS._log.exception(
                "subagent_fork_seed_failed parent=%s child=%s",
                parent_session_id, child_id,
            )
            first_text = brief
    else:
        first_text = brief
    if not peer:
        from .task_recovery import register

        try:
            register(child_id, slug, parent_session_id, brief, plan_item)
        except OSError:
            _NS._log.exception("subagent_dispatch_write_failed session=%s", child_id)
            _NS._TURN_STOP.pop(child_id, None)
            await _NS.on_turn_stopped(child_id)
            return {"ok": False, "error": "Could not persist subagent dispatch"}
    await _NS._push_both(
        parent_session_id,
        child_id,
        "subagent.spawned",
        {
            "session_id": child_id,
            "parent_session_id": parent_session_id,
            # Use the resolved child binding, including any type/agent override.
            "provider": resp.get("provider"),
            "model": resp.get("model"),
            "thinking_effort": resp.get("thinking_effort"),
            "service_tier": resp.get("service_tier"),
            "remote_peer": resp.get("remote_peer"),
            "remote_peer_name": resp.get("remote_peer_name"),
            "goal": goal,
            "constraints": constraints or "",
            "acceptance": acceptance or "",
            "depth": depth,
            "origin": origin,
            "title": title,
            "mode": "fork" if fork else "standard",
            "agent_type": st.name if st is not None else "",
        },
    )
    _NS._log.info(
        "subagent_spawn parent=%s child=%s depth=%d origin=%s mode=%s type=%s goal=%r",
        parent_session_id, child_id, depth, origin,
        "fork" if fork else "standard", st.name if st is not None else "",
        goal[:80],
    )
    _NS.spawn_bg(_NS._run_managed_turn(child_id, first_text, None, stop_evt))
    await _NS._maybe_warn_concurrency(parent_session_id)
    return {"ok": True, "session_id": child_id, "title": title, "depth": depth}
