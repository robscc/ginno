"""Resolve Ginno paths under ~/.ginno.

Mirrors the Claude Code ~/.claude layout: user project files live in
~/workspace/<proj>, agent metadata lives under ~/.ginno/projects/<slug>.
"""

from __future__ import annotations

import os
import unicodedata
from pathlib import Path

_GINNO_HOME_ENV = "GINNO_HOME"


def home() -> Path:
    """Root of all Ginno state. Override with $GINNO_HOME for tests."""
    override = os.environ.get(_GINNO_HOME_ENV)
    if override:
        return Path(override).expanduser().resolve()
    return Path.home() / ".ginno"


_DEFAULT_SETTINGS = {
    "default_provider": "custom",
    # UI + model reply language (lang.py, i18n-design.md §2):
    # "auto" (resolve from the OS locale) | "en" | "zh-CN".
    # The legacy "prompt_language" key is merged into this one at load.
    "language": "auto",
    # Privileged mode ON by default: allow every tool call without permission
    # prompts (toggle off in Settings → 通用 to re-enable per-tool checks).
    "bypass_permissions": True,
    "providers": {
        "anthropic": {
            "enabled": False,
            "protocol": "anthropic",
            "api_key": "",
            "default_model": "claude-3-7-sonnet-20250219",
            "base_url": "",
            "max_tokens": 4096,
            "temperature": 0.7,
            "timeout_s": 60,
        },
        "openai": {
            "enabled": False,
            "protocol": "openai",
            "api_key": "",
            "default_model": "gpt-4o",
            "base_url": "https://api.openai.com/v1",
            "org_id": "",
            "max_tokens": 8192,
        },
        "custom": {
            "enabled": False,
            "protocol": "openai-compatible",
            "name": "",
            "api_key": "",
            "base_url": "",
            "model": "",
            "max_tokens": 8192,
            "temperature": 0.7,
            "timeout_s": 60,
        },
    },
    "permissions": {
        "allow": ["Read(*)", "Glob(*)", "Grep(*)", "read_file", "glob_files", "grep_files", "parse_document", "web_search", "web_fetch", "mcp_vault_read_*", "mcp_vault_list_*", "mcp_vault_search_*", "mcp_vault_directory_*", "mcp_vault_get_*", "relay_answer"],
        "deny": ["Bash(rm -rf *)", "bash(rm -rf *)", "Bash(sudo *)", "bash(sudo *)", "Write(~/.ssh/**)", "Write(~/.gnupg/**)"],
        "ask": ["Bash(*)", "bash(*)", "Write(*)", "Edit(*)", "write_file", "edit_file", "mcp_vault_write_*", "mcp_vault_edit_*", "mcp_vault_create_*", "mcp_vault_move_*"],
    },
    "hooks": {},
    # Tool display labels: friendly names for tool call bubbles in the UI.
    # Keys are raw tool names (e.g. "write_file"), values are display labels
    # (e.g. "Writing file"; "|" separates several names, one is picked at random
    # per call). MCP tools (mcp_{server}_{tool}) are auto-detected and
    # shown as "Calling MCP: {server}" when no explicit mapping exists.
    "tool_labels": {
        "read_file": "Reading file",
        "write_file": "Writing file",
        "edit_file": "Editing file",
        "glob_files": "Searching files",
        "grep_files": "Searching content",
        "bash": "Running command",
        "parse_document": "Parsing document",
    },
    # Context engineering (docs/design/world-state-plan.md). All keys have
    # safe defaults in world_state.context_settings(); values here override.
    "context": {
        # Master switch for WorldState sections + change announcements (C1-C3)
        "world_state": True,
        # Anthropic cache_control breakpoint on the stable system layer (B3)
        "cache_control": True,
        # E2: middle-truncate tool outputs beyond this size before history
        "tool_output_max_chars": 20000,
        # Microcompact: at turn entry, replace stale tool outputs outside the
        # keep window with a placeholder (only outputs above min_chars)
        "microcompact_enabled": True,
        "microcompact_min_chars": 500,
        # E3: local history summarization when estimated tokens exceed threshold
        "compaction_enabled": True,
        "compact_threshold_tokens": 500000,
        "compact_keep_turns": 3,
        # E5: "delta" stores append-only message increments per checkpoint;
        # "full" restores the legacy every-step full snapshot
        "checkpoint_mode": "delta",
        # A6: skills index budget (chars) inside the stable system layer
        "skills_index_max_chars": 1500,
        # Anti-abuse cap on ask_user per turn: a model that can park the turn
        # cheaply will. Beyond it the tool refuses and the model must decide.
        "ask_user_max_per_turn": 3,
    },
    # Floating quick-chat window (docs/floating-window-design.md §1.2).
    # Read by the desktop shell (via the frontend's pin_apply_prefs) and the
    # settings UI; the Rust side never writes this file (PUT /api/settings is
    # a full-document overwrite — window geometry lives in floating.json).
    "floating": {
        # global-shortcut crate syntax; registration failure degrades to the
        # tray menu entry with a notice. ⇧⌘Space — deliberately NOT ⌃⌥Space
        # (macOS "select previous input source", a guaranteed IME conflict);
        # must match DEFAULT_HOTKEY in apps/desktop/src/lib.rs and
        # DEFAULT_FLOATING in apps/web/src/lib/pinPrefs.ts.
        "hotkey": "CommandOrControl+Shift+Space",
        # "quick" = own lightweight session; "follow" = mirror main window's
        # active session.
        "default_mode": "quick",
        # Opacity when the pin window is unfocused; 1.0 disables dimming.
        "inactive_opacity": 0.7,
        "visible_on_all_spaces": True,
        # "avoid" (default) = macOS native behavior: never join other apps'
        # fullscreen spaces; "overlay" = set FullScreenAuxiliary to cover them.
        "fullscreen_policy": "avoid",
        # Pill state only: ignore cursor events (pure status light).
        "pill_click_through": False,
        "show_on_launch": False,
    },
    "instincts": {
        "enabled": True,
        "capture": True,
        "inject_enabled": True,
        "inject_min_confidence": 0.7,
        "inject_max_n": 6,
        "inject_token_budget": 600,
        "template_threshold": 3,
        "decay_days": 90,
        "observer_model": "",
        "observer_model_id": "",
        "min_observations": 20,
        "correction_min_observations": 3,
        "analyze_gap_min": 5,
    },
    "knowledge": {
        "enabled": False,
        "vault_path": "",
        "raw_dir": "Ginno/Raw",
        "wiki_dir": "Ginno/Wiki",
        "research_dir": "Ginno/Research",
        "auto_inject": True,
        "inject_top_k": 5,
        "inject_min_score": 0.3,
        "rescan_interval_s": 60,
        "use_semantic": False,
        "capture": True,
        "auto_summarize": True,
        "pool_flush_threshold": 30,
        "summarize_model": "",
        "summarize_model_id": "",
        "memory_budget_chars": 3000,
    },
    # Claude Code Mods 兼容层 (claude-code-mods-design.md §9)。结构完整定义
    # 在 mods/bridge_utils.DEFAULT_MODS_SETTINGS;这里放同形默认值,迁移时
    # 只在缺键时补齐,用户键一律保留。
    "mods": {
        "enabled": True,
        "allowOverrideDenyRules": False,
        "nodePath": "",
        "brokerPath": "",
        "items": {},
    },
}

