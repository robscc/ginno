"""Skill tools: use_skill / list_skills / install_skills / uninstall_skill.

``use_skill`` is how the model auto-invokes a skill (the user can still
slash-invoke via ``/<name>``). The other three manage Ginno-owned storage
(~/.ginno/skills and the project skills dir) so the permission node treats
them like the todo/workflow tools — never prompts (writes to the user's
own files/shell stay gated by the regular policy via bash/write_file).

Current-agent installs use normal permission checks and the bound role only.
``install_skills`` can additionally target a REPO's ``.claude/skills`` — the
fix for the 2026-09-17 incident, where "导入 skill" was ambiguous between
Ginno's dirs and the repo the session had been scaffolding, and the model
silently picked Ginno. That target writes into the user's repo, so it is
allowlisted to project roots this session actually discovered or mounted
(``projects.py``), and it is NOT exempt from the permission policy the way the
Ginno-owned targets are (see ``graph.py``).

Like the builtin tools they are built per session so listing knows the
session's project scope; the model never sees a project_slug parameter.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from langchain_core.tools import tool

from ginno_runtime import jsonx as json

from .. import paths
from .. import projects as projects_mod
from ..lang import t
from ..skills.installer import import_agent_skills, import_skills_from_dir
from ..skills.installer import uninstall_skill as _uninstall
from ..skills.loader import GLOBAL_SOURCE_ID, SkillLoader, _parse_skill_file, wrap_skill_body
from ..skills.policy import SkillScope, agent_skills_dir

SKILL_TOOL_NAMES = {"use_skill", "list_skills", "install_skills", "uninstall_skill"}


def build_skill_tools(
    project_slug: str | None = None,
    session_id: str | None = None,
    primary_path: str | None = None,
    skill_dirs: list[str] | None = None,
    skill_access_roots: tuple[str, ...] = (),
    agent_id: str | None = None,
) -> list:
    """``agent_id`` = 绑定该工具集的角色（技能策略的锚点）。给了它，use_skill /
    list_skills 就与索引、斜杠、sticky 走同一份 :func:`resolve_effective_policy`
    决策；会话禁用与子任务上限按 ``session_id`` 在调用时解析（下一 turn 生效）。"""
    slug = project_slug or ""
    aid = str(agent_id or "")

    def _scope() -> SkillScope | None:
        if not agent_id and not session_id:
            return None  # 无角色无会话（列举端点/测试）：旧语义
        return SkillScope.for_session(
            agent_id=agent_id or None,
            session_id=session_id,
            project_slug=slug or None,
            skill_dirs=skill_dirs or [],
            access_roots=skill_access_roots,
        )

    def _loader() -> SkillLoader:
        return SkillLoader(
            project_slug=slug or None,
            extra_dirs=tuple(skill_dirs or []),
            access_roots=skill_access_roots,
            scope=_scope(),
        )

    def _known_repo_roots() -> list[str]:
        """Project roots this session may install into.

        Auto-discovered repos first (the incident's case: a repo the agent
        only ever touched by absolute path), then an explicitly mounted
        ★primary dir.
        """
        roots: list[str] = []
        if slug and session_id:
            roots = [p["path"] for p in projects_mod.known(slug, session_id)]
        pp = (primary_path or "").strip()
        if pp and pp not in roots:
            roots.insert(0, pp)
        return roots

    def _resolve_repo_dir(raw: str) -> tuple[Path | None, str]:
        """→ (``<repo>/.claude/skills``, error string). Strict allowlist.

        This tool is in the never-prompt class for its Ginno-owned targets;
        letting it write to an arbitrary ``.claude/skills`` anywhere on disk
        would be a capability escalation. A plausible-but-wrong guess is
        exactly how an unlogged write happens, so refuse and name the
        candidates instead.
        """
        val = (raw or "").strip()
        if not val:
            return None, t(
                "target=repo requires project_dir (absolute path of the repo root)",
                "target=repo 需要 project_dir（仓库根目录的绝对路径）")
        p = Path(val).expanduser()
        if not p.is_absolute():
            return None, t(f"project_dir must be an absolute path: {val}",
                           f"project_dir 必须是绝对路径：{val}")
        try:
            p = p.resolve()
        except OSError:
            return None, t(f"project_dir could not be resolved: {val}",
                           f"project_dir 无法解析：{val}")
        allowed = _known_repo_roots()
        if str(p) not in allowed:
            if allowed:
                cand = t("; candidates: " + ", ".join(allowed),
                         "；可选：" + "，".join(allowed))
            else:
                cand = t(" (no project directories recognized in this session yet)",
                         "（本会话尚未识别出项目目录）")
            return None, t(
                f"{p} is not among the project directories known to this "
                f"session{cand}. Do not invent paths — if the user wants it "
                "installed elsewhere, confirm with them via ask_user first.",
                f"{p} 不在本会话已知的项目目录内{cand}。"
                "不要臆造路径 —— 若用户想装到别处，先用 ask_user 与他确认。")
        return projects_mod.claude_skills_dir(p), ""

    @tool
    def use_skill(name: str, request: str = "") -> str:
        """Load a skill's instructions and follow them for this request.

        Call this when an available skill matches the user's intent (billing,
        platform ops, research playbooks, …) instead of asking the user to
        type /<name>. ``name`` is the skill id from the skills index;
        ``request`` is the user's concrete ask (passed through as the skill
        argument). Returns the skill body, or an error string.
        """
        loader = _loader()
        skill = loader.get(name)  # 被策略排除 → None，且不读正文（鉴权先于加载）
        policy = loader.policy()
        if skill is None:
            if policy is not None:
                # 点名技能与原因：角色关闭 / 未选 / 来源缺失 / 子任务上限 / 会话禁用。
                return policy.denial(name) or f"[error] unknown skill: {name}"
            # 无角色锚点（旧调用方）：退回会话级黑名单（2026-11-12 P0，内置豁免）。
            try:
                from ..session_meta import _find_meta
                from ..tool_policy import skill_denial

                _m = _find_meta(session_id or "")
                _denial = skill_denial(name, (_m[0] if _m else None) or {})
                if _denial:
                    return _denial
            except Exception:  # noqa: BLE001 — 策略查询失败绝不挡 skill
                pass
            return f"[error] unknown skill: {name}"
        if name == "browser":
            # Same gate as the skills index (world_state._browser_tools_enabled):
            # with browser disabled the browser_* tools don't exist, so
            # activating the skill would bind nothing. The error return also
            # keeps it off active_skills / sticky_skills (the tools node
            # only records non-error use_skill results).
            from ..world_state import _browser_tools_enabled

            if not _browser_tools_enabled():
                return (
                    "[error] browser toolset is disabled in settings — the "
                    "browser skill cannot be activated."
                )
        if not skill.model_invocable():
            return (
                f"[error] skill {name!r} is user-invocable only "
                f"(the user must type /{name} themselves)."
            )
        if not skill.body:
            return f"[error] skill {name!r} has an empty body."
        out = wrap_skill_body(skill, (request or "").strip())
        info = skill.integrity or {}
        scripts = info.get("install_scripts") or []
        approved = set(info.get("approved_scripts") or [])
        unapproved = [s for s in scripts if s.get("path") not in approved]
        if unapproved:
            listed = ", ".join(str(s.get("path") or s.get("id")) for s in unapproved)
            out += (
                "\n\n[install gate] This skill ships install scripts that the user has NOT "
                f"approved: {listed}. Do not run them; ask the user to review and approve "
                "them in Settings -> Skills first."
            )
        gaps = _tool_gaps(policy, skill, name)
        if gaps:
            # 依赖缺口只提示，绝不自动授权：缺的工具这次调用就是调不到。
            out += (
                "\n\n[!] Tool dependency gap: " + ", ".join(f"`{g}`" for g in gaps)
                + " is declared by this skill but not available in this session, so the"
                " steps that need it cannot run. No permission was granted automatically —"
                " tell the user which tool is missing and where it is configured"
                " (session context manager / the agent's tool allowlist)."
            )
        return out

    def _tool_gaps(policy, skill, name: str) -> list[str]:
        """依赖缺口：优先按本会话实际绑定的工具名判断；会话未注册时退回角色
        工具白名单模式。两者都拿不到 → 不提示（依赖未知 ≠ 无缺口）。"""
        if policy is None:
            return []
        try:
            from .. import server_shared
            from ..skills.policy import declared_tool_gaps, unmet_tools

            from ..graph_prompts import tool_allowed

            sess = server_shared._SESSIONS.get(session_id or "") if session_id else None
            agent = _agent()
            # 会话绑定清单是 persona 过滤**之前**的全量 built 工具（角色过滤在每次
            # 请求 / 执行时才跑），所以必须再过一遍角色白名单，否则角色已撤销的
            # 工具（如 write_file）会被误判为「无缺口」。
            names = [
                n for n in ((sess or {}).get("all_tool_names") or [])
                if tool_allowed(agent, n)
            ]
            if names:
                return unmet_tools(skill, names) or []
            return declared_tool_gaps(skill, list(getattr(agent, "tools_allow", None) or []))
        except Exception:  # noqa: BLE001 — 缺口提示失败不影响技能加载
            return []

    def _agent():
        from ..agents.registry import get_agent

        return get_agent(agent_id) if agent_id else None

    @tool
    def list_skills() -> str:
        """List installed skills (including visible current-agent skills) with their location.

        Each line: ``- <name> [<scope>] <description> (<dir>)``. Use this to
        check what is already installed before installing or uninstalling.
        ``[claude:<repo>]`` entries are repo ``.claude/skills`` trees that
        belong to OTHER agents — Ginno can list and install there, but never
        loads them into its own skill index.
        """
        lines: list[str] = []
        seen: set[str] = set()
        # 与索引 / use_skill 同一份决策：被角色策略、子任务上限或会话禁用排除的
        # 技能不列入可用集合；同名多来源时只列当前绑定的那一个。
        try:
            policy = _loader().policy()
        except Exception:  # noqa: BLE001 — 策略解析失败不挡列举
            policy = None

        def _shown(name: str, scope: str, source_id: str) -> bool:
            if policy is None:
                return True
            entry = policy.visible().get(name)
            return entry is not None and entry.scope == scope and (
                scope != "session" or entry.source_id == source_id
            )

        def _scan(root, scope: str, source_id: str, *, governed: bool = True) -> None:
            if not root.exists():
                return
            for p in sorted(root.glob("*/SKILL.md")):
                s = _parse_skill_file(p, include_body=False)  # 列举只读 frontmatter
                name = s.name if s else p.parent.name
                if name in seen or (governed and not _shown(name, scope, source_id)):
                    continue
                if governed and scope in ("global", "project", "agent"):
                    from ..skills import integrity

                    info = integrity.inspect_skill_dir(p.parent, scope, source_id, name)
                    if info["status"] in integrity.BLOCKED_STATUSES:
                        continue  # 待确认 / 内容已变更：运行时不提供
                seen.add(name)
                desc = (s.description if s else "") or ""
                lines.append(f"- {name} [{scope}] {desc} ({p.parent})".rstrip())

        # Session discovery is private to this tool closure, never installed.
        if skill_dirs:
            for sk in SkillLoader(scope=_scope()).load(include_body=False):
                if sk.path and any(sk.path.is_relative_to(Path(d)) for d in skill_dirs):
                    if not _shown(sk.name, "session", sk.source_id):
                        continue
                    seen.add(sk.name)
                    lines.append(f"- {sk.name} [session] {sk.description} ({sk.path.parent})")

        # Repo copies first — farthest from Ginno's own storage. They belong to
        # OTHER agents (never loaded into this session), so no policy applies.
        for root in _known_repo_roots():
            _scan(projects_mod.claude_skills_dir(root), f"claude:{Path(root).name}", "", governed=False)
        # Project-scoped next: on a name conflict it overrides the global one.
        if slug:
            _scan(paths.project_skills_dir(slug), "project", slug)
        own = agent_skills_dir(aid)
        if own is not None and policy is not None:
            _scan(own, "agent", aid)
        _scan(paths.global_skills_dir(), "global", GLOBAL_SOURCE_ID)
        if not lines:
            return "No skills installed."
        return "\n".join(lines)

    @tool
    def install_skills(
        path: str,
        target: Literal["global", "project", "repo", "agent"] = "global",
        project_dir: str = "",
        overwrite: bool = False,
    ) -> str:
        """Install skill(s) from a local directory into one of four places.

        ``target``:
        * ``"global"`` (default) → ``~/.ginno/skills`` — every session sees it.
        * ``"project"`` → ``~/.ginno/projects/<this project>/skills`` — this
          project only; a same-named global skill is overridden by it.
        * ``"agent"`` → current agent only. Use an absolute source path in the
          workspace or mounted directories. No agent id may be supplied.
          Permissions and skill policy stay unchanged.
        * ``"repo"`` → ``<project_dir>/.claude/skills`` — for OTHER agents
          (Claude Code etc.) that read that repo. Requires ``project_dir``:
          the absolute path of a repo root this session has seen (listed in
          the conversation's project context). Ginno itself does NOT load
          skills from there.

        If the user did not specify a target, ask_user FIRST. Set overwrite=true
        only when the user explicitly requests replacement.

        ``path`` may be a directory containing one or more ``<skill>/SKILL.md``
        sub-directories (the usual case after cloning a skill collection repo),
        or a single skill directory containing ``SKILL.md`` itself. The whole
        skill directory (scripts, reference files, ...) is copied, so
        script-backed skills keep working. Existing skills are skipped unless
        ``overwrite`` is true. Returns a JSON report {ok, scanned, imported,
        skipped, errors}.
        """
        if target == "agent":
            roots = skill_access_roots + ((primary_path,) if primary_path else ())
            report = import_agent_skills(path, aid, overwrite, access_roots=roots)
            return json.dumps(report, ensure_ascii=False)
        if target == "project":
            if not slug:
                return json.dumps(
                    {"ok": False, "error": t(
                        "target=project requires the session's project_slug",
                        "target=project 需要会话的 project_slug")},
                    ensure_ascii=False,
                )
            dest = paths.project_skills_dir(slug)
        elif target == "repo":
            dest, err = _resolve_repo_dir(project_dir)
            if dest is None:
                return json.dumps({"ok": False, "error": err}, ensure_ascii=False)
        else:
            dest = paths.global_skills_dir()
        report = import_skills_from_dir(path, overwrite=overwrite, dest_root=dest)
        return json.dumps(report, ensure_ascii=False)

    @tool
    def uninstall_skill(
        name: str,
        scope: Literal["auto", "global", "project", "repo"] = "auto",
        project_dir: str = "",
    ) -> str:
        """Uninstall a skill by name.

        ``scope="auto"`` (default) removes the project-scoped copy first, then
        the global one. ``scope="repo"`` removes ``<project_dir>/.claude/skills
        /<name>`` and requires the same allowlisted ``project_dir`` as
        install_skills(target="repo"). Returns a JSON report
        {ok, removed: ["repo"|"project"|"global", ...]} or {ok: false, error}.
        Use list_skills() to discover exact names.
        """
        repo_dir: str | None = None
        if scope == "repo":
            resolved, err = _resolve_repo_dir(project_dir)
            if resolved is None:
                return json.dumps({"ok": False, "error": err}, ensure_ascii=False)
            repo_dir = str(resolved.parent.parent)
        return json.dumps(
            _uninstall(
                name,
                project_slug=slug or None,
                repo_dir=repo_dir,
                scope=scope,
            ),
            ensure_ascii=False,
        )

    return [use_skill, list_skills, install_skills, uninstall_skill]