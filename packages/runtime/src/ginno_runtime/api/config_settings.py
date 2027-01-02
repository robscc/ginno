"""General settings endpoints (split out of api/config.py).

Routes register on the shared router from :mod:`api.config_router`; every name
is re-exported from :mod:`api.config`.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Literal

from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, with_config
from starlette.concurrency import run_in_threadpool
from typing_extensions import TypedDict

from .. import env_store
from .. import paths
from .. import providers as prov_mod
from .. import server_shared as shared
from .. import settings_store
from ..api import env_settings as env_settings_api
from ..server_shared import _SESSIONS
from ..subagent_scheduler import SUBAGENT_MAX_CONCURRENT_LIMIT, SUBAGENT_MIN_CONCURRENT

from .config_router import router

# Same logger name as the pre-split module (ginno_runtime.api.config).
log = logging.getLogger("ginno_runtime.api.config")

# ---- settings (general) ----


@router.get("/api/settings")
def get_settings() -> dict:
    """三态呈现：missing → ``{}``；ok → 掩码后的文档；corrupt →
    ``{"parseError": ...}``（与 mcp config 端点同一约定）。

    corrupt 不得伪装成空文档返回——前端会把「空」当真值源做读改写，
    一次 PUT 就洗掉用户原字节。parseError 键本身就是「锁写 + 横幅报警」
    的信号；PUT 侧会剥掉该键。
    """
    doc = settings_store.load_doc()
    if doc.corrupt:
        return {"parseError": doc.error or "settings.json is corrupt"}
    if doc.status == settings_store.STATUS_MISSING:
        return {}
    # SEC-01: never hand provider keys back in plaintext. PUT restores them.
    return prov_mod.mask_settings(doc.data)


@router.get("/api/settings/tool-labels")
async def list_tool_label_names() -> dict[str, list[str]]:
    """Return names for display settings without installing tools or connecting servers."""
    from ..graph import build_all_tools
    from ..mcp.naming import is_mcp_tool_name
    from ..tools.browser_tools import BROWSER_TOOL_NAMES
    from ..tools.mod_tools import list_tools as list_mod_tools

    # Building browser tools binds upload paths. Use their existing name list here.
    tools = await run_in_threadpool(build_all_tools, include_browser=False)
    names = {tool.name for tool in tools}
    names.update(BROWSER_TOOL_NAMES)
    names.update(
        name for session in _SESSIONS.values()
        for name in session.get("all_tool_names") or ()
        if not is_mcp_tool_name(name)
    )
    if shared._mcp:
        names.update(shared._mcp.list_wrapped_tools())
    names.update(entry["fullName"] for entry in list_mod_tools())
    return {"names": sorted(names)}


@with_config(ConfigDict(extra="forbid", strict=True))
class RecapModel(TypedDict):
    provider: str
    model: str


@with_config(ConfigDict(extra="forbid", strict=True))
class GeneralSettingsPatch(TypedDict, total=False):
    recap_model: RecapModel | None
    language: Literal["auto", "en", "zh-CN"]
    bypass_permissions: bool
    background_tasks_max_concurrent: Annotated[int, Field(ge=1, le=128)]
    subagent_max_concurrent: Annotated[
        int, Field(ge=SUBAGENT_MIN_CONCURRENT, le=SUBAGENT_MAX_CONCURRENT_LIMIT)
    ]
    log_retention_days: Annotated[int, Field(ge=0, le=90)]
    rtk_enabled: bool
    tool_disclosure: Literal["full", "auto"]
    tool_output_offload: Literal["off", "spill"]
    restart_recovery: Literal["notify", "auto", "off"]
    notifications: dict
    floating: dict
    tool_labels: dict[str, str]
    tool_label_changes: dict[str, str | None]
    permissions: dict[str, list[str]]


_GENERAL_PREFERENCE_PATHS = {
    "subagent_max_concurrent": ("subagent", "max_concurrent"),
    "background_tasks_max_concurrent": ("background_tasks", "max_concurrent"),
    "log_retention_days": ("context", "log_retention_days"),
    "rtk_enabled": ("rtk", "enabled"),
    "tool_disclosure": ("context", "tool_disclosure"),
    "tool_output_offload": ("context", "tool_output_offload"),
    "restart_recovery": ("devswap", "lastwords", "mode"),
}


@router.patch("/api/settings", response_model=None)
def patch_general_settings(body: GeneralSettingsPatch) -> dict | JSONResponse:
    """Apply only the submitted preferences to the latest settings document."""

    class InvalidRecapModel(ValueError):
        pass

    def mutate(settings: dict) -> dict | None:
        changed = False
        for key, value in body.items():
            if key == "recap_model" and value is not None and not prov_mod.available_recap_model(settings, value):
                raise InvalidRecapModel
            if key == "tool_label_changes":
                stored = settings.get("tool_labels")
                current = stored if isinstance(stored, dict) else {}
                labels = current.copy()
                for name, label in value.items():
                    if label is None:
                        labels.pop(name, None)
                    else:
                        labels[name] = label
                if labels != current:
                    settings["tool_labels"] = labels
                    changed = True
                continue
            *parents, leaf = _GENERAL_PREFERENCE_PATHS.get(key, (key,))
            section = settings
            for parent in parents:
                existing = section.get(parent)
                if not isinstance(existing, dict):
                    existing = {}
                    section[parent] = existing
                section = existing
            if leaf not in section or section[leaf] != value:
                section[leaf] = value
                changed = True
        return settings if changed else None

    try:
        settings_store.update(mutate)
    except InvalidRecapModel:
        return JSONResponse(status_code=422, content={"ok": False, "error": "invalid_recap_model"})
    except settings_store.SettingsCorruptError as e:
        return env_settings_api.corrupt_response(e)
    except settings_store.SettingsWriteError as e:
        return JSONResponse(
            status_code=500,
            content={"ok": False, "error": "write_failed", "detail": str(e)},
        )
    return {"ok": True}


class ShellHandoffCommands(BaseModel):
    commands: dict[str, list[str]]
    revision: int


class PutShellHandoffCommands(BaseModel):
    model_config = ConfigDict(extra="forbid")

    commands: dict[str, list[str]] = Field(strict=True)
    ifRevision: int = Field(strict=True, ge=0)


def _handoff_commands(settings: dict) -> tuple[dict[str, list[str]], int]:
    """Read registered commands, dropping malformed entries instead of failing."""
    section = settings.get("background_tasks")
    section = section if isinstance(section, dict) else {}
    revision = section.get("shell_handoff_revision")
    commands: dict[str, list[str]] = {}
    raw = section.get("shell_handoff_commands")
    for cwd, entries in (raw.items() if isinstance(raw, dict) else ()):
        clean = sorted({entry for entry in entries if isinstance(entry, str) and entry} ) if isinstance(entries, list) else []
        if cwd and clean:
            commands[cwd] = clean
    return commands, revision if isinstance(revision, int) and revision >= 0 else 0


def _validate_handoff_commands(commands: dict[str, list[str]]) -> list[dict[str, str]]:
    from ..tools.shell_handoff import admissible

    errors: list[dict[str, str]] = []
    if len(commands) > 32 or sum(len(v) for v in commands.values()) > 256:
        return [{"cwd": "", "command": "", "error": "too_many"}]
    for cwd, entries in commands.items():
        directory = Path(cwd) if cwd.startswith("/") else None
        if directory is None or not directory.is_dir():
            errors.append({"cwd": cwd, "command": "", "error": "invalid_directory"})
            continue
        for command in entries:
            if not admissible(str(directory.resolve()), command):
                errors.append({"cwd": cwd, "command": command, "error": "unsupported_command"})
    return errors


@router.get("/api/settings/background-tasks/shell-handoff-commands", response_model=ShellHandoffCommands)
def get_shell_handoff_commands() -> ShellHandoffCommands | JSONResponse:
    doc = settings_store.load_doc()
    if doc.corrupt:
        return env_settings_api.corrupt_response(
            settings_store.SettingsCorruptError(doc.error, error=doc.error, path=str(doc.path))
        )
    commands, revision = _handoff_commands(doc.data)
    return ShellHandoffCommands(commands=commands, revision=revision)


def save_shell_handoff_commands(
    build: Callable[[dict[str, list[str]]], dict[str, list[str]]], expected_revision: int | None,
) -> dict[str, list[str]] | int | str:
    """Rewrite the registration list under the settings lock.

    ``build`` receives the currently stored (cleaned) commands and returns the
    new list. Returns ``{"commands", "revision"}``, or a failure marker for the
    caller to turn into a response: an HTTP status (409 / 500) or the corrupt
    file's error text. ``expected_revision`` of ``None`` skips the compare.
    """
    doc = settings_store.load_doc()
    if doc.corrupt:
        return doc.error or "corrupt"
    conflict: list[None] = []

    def mutate(settings: dict) -> dict | None:
        section = settings.get("background_tasks")
        section = dict(section) if isinstance(section, dict) else {}
        stored = section.get("shell_handoff_revision")
        revision = stored if isinstance(stored, int) and stored >= 0 else 0
        if expected_revision is not None and revision != expected_revision:
            conflict.append(None)
            return None
        normalized = build(_handoff_commands(settings)[0])
        if (section.get("shell_handoff_commands") == normalized
                and section.get("shell_handoff_revision") == revision):
            return None
        section.update(shell_handoff_commands=normalized, shell_handoff_revision=revision + 1)
        settings["background_tasks"] = section
        return settings

    try:
        settings_store.update(mutate)
    except settings_store.SettingsCorruptError as e:
        return e.error or str(e)
    except settings_store.SettingsWriteError:
        return 500
    if conflict:
        return 409
    commands, revision = _handoff_commands(settings_store.load_doc().data)
    return {"commands": commands, "revision": revision}


@router.put("/api/settings/background-tasks/shell-handoff-commands", response_model=ShellHandoffCommands)
def put_shell_handoff_commands(body: PutShellHandoffCommands) -> ShellHandoffCommands | JSONResponse:
    """Replace the whole registration list after validating every entry."""
    current, revision = _handoff_commands(settings_store.load_doc().data)
    if errors := _validate_handoff_commands(body.commands):
        return JSONResponse(status_code=422, content={"ok": False, "error": "invalid_commands", "errors": errors})
    # Canonical keys: the runtime looks registrations up by the resolved directory.
    normalized = {str(Path(cwd).resolve()): sorted(set(entries)) for cwd, entries in sorted(body.commands.items())}
    saved = save_shell_handoff_commands(lambda _: normalized, body.ifRevision)
    if saved == 409:
        return JSONResponse(status_code=409, content={"ok": False, "error": "revision_conflict",
                                                      "current": {"commands": current, "revision": revision}})
    if isinstance(saved, int):
        return _handoff_write_failed()
    if isinstance(saved, str):
        return env_settings_api.corrupt_response(
            settings_store.SettingsCorruptError(saved, error=saved, path=str(paths.settings_path()))
        )
    return ShellHandoffCommands(**saved)


def _handoff_write_failed() -> JSONResponse:
    return JSONResponse(status_code=500, content={"ok": False, "error": "write_failed"})


@router.put("/api/settings")
async def put_settings(data: dict) -> dict:
    prev_use_proxy = True

    def replace_general_settings(previous: dict) -> dict:
        nonlocal prev_use_proxy
        prev_use_proxy = prov_mod.use_system_proxy(previous)
        # Resolve round-tripped secrets against the same snapshot used for the write.
        updated = prov_mod.unmask_settings(data, previous)
        updated.pop("parseError", None)
        # Ignore stale masked placeholders without a stored secret (SEC-01).
        cleared = prov_mod.clear_masked_leaves(updated)
        if cleared:
            log.warning("settings_put_mask_placeholder_ignored fields=%s", ",".join(cleared[:10]))
        # Preserve the retired preference for older builds. New sessions no
        # longer read it, and whole-document writes cannot change it.
        key = settings_store.CODE_MODE_KEY
        if key in previous:
            updated[key] = previous[key]
        else:
            updated.pop(key, None)
        return updated

    try:
        data = settings_store.update(replace_general_settings)
    except settings_store.SettingsCorruptError as e:
        return env_settings_api.corrupt_response(e)
    except settings_store.SettingsWriteError as e:
        return JSONResponse(
            status_code=500,
            content={"ok": False, "error": "write_failed", "detail": str(e)},
        )
    # env 键集合可能随整文档变化：对齐每键 CAS 版本 token（env 未变则
    # token 保留，打开中的编辑器不失效）。
    env_store.after_full_document_write(data)
    new_use_proxy = prov_mod.use_system_proxy(data)
    if new_use_proxy != prev_use_proxy:
        # httpx clients freeze their proxy map at init — swap the lookup,
        # then drop every cache still holding clients built under the old
        # mode (apply_system_proxy also clears langchain_anthropic's shared
        # lru_cache'd clients).
        prov_mod.apply_system_proxy(new_use_proxy)
        _SESSIONS.clear()
    return {"ok": True}