# Default MCP servers shipped with Ginno. Playwright gives every agent the ability
# to operate a real (headless) browser — navigate / screenshot / snapshot — which
# powers web end-to-end flows (e.g. open GitHub Trending, screenshot, analyze).
# `--browser chrome` reuses an installed Google Chrome so no Chromium download is
# needed; falls back gracefully (server skipped) when no browser is available.
_DEFAULT_MCP = {
    "mcpServers": {
        "playwright": {
            "transport": "stdio",
            "command": "npx",
            "args": ["-y", "@playwright/mcp@latest", "--headless", "--browser", "chrome"],
            # first-run `npx` install + headless Chrome launch can exceed the
            # default 15s; give the default browser MCP room to come up.
            "connect_timeout": 60,
        }
    }
}

_DEFAULT_MEMORY_INDEX = "# Ginno Memory\n\nLong-term memory entries. See [memory/](./memory/).\n"


def _migrate_settings(settings: dict) -> dict:
    """Upgrade an old single-`model`+`env` settings file to the providers shape.

    Only fills `providers` when it is absent, so the user's existing key/base_url
    (e.g. an OpenAI-compatible endpoint) is preserved instead of clobbered.
    """
    from copy import deepcopy

    if settings.get("providers"):
        return settings  # already new shape

    from . import providers as prov_mod  # local import: avoid cycle at module load

    provs = deepcopy(prov_mod.PROVIDER_DEFAULTS)
    old_model = settings.get("model", {}) or {}
    env = settings.get("env", {}) or {}
    mp = old_model.get("provider")
    mn = old_model.get("name")
    default = "custom"

    if mp == "anthropic":
        p = provs["anthropic"]
        p["enabled"] = True
        p["api_key"] = env.get("ANTHROPIC_API_KEY", "")
        if mn:
            p["default_model"] = mn
        default = "anthropic"
    elif mp == "openai":
        base = env.get("OPENAI_BASE_URL", "")
        if base:  # an explicit base_url means OpenAI-compatible → custom card
            p = provs["custom"]
            p["enabled"] = True
            p["api_key"] = env.get("OPENAI_API_KEY", "")
            p["base_url"] = base
            p["model"] = mn or ""
            p["name"] = p["name"] or "Migrated OpenAI-Compatible"
            default = "custom"
        else:
            p = provs["openai"]
            p["enabled"] = True
            p["api_key"] = env.get("OPENAI_API_KEY", "")
            if mn:
                p["default_model"] = mn
            default = "openai"

    settings["providers"] = provs
    settings.setdefault("default_provider", default)
    return settings


