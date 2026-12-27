"""Code Mode nodes/authority for the main agent graph.

Split out of ``graph.py`` (structural refactor, no behavior change). Every
name here is re-exported from ``ginno_runtime.graph`` so existing callers and
tests keep importing it from there.
"""

from __future__ import annotations

import fnmatch
from copy import deepcopy
from pathlib import Path

from langchain_core.messages import ToolMessage
from langgraph.types import Command, interrupt

from . import settings_store
from . import tool_disclosure as disclosure
from .code_mode import contract as cm
from .cua_access import Blocked as AccessBlocked
from .graph_prompts import tool_allowed
from .graph_shared import (
    BLOCK_PREFIX,
    _approval_request,
    _blocked_tool_msg,
    _calling_message,
    _disclosed_state,
    _disclosure_call_error,
    _disclosure_catalog,
    _observe_permission_denial,
    _permission_context,
    _relay_tool_for_session,
    _resolve_agent,
    _skill_extra_allow,
    _takeover_content,
    _turn_agent_id,
)
from .hooks import prepare
from .permission.evaluate import evaluate_tool_call
from .permission.policy import PermissionPolicy, is_bypass_permissions
from .server_shared import _SESSIONS
from .state import AgentState
from .tools.action_evidence import REJECTED
from .world_state import context_settings

class _CodeModeAuthority:
    def __init__(self, tools, project_slug, workspace, context_dirs, primary_path, hook_dispatcher):
        self.load_shell_env = getattr(tools, "load_shell_env", None)
        self.project_slug = project_slug
        self.workspace = workspace
        self.mounts = getattr(tools, "context_dirs", context_dirs or [])
        self.primary = getattr(tools, "primary_path", primary_path or "")
        self.hooks = hook_dispatcher
        self.restrictions = getattr(tools, "patterns", ())
        self.repl = cm.build_native_repl()
        # The graph owns a fixed set of registered native tool instances. Role and
        # mount checks below remain live, while their provider schemas are immutable.
        self.native_tools = cm.inner_catalog(tools, lambda _: True)
        self.native_schemas = {
            name: tool.tool_call_schema.model_json_schema() for name, tool in self.native_tools.items()
        }
        self._last_scope: tuple[str, str, str] | None = None
        self.registered_location = self.location(self.workspace, self.mounts, self.primary)

    @staticmethod
    def location(workspace, mounts, primary):
        # Track the real directory and its inode. A symlink retarget or replacement
        # invalidates authority even when the settings still contain the same path.
        return (
            cm.path_identity(workspace), cm.path_identity(primary),
            [(
                row.get("access"), bool(row.get("missing")), cm.path_identity(row.get("path")),
            ) for row in mounts],
        )

    def current(self, state, config):
        cfg = (config or {}).get("configurable") or {}
        sid = str(cfg.get("thread_id") or "")
        if not sid or not cm.executor_available():
            return {}, None, None
        if self.restrictions and not any(fnmatch.fnmatch(cm.REPL_NAME, p) for p in self.restrictions):
            return {}, None, None
        agent = _resolve_agent(_turn_agent_id(state, config))
        extra = _skill_extra_allow(state)
        if not tool_allowed(agent, cm.REPL_NAME, extra):
            return {}, None, None
        inner = {name: tool for name, tool in self.native_tools.items() if tool_allowed(agent, name, extra)}
        if not inner:
            return {}, None, None
        live = _SESSIONS.get(sid) or {}
        if live.get("code_mode_enabled") is False:
            return {}, None, None
        location = self.location(
            live.get("workspace") or self.workspace,
            live.get("context_dirs", self.mounts) or [],
            live.get("primary_path", self.primary),
        )
        if location != self.registered_location:
            return {}, None, None
        doc = settings_store.load_doc()
        settings = doc.data
        from .tools.sandbox import sandbox_root

        # A pending approval must still belong to the environment in which
        # it was requested. Use the same live source as the registered bash.
        shell_env = self.load_shell_env() if self.load_shell_env else {}
        scope = {
            "version": cm.CONTRACT_VERSION,
            "role": getattr(agent, "id", None),
            "role_allow": getattr(agent, "tools_allow", None),
            "connector_denies": getattr(agent, "connectors_deny", None),
            "tools": sorted(inner),
            "restrictions": self.restrictions,
            "location": location,
            "policy": settings.get("permissions"),
            "bypass": is_bypass_permissions(settings) if not doc.corrupt else False,
            "shell": settings.get("shell"),
            "shell_env": settings.get("env"),
            "session_env": cm.fingerprint(shell_env) if shell_env else None,
            "sandbox": sandbox_root(),
            "settings_hooks": settings.get("hooks"),
            "mods": settings.get("mods"),
            "active_hooks": (getattr(self.hooks, "settings", None) or {}).get("hooks"),
            "plugin_hooks": getattr(self.hooks, "_plugin_hooks", {}),
            "corrupt_settings": doc.corrupt,
        }
        live_key = cm.fingerprint(scope)
        cached = self._last_scope
        if cached is not None and cached[0] == live_key:
            return inner, cached[1], cached[2]
        # Keep the full fingerprint compatible with existing checkpoints.
        scope["tools"] = {name: self.native_schemas[name] for name in inner}
        digest = cm.fingerprint(scope)
        authority = cm.fingerprint({**scope, "session_env": None}) if shell_env else digest
        self._last_scope = (live_key, digest, authority)
        return inner, digest, authority

    def target_scope(self, name, args):
        cwd = Path(self.primary or self.workspace)
        if not cwd.is_dir():
            cwd = Path(self.workspace)
        return cm.operation_scope(cwd, name, args)


