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


def _team_member_limits(session_id: str) -> dict:
    """团队成员实例的收紧项（v1.3 P14-09）。非成员会话 → 空dict。"""
    try:
        from ..teams import store as _team_store

        located = _team_store.team_of_session(session_id)
        if located is None or located[1] is None:
            return {}
        m = located[1]
        return {"restrict_tools": list(m.get("restrict_tools") or []),
                "deny_tools": list(m.get("deny_tools") or []), "instance_id": m.get("instance_id")}
    except Exception:  # noqa: BLE001 — 不因编制读失败放大权限
        return {}


def _intersect_tool_limits(type_allow: list[str], limits: dict) -> tuple[list[str], str]:
    """类型工具白名单 ∩ 团队成员收紧项 − 成员禁用项。

    返回 ``(restrict_tools, reason)``：
    * 类型白名单为空（= 不限）→ 直接用成员收紧项（可能仍为空 = 不限）；
    * 两者都非空 → 按 fnmatch 求交；求交后为空 → ``reason`` 非空（调用方必须
      拒绝派发——空集合不能被旧接口解释成「全部」）。
    """
    from fnmatch import fnmatch

    m_allow = [str(x) for x in (limits.get("restrict_tools") or []) if str(x).strip()]
    m_deny = [str(x) for x in (limits.get("deny_tools") or []) if str(x).strip()]
    if not type_allow:
        allow = list(m_allow)
    elif not m_allow:
        allow = list(type_allow)
    else:
        allow = [p for p in type_allow
                 if any(fnmatch(p, q) or fnmatch(q, p) for q in m_allow)]
        if not allow:
            return [], "team_limits_empty_intersection"
    if m_deny:
        allow = [p for p in allow if not any(fnmatch(p, q) or fnmatch(q, p) for q in m_deny)] \
            if allow else []
        if type_allow and not allow:
            return [], "team_limits_empty_intersection"
        if not type_allow:
            # 类型不限 + 成员只给了禁用项：收紧项为空仍是「不限」，禁用项无法
            # 用白名单表达 → 用成员禁用项的反向白名单不可行，退化为显式列出
            # 成员允许项（成员没给 allow 时拒绝，避免禁用形同虚设）。
            if not allow:
                return [], "team_limits_deny_only"
    return allow, ""


def resolve_dispatch_model(parent: dict, st) -> tuple[tuple[str, str], str]:
    """预览与实际派发共用的模型解析（v1.3 P14）。集成后唯一实现是
    :func:`resolve_subagent_model`（设置页「子智能体」预览同源）：
    角色对类型的有效覆盖 → 类型 frontmatter 默认 → 父会话实际模型。
    返回 ``((provider, model), source)``，source ∈ parent/type/agent
    （角色覆盖记 agent，与团队派发展示口径一致）。团队派发（P14-09）：
    parent.agent_id 即成员实例对应的智能体，同一解析器天然沿用成员覆盖。"""
    parent = parent or {}
    resolved = resolve_subagent_model(
        parent.get("agent_id"), st, (parent.get("model_provider") or "", parent.get("model_name") or "")
    )
    source = {"override": "agent"}.get(resolved.source, resolved.source)
    return (resolved.provider, resolved.model), source


