"""Hook event dispatcher.

Settings format (Claude-Code-inspired):

    ~/.ginno/settings.json
    {
      "hooks": {
        "PreToolUse":     [{"matcher": "bash", "command": "python ~/.ginno/hooks/pre_bash.py"}],
        "PostToolUse":    [{"matcher": "write_file", "command": "..."}],
        "UserPromptSubmit":[{"command": "..."}],
        "Stop":           [{"command": "..."}],
        "SessionStart":   [{"command": "..."}]
      }
    }

Prepare receives only event, tool, backend and operation_id. Return JSON with a
boolean block field or exit successfully with no output. The entire list shares
a two-second deadline. Failures veto the attempted operation. Hook output is
never forwarded to the user or model for this event.

Tool names are the lowercase runtime names (`bash`, `write_file`, `read_file`,
`render_widget` …); matching is case-insensitive so a legacy `"Bash"` still
fires.

Dispatcher pipes a JSON context to the hook process stdin and reads a JSON
response on stdout. Response fields:
  - {"block": true, "reason": "..."}   → block the action
  - {"inject": "..."}                  → add context to state
  - {"rewrite": "..."}                 → rewrite the user prompt
"""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from ginno_runtime import jsonx as json

from .. import paths
from .. import settings_store
from .grants import SETTINGS_HOOK_MOD, classic_grant_for, classify_hook_command

log = logging.getLogger("ginno.hooks")

HookEventName = Literal[
    "SessionStart",
    "UserPromptSubmit",
    "PreToolUse",
    "Prepare",
    "PostToolUse",
    "Stop",
    "SessionEnd",
]


@dataclass
class HookEvent:
    name: HookEventName
    context: dict[str, Any]


@dataclass
class HookResult:
    block: bool = False
    reason: str = ""
    inject: str | None = None
    rewrite: str | None = None