def _migrate_language(settings: dict) -> bool:
    """Merge the legacy ``prompt_language`` into ``language`` in place
    (i18n-design.md §2, one-shot at settings load + write back).

    旧 ``prompt_language=zh`` → ``zh-CN`` / ``=en`` → ``en``（行为不变）；
    两个键都没有 → ``auto``；已存在 ``language`` 时以它为准。``prompt_language``
    键移除。Returns True when the dict changed (caller writes back).
    """
    changed = False
    legacy = settings.pop("prompt_language", None)
    if legacy is not None:
        changed = True
    if not settings.get("language"):
        if legacy == "zh":
            settings["language"] = "zh-CN"
        elif legacy == "en":
            settings["language"] = "en"
        else:
            settings["language"] = "auto"
        changed = True
    return changed


def _migrate_mods(settings: dict) -> bool:
    """Fill in the ``mods`` block when absent (claude-code-mods-design.md §9).

    Only adds the key — never rewrites an existing block, so a user's
    grants/config survive every upgrade. Returns True when changed.
    """
    if "mods" in settings:
        return False
    from copy import deepcopy

    settings["mods"] = deepcopy(_DEFAULT_SETTINGS["mods"])
    return True


def _atomic_write_settings(text: str) -> None:
    """settings.json 的同目录原子写 + 0600（ensure_layout 专用最小实现；
    运行时读写统一走 settings_store——它在 paths 之上，这里不能反向依赖）。"""
    import os
    import secrets as _secrets

    p = home() / "settings.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.tmp-{os.getpid()}-{_secrets.token_hex(4)}")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, p)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def ensure_layout() -> None:
    """Create the standard ~/.ginno directory tree with seed defaults."""
    from ginno_runtime import jsonx as json

    root = home()
    for sub in (
        "memory",
        "projects",
        "skills",
        "mcp",
        "hooks",
        "vectorstore",
        "logs",
        "cache",
        "agents",
        "workflows",
        "knowledge",
        "usage",
        "schedule-runs",
        "mods",
        "teams",
        "instincts",
    ):
        (root / sub).mkdir(parents=True, exist_ok=True)

    settings = root / "settings.json"
    if not settings.exists() or settings.stat().st_size == 0:
        _atomic_write_settings(json.dumps(_DEFAULT_SETTINGS, indent=2))
    else:
        # migrate old shape in place (preserves user keys)
        try:
            data = json.loads(settings.read_text() or "{}")
            had_providers = "providers" in data
            _migrate_settings(data)
            # prompt_language → language (i18n-design.md §2); runs regardless
            # of the providers migration's early-return shape.
            lang_migrated = _migrate_language(data)
            mods_migrated = _migrate_mods(data)
            if not had_providers or lang_migrated or mods_migrated:
                _atomic_write_settings(json.dumps(data, indent=2))
        except json.JSONDecodeError:
            pass  # corrupt: 拒写保留原字节（settings_store 契约）

    config = root / "config.json"
    if not config.exists() or config.stat().st_size == 0:
        config.write_text(json.dumps({"theme": "dark"}, indent=2, ensure_ascii=False))

    mem = root / "MEMORY.md"
    if not mem.exists() or mem.stat().st_size == 0:
        mem.write_text(_DEFAULT_MEMORY_INDEX)

    mcp = root / "mcp" / "mcp.json"
    if not mcp.exists() or mcp.stat().st_size == 0:
        mcp.write_text(json.dumps(_DEFAULT_MCP, indent=2, ensure_ascii=False))

    todos = root / "todos.json"
    if not todos.exists():
        todos.write_text(json.dumps([], indent=2, ensure_ascii=False))

    # seed default agents (dev / research / writer)
    from .agents.registry import ensure_seeded  # local import: paths is imported by registry

    ensure_seeded()