def _code_mode_result(ai, tc, *, content, status="error", header=None):
    call_id = tc["id"]
    public = {**(header or ai.additional_kwargs[cm.META_KEY][call_id]), "status": status}
    return ToolMessage(
        name=cm.REPL_NAME, tool_call_id=call_id, id=f"code-mode-result-{public['runId']}",
        content=content, status=status, additional_kwargs={cm.META_KEY: public},
    )


async def _drive_code_mode_call(authority, hook_dispatcher, state, config, ai, tc, batch, project_slug):
    from langgraph.config import get_stream_writer

    from .code_mode.runner import drive
    from .code_mode.store import error_content
    from .tools.native_result import invoke_native, native_failure

    metadata = ai.additional_kwargs[cm.AUTH_KEY]
    original = deepcopy(tc["args"])
    try:
        cm.ReplArgs.validate_call(original)
        parsed = cm.ReplArgs.model_validate(original)
    except (TypeError, ValueError):
        return {"phase": "terminal", "status": "error", "content": error_content(
            "invalid_arguments", "REPL requires Python source up to 32 KiB and a timeout between 1 and 120 seconds.",
        )}

    cfg = config["configurable"]
    sid = str(cfg["thread_id"])
    granted = list(metadata["allowedNames"])
    scope_hash = metadata["scopeHash"]
    tools, current_scope, authority_hash = authority.current(state, config)
    trusted_target = None

    def scope_current():
        _, current, _ = authority.current(state, config)
        return current == scope_hash

    def operation_scope(name, args):
        # The driver persists this identity alongside the effective argument hash.
        # Keep a copy in this drive to catch a move between claim and native effect.
        nonlocal trusted_target
        trusted_target = authority.target_scope(name, args)
        return trusted_target

    async def decide(name, args, validate):
        result = await evaluate_tool_call(
            name, args, **_permission_context(state, config, PermissionPolicy.from_settings(), hook_dispatcher),
            validate=validate,
        )
        if result.injection is not None:
            batch["injections"].append(result.injection)
        return {"decision": result.decision, "args": result.args, "reason": result.reason,
                "value": result.value, "is_error": result.is_error}

    async def authorize(name, args):
        if name not in granted or name not in tools or not scope_current():
            return {"decision": "deny", "args": args, "reason": "Tool is outside this cell's allowed scope"}
        return await decide(name, args, lambda effective: cm.validate_inner_args(tools[name], effective))

    async def authorize_outer(args):
        return await decide(cm.REPL_NAME, args, cm.ReplArgs.validate_call)

    async def invoke(name, args, timeout_s):
        def guard():
            if not scope_current() or trusted_target != authority.target_scope(name, args):
                raise PermissionError("Code Mode authority or its tool target changed before execution")

        if name not in granted or name not in tools or not scope_current():
            return native_failure("Code Mode authority changed before the tool executed")
        cm.validate_inner_args(tools[name], args)
        try:
            ctx = _permission_context(state, config, None, hook_dispatcher)
            with prepare.bind(ctx["thread_id"], hook_dispatcher, ctx["plugin_hooks"]):
                return await invoke_native(tools[name], deepcopy(args), timeout_s, guard=guard)
        except PermissionError as exc:
            return native_failure(str(exc))

    writer = get_stream_writer()

    async def emit(event, payload):
        if scope_current():
            writer({"ginno_code_mode": {"event": event, "payload": payload}})

    result = await drive(
        project_slug=project_slug, session_id=sid, assistant_message_id=ai.id,
        outer_call_id=tc["id"], origin_turn_id=metadata["originTurnId"],
        code=parsed.code, timeout_s=parsed.timeout_s, allowed_names=granted, scope_hash=scope_hash,
        authority_hash=authority_hash if current_scope == scope_hash else None,
        authorize=authorize, invoke=invoke, emit=emit, scope_check=scope_current,
        outer_authorize=authorize_outer, operation_scope=operation_scope,
        max_result_chars=int(context_settings().get("tool_output_max_chars", 20000)),
    )
    if result.get("status") == "success" and not scope_current():
        result.update(status="error", content=error_content("scope_changed"))
    return result