class HookDispatcher:
    def __init__(self, settings: dict[str, Any] | None = None) -> None:
        self.settings = settings or {}
        # Plugin hooks (claude-code-mods-design.md §10): classic-shape
        # ``hooks/hooks.json`` entries from installed mods, flattened to the
        # same {matcher, command} shape as settings hooks. ``plugin_root``
        # rides into the child env as CLAUDE_PLUGIN_ROOT. The "modules" JS
        # shape never lands here — those hooks go to the mods broker.
        self._plugin_hooks: dict[HookEventName, list[dict[str, Any]]] = {}

    @classmethod
    def from_settings(cls) -> "HookDispatcher":
        # 损坏 fail-closed（settings-integrity）：hooks 是任意 shell，损坏
        # 文档不可信——返回空 dispatcher（不执行任何 hook），绝不 raise
        # 炸掉 startup（startup_tasks 在无 try 包裹下调用此处）。
        doc = settings_store.load_doc()
        if doc.corrupt:
            log.warning(
                "hooks_disabled_settings_corrupt error=%s", doc.error
            )
            return cls(settings={})
        return cls(settings=doc.data if doc.status == settings_store.STATUS_OK else {})

    def _hooks_for(
        self, event: HookEventName, matcher: str | None, *, include_plugin: bool = True
    ) -> list[dict[str, Any]]:
        hooks = self.settings.get("hooks", {}).get(event, [])

        def _matches(entry: dict[str, Any]) -> bool:
            # Case-insensitive: the docs historically said "Bash" while the
            # tool is `bash`, so a copied matcher silently never fired
            # (HOOK-01). An empty matcher matches every tool.
            want = str(entry.get("matcher") or "").strip().lower()
            if not want:
                return True
            return matcher is not None and want == str(matcher).strip().lower()

        # include_plugin=False：headless 定时任务会话（type=scheduled）不加载
        # Claude Mods 的 plugin hooks——它们的 grants 默认 ask，危险命令会在
        # 每次任务执行时触发「Mods 授权拦截」toast（2026-10-28）。用户自己
        # settings.json 里的经典 hooks 不受影响。
        plugin = self._plugin_hooks.get(event, []) if include_plugin else []
        if matcher is None:
            return [h for h in hooks if not h.get("matcher")] + [
                h for h in plugin if not h.get("matcher")
            ]
        return [h for h in hooks if _matches(h)] + [h for h in plugin if _matches(h)]

    def register_plugin(self, name: str, hooks_doc: dict[str, Any], plugin_root: str) -> int:
        """Register one mod's classic-shape hooks.json::

            {"hooks": {"SessionStart": [{"hooks": [
                {"type": "command", "command": "${CLAUDE_PLUGIN_ROOT}/hooks/x.sh"}
            ]}]}}

        Returns the number of commands registered. Idempotent per plugin: a
        re-registration (settings-page reload / reinstall) replaces the
        previous entries of the same plugin name. ${CLAUDE_PLUGIN_ROOT} in the
        command is substituted literally; the env var is injected too so
        scripts the hook spawns can resolve it."""
        groups = hooks_doc.get("hooks") if isinstance(hooks_doc, dict) else None
        if not isinstance(groups, dict):
            return 0
        # Drop this plugin's previous entries (re-registration = replace).
        for evt in list(self._plugin_hooks):
            self._plugin_hooks[evt] = [
                h for h in self._plugin_hooks[evt] if h.get("plugin") != name
            ]
        count = 0
        for event, entries in groups.items():
            if event not in HookEventName.__args__ or not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                matcher = entry.get("matcher") or None
                for hook in entry.get("hooks") or []:
                    if not isinstance(hook, dict) or hook.get("type") not in (None, "command"):
                        continue
                    cmd = hook.get("command")
                    if not cmd:
                        continue
                    self._plugin_hooks.setdefault(event, []).append(
                        {
                            "matcher": matcher if isinstance(matcher, str) else None,
                            "command": str(cmd).replace("${CLAUDE_PLUGIN_ROOT}", plugin_root),
                            "plugin": name,
                            "plugin_root": plugin_root,
                        }
                    )
                    count += 1
        return count

    def unregister_plugin(self, name: str) -> int:
        """Drop every hook entry of one plugin (uninstall). register_plugin
        only REPLACES same-name entries, so a plugin that vanishes from disk
        keeps haunting the dispatcher without this. Returns the removed
        count."""
        removed = 0
        for evt in list(self._plugin_hooks):
            kept = [h for h in self._plugin_hooks[evt] if h.get("plugin") != name]
            removed += len(self._plugin_hooks[evt]) - len(kept)
            if kept:
                self._plugin_hooks[evt] = kept
            else:
                del self._plugin_hooks[evt]
        return removed

    def plugin_hook_count(self) -> int:
        return sum(len(v) for v in self._plugin_hooks.values())

    def _notify_grant_blocked(self, mod: str, cmd: str, danger: list[str]) -> None:
        """Toast the user that a dangerous hook command was refused by the
        default ``ask`` grant (fire-and-forget; never raises). The frontend
        consumes the same ``mod.toast`` WS event broker toasts ride."""
        try:
            from ..server_shared import spawn_bg

            spawn_bg(self._push_grant_blocked_toast(mod, cmd, danger))
        except Exception:  # noqa: BLE001 — notification is best-effort
            log.exception("grants blocked-hook toast failed")

    @staticmethod
    async def _push_grant_blocked_toast(mod: str, cmd: str, danger: list[str]) -> None:
        try:
            from ..server_shared import _push_global_event

            await _push_global_event(
                "mod.toast",
                {
                    "level": "warn",
                    "text": (
                        f'Mods grants blocked a "{mod}" hook command '
                        f"({', '.join(danger)}) — denied by the default ask grant. "
                        "Allow it in the Mods settings page if you trust this mod."
                    ),
                    "i18n_key": "chat.mods.grantsBlocked",
                    "params": {
                        "mod": mod,
                        "cmd": cmd,
                        "danger": ", ".join(danger),
                    },
                },
            )
        except Exception:  # noqa: BLE001 — notification is best-effort
            pass

    async def dispatch(
        self, event: HookEvent, matcher: str | None = None, *, plugin_hooks: bool = True
    ) -> list[HookResult]:
        results: list[HookResult] = []
        strict = event.name == "Prepare"
        for h in self._hooks_for(event.name, matcher, include_plugin=plugin_hooks):
            cmd = h.get("command")
            if not cmd:
                if strict:
                    raise ValueError
                continue
            # Grants gate (§8 安全模型): classic hooks are arbitrary shell with
            # no broker IPC boundary in front of them, so dangerous commands
            # (package-manager installs / host settings writes — see
            # hooks/grants.py) are refused unless the mod's grant says allow.
            # Non-dangerous commands always run.
            mod = h.get("plugin") or SETTINGS_HOOK_MOD
            danger = sorted(classify_hook_command(cmd))
            if danger:
                grant = classic_grant_for(self.settings, mod)
                if grant != "allow":
                    if strict:
                        return [HookResult(block=True)]
                    log.warning(
                        "classic hook blocked by grants (mod=%s grant=%s danger=%s event=%s cmd=%.160r)",
                        mod,
                        grant,
                        ",".join(danger),
                        event.name,
                        cmd,
                    )
                    if grant == "ask":
                        # Denied by default: tell the user via the mods toast
                        # channel so they can flip the grant in Mods settings.
                        self._notify_grant_blocked(mod, cmd, danger)
                    continue
            # Plugin hooks run with CLAUDE_PLUGIN_ROOT=<mod dir> (§10 bridging).
            env: dict[str, str] | None = None
            root = h.get("plugin_root")
            if root:
                env = {**os.environ, "CLAUDE_PLUGIN_ROOT": str(root)}
            try:
                proc = await asyncio.create_subprocess_shell(
                    cmd,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=env,
                    **({"start_new_session": True} if strict else {}),
                )
                payload = json.dumps({"event": event.name, **event.context})
                try:
                    stdout, _ = await proc.communicate(payload.encode())
                except asyncio.CancelledError:
                    if strict:
                        import signal
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        await proc.wait()
                    raise
                if strict and proc.returncode != 0:
                    raise ValueError
                if stdout:
                    data = json.loads(stdout)
                    if strict:
                        if not isinstance(data, dict) or type(data.get('block')) is not bool:
                            raise ValueError
                        if data['block']:
                            return [HookResult(block=True)]
                    results.append(
                        HookResult(
                            block=bool(data.get("block", False)),
                            reason=data.get("reason", ""),
                            inject=data.get("inject"),
                            rewrite=data.get("rewrite"),
                        )
                    )
            except Exception:
                if strict:
                    raise
                continue
        return results