def project_dir(slug: str) -> Path:
    """Agent metadata dir for a project slug."""
    return home() / "projects" / slug


CODE_MODE_STATE_DIR = "code-mode"


def is_code_mode_private_path(resolved_path: Path | str, *, resolved_home: Path | str | None = None) -> bool:
    """Recognize host-only interpreter state before workspace/mount exemptions."""
    path = str(resolved_path).casefold()
    if CODE_MODE_STATE_DIR not in path:
        return False
    root = Path(resolved_home) if resolved_home is not None else home().resolve()
    projects = unicodedata.normalize("NFC", str(root / "projects").casefold()) + os.sep
    path = unicodedata.normalize("NFC", path)
    if not path.startswith(projects):
        return False
    parts = path[len(projects):].split(os.sep, 2)
    return len(parts) >= 2 and parts[1] == CODE_MODE_STATE_DIR


def project_sessions_dir(slug: str) -> Path:
    return project_dir(slug) / "sessions"


def project_goals_path(slug: str) -> Path:
    """Per-project goal store: {session_id: goal} (at most one goal per session)."""
    return project_dir(slug) / "goals.json"


def project_skills_dir(slug: str) -> Path:
    return project_dir(slug) / "skills"


def global_skills_dir() -> Path:
    return home() / "skills"


def builtin_skills_dir() -> Path:
    """Skills shipped inside the runtime package (lowest precedence tier).

    Resolves against ``sys._MEIPASS`` in PyInstaller builds — ``.md`` data
    files are collected via the spec's ``datas`` entry, mirroring how the
    packaged web bundle is located (see server._web_out_dir).
    """
    import sys

    base = getattr(sys, "_MEIPASS", None)
    if base:
        return Path(base) / "ginno_runtime" / "skills" / "builtin"
    return Path(__file__).resolve().parent / "skills" / "builtin"


def mcp_config_path() -> Path:
    return home() / "mcp" / "mcp.json"


SESSION_MCP_TRUST_FILE = "session-trust.json"
SESSION_MCP_CREDENTIALS_DIR = "session-credentials"


def session_mcp_trust_path() -> Path:
    return home() / "mcp" / SESSION_MCP_TRUST_FILE


def session_mcp_credentials_dir() -> Path:
    return home() / "mcp" / SESSION_MCP_CREDENTIALS_DIR


def settings_path() -> Path:
    return home() / "settings.json"


def memory_index_path() -> Path:
    return home() / "MEMORY.md"


def memory_dir() -> Path:
    return home() / "memory"


def agents_dir() -> Path:
    return home() / "agents"


def todos_path() -> Path:
    return home() / "todos.json"


def teams_dir() -> Path:
    """AgentTeam 编制目录（agent-team-design.md §3.2）。

    每个团队一个 ``<team_id>.json``（成员实例、主会话、共享 workspace）。
    全局而非 per-project：团队自带 ``project_slug`` 字段指向它所属的项目，
    与 session 的归属解耦（待决问题 1 的当前取舍：绑 slug 但存全局，
    便于将来跨项目复用同一批成员）。"""
    return home() / "teams"


def team_path(team_id: str) -> Path:
    return teams_dir() / f"{team_id}.json"


def team_member_notes_dir(team_id: str, instance_id: str) -> Path:
    """实例记忆目录（§5.4）：``teams/<team_id>/members/<instance_id>/notes.md``。"""
    return teams_dir() / team_id / "members" / instance_id


def team_md_path(team_id: str) -> Path:
    """团队共享记忆（§5.4）：``teams/<team_id>/TEAM.md``，注入所有成员 turn。"""
    return teams_dir() / team_id / "TEAM.md"


def workflows_dir() -> Path:
    return home() / "workflows"


