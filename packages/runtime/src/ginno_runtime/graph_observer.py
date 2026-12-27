"""Toolset-side observers for the main agent graph.

Split out of ``graph.py`` (structural refactor, no behavior change). Every
name here is re-exported from ``ginno_runtime.graph`` so existing callers and
tests keep importing it from there.
"""

from __future__ import annotations

from .lang import t

def _project_observer(project_slug: str | None, session_id: str | None):
    """Build the project-discovery hook for the file/shell tools (projects.py).

    Returns None without a session (workflow engine, listing endpoints) so
    those callers keep the pre-2026-09 behaviour. The note is emitted ONCE per
    project — ``record`` returns an entry only for a genuinely new root — so
    ordinary repos the agent works in stay quiet, and only a Claude-style
    project (``.claude`` / ``CLAUDE.md``) speaks up, because that is where the
    "install into the repo or into Ginno?" ambiguity actually lives.
    """
    if not (project_slug and session_id):
        return None
    from . import projects as projects_mod

    def _observe(p) -> str | None:
        entry = projects_mod.record(project_slug, session_id, p)
        if not entry or not entry.get("has_claude"):
            return None
        extra = (
            f", .claude/skills×{entry['claude_skills']}"
            if entry.get("claude_skills")
            else ""
        )
        return (
            f"\n\n[project] {entry['path']}"
            + t(
                f" ({', '.join(entry['markers'])}{extra}) recorded as a project root of "
                "this session; for \"import / install into the project\" requests it may "
                "be the target the user means — confirm first, do not default to Ginno's "
                "own directory.",
                f"（{', '.join(entry['markers'])}{extra}）"
                "已记录为本会话的项目根目录；涉及「导入/安装到项目里」时，它可能才是"
                "用户想的目标——先确认，不要默认装进 Ginno 自己的目录。",
            )
        )

    return _observe


def _server_web_search_active() -> bool:
    """True when the *currently selected* provider searches the web itself.

    Kept in lockstep with models.server_web_search_on — both read the same
    provider config, so the tool we skip here is exactly the one the gateway
    replaces. Any failure (no settings yet, provider mid-edit) falls back to
    Gin's own tool: the model can then search, which is the safer default.
    """
    try:
        from . import models as models_mod
        from . import providers as prov_mod

        pid = prov_mod.get_default_config()
        cfg = prov_mod.get_config(pid) if pid else None
        return bool(cfg) and models_mod.server_web_search_on(cfg)
    except Exception:
        return False