def _code_mode_batch_nodes(authority, hook_dispatcher, run_tools, project_slug, catalog, all_tools):
    def wait(batch, approval, *, targeted):
        return Command(goto="code_mode_wait", update={"code_mode_batch": {
            **batch, "approval": approval, "targeted": targeted,
        }})

    def commit(batch, ai, update):
        index = batch["index"] + 1
        done = index >= len(ai.tool_calls)
        if done and batch.get("injections"):
            update["messages"] = [*update.get("messages", []), *batch["injections"]]
        update["code_mode_batch"] = None if done else {
            "assistant_id": ai.id, "index": index, "injections": batch.get("injections", []),
        }
        return Command(goto="compact_check" if done else "code_mode_batch", update=update)

    async def wait_node(state: AgentState, config=None):
        batch = state["code_mode_batch"]
        approval = batch["approval"]
        answer = interrupt(approval)
        updated = {key: value for key, value in batch.items() if key not in ("approval", "targeted")}
        keys = ("runId", "parentToolCallId", "innerCallId", "approvalId")
        if batch["targeted"]:
            if isinstance(answer, dict) and all(answer.get(key) == approval[key] for key in keys):
                from .code_mode.store import accept_approval

                sid = str(config["configurable"]["thread_id"])
                accept_approval(project_slug, sid, answer)
        else:
            if not isinstance(answer, dict) or set(keys) & answer.keys() or answer.get("decision") not in ("allow", "deny"):
                return Command(goto="code_mode_wait")
            updated["ordinary_denied"] = answer["decision"] == "deny"
        return Command(goto="code_mode_batch", update={"code_mode_batch": updated})

    async def batch_node(state: AgentState, config=None):
        batch = state.get("code_mode_batch") or {"index": 0, "injections": []}
        ai = _calling_message(state, batch.get("assistant_id"))
        tc = ai.tool_calls[batch["index"]]
        batch = {**batch, "assistant_id": ai.id, "injections": list(batch.get("injections", []))}
        name, args = tc["name"], deepcopy(tc["args"])
        if tc.get("id") not in cm.native_call_ids(ai):
            snapshot = _disclosed_state(state, config)
            deferred = snapshot is not None and snapshot["mode"] == "deferred"
            if deferred:
                sid = config["configurable"]["thread_id"]
                candidates = [tool for tool in all_tools if tool.name == name]
                if name == "relay_answer" and (relay := _relay_tool_for_session(sid, execution=True)) is not None:
                    candidates.append(relay)
                entries = _disclosure_catalog(catalog, candidates, state, config)
                reason = ("Call tool_search on its own." if name == disclosure.SEARCH
                          else _disclosure_call_error(name, entries, snapshot))
                if reason:
                    msg = _blocked_tool_msg(tc, name, f"{BLOCK_PREFIX}{name}] {reason}", _turn_agent_id(state, config))
                    return commit(batch, ai, {"messages": [msg]})
            if "ordinary_args" not in batch:
                active_policy = PermissionPolicy.from_settings()
                result = await evaluate_tool_call(name, args, **_permission_context(state, config, active_policy, hook_dispatcher))
                if result.injection is not None:
                    batch["injections"].append(result.injection)
                if result.decision == "deny":
                    msg = _blocked_tool_msg(tc, name, f"{BLOCK_PREFIX}{name}] {result.reason}", _turn_agent_id(state, config))
                    return commit(batch, ai, {"messages": [msg]})
                if result.decision == "takeover":
                    msg = ToolMessage(
                        content=_takeover_content(result.value), tool_call_id=tc["id"], name=name,
                        status="error" if result.is_error else "success",
                    )
                    return commit(batch, ai, {"messages": [msg]})
                batch["ordinary_args"] = result.args
                if prepare.needs_scope(name, result.args, result.decision):
                    try:
                        sid = config["configurable"]["thread_id"]
                        batch["ordinary_stamp"] = prepare.authority(sid, hook_dispatcher)
                        batch["ordinary_scope"] = await prepare.admission(
                            sid, name, result.args, authority.primary or authority.workspace,
                        )
                    except AccessBlocked as exc:
                        msg = _blocked_tool_msg(tc, name, str(exc), _turn_agent_id(state, config),
                                                rejection=REJECTED.rejection(exc))
                        return commit(batch, ai, {"messages": [msg]})
                    except Exception:
                        msg = _blocked_tool_msg(tc, name, str(prepare.Veto("PREPARE_UNAVAILABLE")),
                                                _turn_agent_id(state, config),
                                                rejection=REJECTED.with_reason("PREPARE_UNAVAILABLE"))
                        return commit(batch, ai, {"messages": [msg]})
                if result.decision == "ask":
                    return wait(batch, _approval_request(name, result.args, batch.get("ordinary_scope")), targeted=False)
                # Checkpoint admission before an ordinary tool's own interrupt.
                return Command(goto="code_mode_batch", update={"code_mode_batch": batch})
            if batch.get("ordinary_denied"):
                _observe_permission_denial(config, name, batch["ordinary_args"])
                msg = _blocked_tool_msg(tc, name, f"{BLOCK_PREFIX}{name}] user denied", _turn_agent_id(state, config))
                return commit(batch, ai, {"messages": [msg]})
            effective_call = {**tc, "args": deepcopy(batch["ordinary_args"])}
            messages = [
                m.model_copy(update={"tool_calls": [effective_call]}) if m.id == ai.id else m
                for m in state.get("messages", [])
            ]
            update = await run_tools({
                **state, "messages": messages, "pending_tool_calls": [deepcopy(effective_call)],
                "dispatch_stamps": {tc["id"]: batch.get("ordinary_stamp")},
                "approval_scopes": {tc["id"]: batch.get("ordinary_scope")},
            }, config)
            if effective_call != tc:
                revised = ai.model_copy(update={"tool_calls": [
                    effective_call if i == batch["index"] else call for i, call in enumerate(ai.tool_calls)
                ]})
                update["messages"] = [revised, *update["messages"]]
            return commit(batch, ai, update)

        result = await _drive_code_mode_call(authority, hook_dispatcher, state, config, ai, tc, batch, project_slug)
        if result["phase"] == "waiting_approval":
            return wait(batch, result["approval"], targeted=True)
        msg = _code_mode_result(ai, tc, content=result["content"], status=result["status"], header=result.get("header"))
        return commit(batch, ai, {"messages": [msg]})

    return batch_node, wait_node