def workflow_cache_dir() -> Path:
    """Cross-run step result cache (result_cache.py): content-addressed by
    fingerprint, keyed per workflow definition (like workflows_dir, not the
    per-project workflow_runs_dir)."""
    return home() / "workflow_cache"


def workflow_runs_dir(slug: str) -> Path:
    return project_dir(slug) / "workflow_runs"


def artifacts_path(slug: str) -> Path:
    return project_dir(slug) / "artifacts.json"


def files_index_path(slug: str) -> Path:
    return project_dir(slug) / "files.json"


def session_index_path(slug: str) -> Path:
    return project_sessions_dir(slug) / "_index.json"


def usage_dir() -> Path:
    """Global token-usage telemetry (usage-stats-design.md).

    Append-only per-day JSONL request logs live here:
    ``requests-YYYY-MM-DD.jsonl`` (local-time dates)."""
    return home() / "usage"


def schedules_path() -> Path:
    """定时任务配置（scheduled-tasks-design.md §4.1）：任务定义 + 全局开关。"""
    return home() / "schedules.json"


def schedule_runs_dir() -> Path:
    """定时任务执行记录（scheduled-tasks-design.md §4.2）。

    Append-only per-day JSONL execution logs live here:
    ``runs-YYYY-MM-DD.jsonl`` (local-time dates)."""
    return home() / "schedule-runs"


def session_files_dir(slug: str, session_id: str) -> Path:
    """Per-session directory for user/agent files (uploads + analysis results).

    Created when a session is created; deliberately PRESERVED when the session
    is deleted (only the conversation checkpoint + index row are removed).
    Note: this is a *directory* `sessions/<session_id>/` and coexists with the
    checkpoint *file* `sessions/<session_id>.jsonl` (legacy `.json` from older
    builds) — the names differ, so never glob `sessions/<session_id>*` in
    cleanup code; target the exact checkpoint path from
    ``checkpointer.checkpoint_path`` / ``checkpointer.remove_checkpoint_files``.
    """
    return project_sessions_dir(slug) / session_id


def session_uploads_dir(slug: str, session_id: str) -> Path:
    """Where uploaded / drag-attached files for the session live."""
    return session_files_dir(slug, session_id) / "uploads"


# ---- knowledge / LLMWiki + memory refinery ----
def knowledge_dir() -> Path:
    return home() / "knowledge"


def memory_pool_dir() -> Path:
    return home() / "memory" / "pool"


def memory_drafts_dir() -> Path:
    """Draft queue: ``<draft_id>.md`` + ``<draft_id>.json`` per distillation run.

    Replaced the single-slot ``memory/draft.md`` (docs/dream-mode-design.md §5):
    one stuck draft used to block every later run forever.
    """
    return home() / "memory" / "drafts"


def memory_runs_path() -> Path:
    """Append-only run log for distillation (success / failed / skipped)."""
    return home() / "memory" / "runs.jsonl"


def memory_draft_path() -> Path:
    """Legacy single-slot draft — migrated into :func:`memory_drafts_dir` on
    startup; kept so old binaries and tests keep resolving."""
    return home() / "memory" / "draft.md"


def memory_draft_meta_path() -> Path:
    return home() / "memory" / "draft.json"


def agent_memory_index_path(agent_id: str) -> Path:
    """Per-agent private memory index (``agents/<id>/MEMORY.md``)."""
    return home() / "agents" / agent_id / "MEMORY.md"


def experiences_path() -> Path:
    return home() / "experiences.jsonl"


def watermarks_path() -> Path:
    return home() / "watermarks.json"


def a2a_dir() -> Path:
    """A2A 连接器状态目录（a2a-connector-design.md §5/§8）。

    出站 peer 注册表与 context 映射是**连接器状态**而非会话内容，独立于
    checkpoint 存储（§8.2 职责分离：不塞 checkpoint）。全局而非 per-project：
    peer 凭据与信任边界按远端 agent 划分，与 session 的项目归属解耦。"""
    return home() / "a2a"


def a2a_peers_path() -> Path:
    """出站 peer 注册表（``a2a/peers.json``，设计 §5/§12.B）。"""
    return a2a_dir() / "peers.json"


def a2a_contexts_path() -> Path:
    """出站 context 映射（``a2a/contexts.json``，设计 §8.2）。

    key 为 ``<ginno_sid>:<peer_slug>``；一个 Ginno session 对多个 peer
    各持一条 contextId（1:1 映射，追问同 context 开新 task）。"""
    return a2a_dir() / "contexts.json"