async def create_subagent(
    parent_session_id: str,
    goal: str,
    constraints: str = "",
    acceptance: str = "",
    origin: str = "agent",
    agent_type: str | None = None,
    fork: bool = False,
    thinking_effort: str = "",
    peer: str = "",
    plan_item: tuple[str, str] | None = None,
    input_files: list[str] | None = None,
    expected_outputs: list[dict] | None = None,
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
    if peer and (input_files is not None or expected_outputs is not None):
        return {"ok": False, "error": "[error] input_files/expected_outputs require local Ginno"}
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

    # Every Ginno child must name a registered type. An empty type silently
    # falls back to the parent model and loses both the persona and the
    # per-agent model override, so it is a contract error.
    from ..subagent_types import describe_types, ensure_seeded, get_subagent_type

    ensure_seeded()
    type_name = (agent_type or "").strip()
    if not type_name:
        available = describe_types()
        names = _NS.t(
            ", ".join(x["name"] for x in available) or "(registry is empty)",
            "、".join(x["name"] for x in available) or "（注册表为空）",
        )
        return {
            "ok": False,
            "error": _NS.t(
                f"[error] agent_type is required for Ginno subagents. Available types: {names}",
                f"[error] Ginno 子代理必须指定 agent_type。可用类型：{names}",
            ),
        }
    st = get_subagent_type(type_name)
    if st is None:
        available = describe_types()
        names = _NS.t(
            ", ".join(x["name"] for x in available) or "(registry is empty)",
            "、".join(x["name"] for x in available) or "（注册表为空）",
        )
        return {
            "ok": False,
            "error": _NS.t(
                f"[error] Unknown subagent type: {type_name}. Available types: {names}",
                f"[error] 未知 subagent 类型：{type_name}。可用类型：{names}",
            ),
        }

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
        st.name,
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

        # 解析链（model-assignment-design.md §2.2）：类型 frontmatter 覆盖父会话
        # 模型；Agents 页 per-agent per-type 覆盖再压一层（最高优先，失效时在
        # helper 内降级）。团队派发（P14-09）：parent.agent_id 就是成员实例对应的
        # 智能体，故同一解析器天然沿用成员角色的覆盖。
        (provider, model_name), model_source = resolve_dispatch_model(parent, st)
        # 团队收紧项与类型白名单求交（只会收紧）；求交为空 → 拒绝派发。
        _limits = _team_member_limits(parent_session_id)
        _restrict, _why = _intersect_tool_limits(list(st.tools_allow) if st is not None else [], _limits)
        if _why:
            _NS._log.warning(
                "subagent_spawn_refused_team_limits parent=%s type=%s reason=%s",
                parent_session_id, st.name if st is not None else "", _why,
            )
            return {
                "ok": False,
                "code": "TEAM_LIMITS",
                "error": _NS.t(
                    "[error] This team member's tool limits leave no usable tool for the "
                    "sub-agent type; ask the user to adjust the member limits.",
                    "[error] 该团队成员的工具收紧项与子智能体类型求交后为空，无法派发；"
                    "请用户调整成员收紧项。",
                ),
            }
        from . import exchange

        try:
            request = exchange.resolve(slug, parent_session_id, plan_item, input_files, expected_outputs)
            if request and (peer or parent_meta.get("remote_peer") or parent_meta.get("exec_mount")):
                raise ValueError("file exchange requires local Ginno sessions")
        except (ValueError, OSError) as exc:
            return {"ok": False, "error": f"[error] file exchange: {exc}"}
        exchange_meta = {}
        if request:
            from ..subagent_types import exchange_tools

            # Expand patterns against concrete file tools before intersecting
            # team limits. A wildcard type must not override a narrower team.
            _restrict = exchange_tools(_restrict)
            if _restrict:
                _restrict, _why = _intersect_tool_limits(_restrict, _limits)
            need_write = any(r.get("required", True) for r in request["expected_outputs"] or [])
            need_read = request["inputs"] or request["dependencies"]
            if (not _restrict or (need_write and "write_file" not in _restrict)
                    or (need_read and "read_file" not in _restrict)):
                return {"ok": False, "error": "[error] agent type lacks required file tools"}
            exchange_meta = {
                "exchange_id": request["attempt_id"], "exchange_tools": _restrict,
                "input_files": request["inputs"] + [name for _, name in request["dependencies"]],
                "expected_outputs": request["expected_outputs"],
            }
            if plan_item:
                exchange_meta["exchange_plan_id"] = plan_item[0]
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
            restrict_tools=_restrict,
            subagent={
                **exchange_meta,
                "goal": goal,
                # P14：模型来源（parent/type/agent）+ 发起的成员实例（团队派发）。
                "model_source": model_source,
                "origin_instance_id": str(_limits.get("instance_id") or ""),
                "constraints": constraints or "",
                "acceptance": acceptance or "",
                "origin": origin,
                "status": "running",
                "result_summary": "",
                # P3 contract 2: "standard" | "fork"; absent (P1/P2 legacy
                # metas) reads as standard everywhere.
                "mode": "fork" if fork else "standard",
                "agent_type": st.name,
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

    # Arm before snapshot I/O so stop in this window cannot launch a writer.
    stop_evt = _NS._TURN_STOP.setdefault(child_id, _NS.asyncio.Event())
    exchange_info = ""
    if request:
        try:
            attempt = await exchange.prepare(child_id, request)
            if stop_evt.is_set():
                raise ValueError("Stopped during exchange preparation")
            exchange_info = exchange.brief(attempt)
        except _NS.asyncio.CancelledError:
            await _NS.on_turn_stopped(child_id)
            raise
        except (ValueError, OSError) as exc:
            await _NS.on_turn_stopped(child_id)
            return {"ok": False, "error": f"[error] file exchange preparation failed: {exc}"}
    if not request and not fork and not peer:
        from ..cua_access import delegated

        delegated(child_id, parent_session_id)

    brief = _NS.build_subagent_brief(
        goal, constraints, acceptance, depth,
        fork=fork,
        persona_body=st.body if st is not None else "",
        exchange_info=exchange_info,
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
    if request and plan_item:
        from ..plans import store

        if not store.mark_running(slug, parent_session_id, *plan_item, child_id):
            _NS._TURN_STOP.pop(child_id, None)
            await _NS.on_turn_stopped(child_id)
            return {"ok": False, "error": "[error] plan no longer active"}
    await _NS._push_both(
        parent_session_id,
        child_id,
        "subagent.spawned",
        {
            "session_id": child_id,
            "parent_session_id": parent_session_id,
            **{k: v for k, v in exchange_meta.items() if k != "exchange_tools"},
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
            "agent_type": st.name,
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
    return {"ok": True, "session_id": child_id, "title": title, "depth": depth,
            **({"plan_bound": True} if request and plan_item else {})}
