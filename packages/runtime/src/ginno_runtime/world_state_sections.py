"""WorldState sections（一）：environment / folder_rules / permissions / agent / skills。

从 world_state.py 拆出（纯搬移）：world_state 继续 re-export 全部符号，
外部调用方零改动。
"""

from __future__ import annotations

from datetime import datetime

from . import paths
from .context_activity import FOLDER_RULES
from .lang import t
from .permission.policy import PermissionPolicy, is_bypass_permissions
from .skills.loader import SkillLoader, session_access_roots
from .skills.policy import SkillScope, agent_skills_dir
from .world_state_core import (
    DEFAULT_SKILLS_INDEX_MAX_CHARS,
    SessionCtx,
    _agent_allowed_count,
    _agent_by_id,
    _platform_desc,
    _sha1,
    _weekdays,
)


def _ctx_settings() -> dict:
    """context 设置（经 world_state 命名空间解析）。

    settings 访问器定义在 world_state_core，但既有调用方/测试 patch 的是
    ``world_state.context_settings``——这里延迟按模块属性取值，保持原语义。
    """
    from . import world_state

    return world_state.context_settings()


class EnvironmentSection:
    """A1 — date/weekday/timezone/OS/ginno_home/workspace/project. Deliberately
    no clock time: hour/minute churn would break prefix stability; the model
    can `date`. Workspace was a frozen item (plan §9) until the 2026-08
    skill-install incident: without it the model probed `pwd`/`$HOME` and
    eventually globbed from the sidecar cwd ``/`` until the turn crashed. It
    is constant within a session, so prefix stability is preserved."""

    id = "environment"

    def snapshot(self, ctx: SessionCtx) -> dict | None:
        from . import context_folders as cf

        now = datetime.now().astimezone()
        folders: list[dict] = []
        for d in ctx.context_dirs or []:
            if not isinstance(d, dict):
                continue
            entry = {
                "id": d.get("id"),
                "name": d.get("name") or "",
                "path": d.get("path") or "",
                "access": d.get("access", "rw"),
                "privileged": bool(d.get("forced_ro")),
                "missing": bool(d.get("missing")),
                "primary": bool(ctx.primary_path) and d.get("path") == ctx.primary_path,
                "rule_file": None,
            }
            if not entry["missing"] and d.get("load_rules", True) and d.get("path"):
                rf = cf.rule_file_for(d["path"])
                entry["rule_file"] = rf.name if rf else None
            folders.append(entry)
        return {
            "date": now.strftime("%Y-%m-%d"),
            "weekday": _weekdays()[now.weekday()],
            "tz": f"{now.tzname()} (UTC{now.strftime('%z')})",
            "os": _platform_desc(),
            "ginno_home": str(paths.home()),
            "workspace": ctx.workspace or "",
            "project_slug": ctx.project_slug or "default",
            "context_folders": folders,
        }

    def render(self, snap: dict) -> str:
        folders = [f for f in snap.get("context_folders") or []]
        lines = [
            "<environment>",
            f"<date>{snap['date']} ({snap['weekday']})</date>",
            f"<timezone>{snap['tz']}</timezone>",
            f"<os>{snap['os']}</os>",
            t(
                f"<ginno_home>{snap['ginno_home']} — directory holding memory, skills, and settings</ginno_home>",
                f"<ginno_home>{snap['ginno_home']} — 记忆、skills、settings 所在目录</ginno_home>",
            ),
        ]
        if snap.get("workspace"):
            if folders:
                lines.append(
                    t(
                        f"<workspace>{snap['workspace']} — session files directory: uploaded "
                        "files and produced artifacts are written here (unless a ★primary "
                        "mount directory is set — that one is the cwd)</workspace>",
                        f"<workspace>{snap['workspace']} — 会话文件目录：上传文件与产物写在这里"
                        "（除非设有 ★primary 挂载目录，它才是 cwd）</workspace>",
                    )
                )
            else:
                lines.append(
                    t(
                        f"<workspace>{snap['workspace']} — working directory of this "
                        "session: the cwd of bash and the default base for file-tool "
                        "relative paths; artifact files are written here too</workspace>",
                        f"<workspace>{snap['workspace']} — 本会话工作目录：bash 的 cwd、"
                        "文件工具相对路径的默认位置；产物文件也写在这里</workspace>",
                    )
                )
        if folders:
            lines.append("<context_folders>")
            lines.append(
                t(
                    "The user mounted the following local directories for this session:",
                    "用户为本会话挂载了以下本地目录：",
                )
            )
            for f in folders:
                if f.get("missing"):
                    lines.append(
                        t(
                            f"- {f.get('name') or f.get('id')}: (directory missing, inactive)",
                            f"- {f.get('name') or f.get('id')}: （目录缺失，已失效）",
                        )
                    )
                    continue
                tag = "rw" if f.get("access") == "rw" else t("ro (read-only)", "ro 只读")
                if f.get("privileged"):
                    tag = "🛡 " + t("ro (read-only, privileged runtime data)", "ro 只读 · 特权运行时数据")
                star = " ★primary" if f.get("primary") else ""
                rule = (
                    t(f" ({f['rule_file']} loaded)", f"（{f['rule_file']} 已加载）")
                    if f.get("rule_file")
                    else ""
                )
                lines.append(f"- {f.get('name')}: {f.get('path')} [{tag}{star}]{rule}")
                if f.get("privileged"):
                    lines.append(
                        t(
                            "  ⚠ privileged mount: Ginno's runtime data (logs, session "
                            "history, usage). Read-only; the settings/config/mcp "
                            "credential files stay blocked. Never paste keys or "
                            "personal conversation content from here into external "
                            "services or replies.",
                            "  ⚠ 特权挂载：Ginno 的运行时数据（日志、会话历史、用量）。"
                            "只读；settings/config/mcp 凭据文件仍被拦截。绝不把其中"
                            "的密钥或个人对话内容粘贴到外部服务或回复里。",
                        )
                    )
            lines.append(
                t(
                    "Rules: access these directories via absolute paths or the root "
                    "argument of glob_files/grep_files; [ro (read-only)] directories must "
                    "not be written (write_file/edit_file will be rejected); file-tool "
                    "relative paths and bash's cwd are anchored at the ★primary directory "
                    "(the session files directory when none is set). settings/hooks and "
                    "other configuration inside these directories do not take effect — "
                    "only their rule file (if any) is injected.",
                    "规则：用绝对路径或 glob_files/grep_files 的 root 参数访问这些目录；"
                    "[ro 只读] 目录禁止写入（write_file/edit_file 会被拒绝）；"
                    "文件工具相对路径与 bash 的 cwd 以 ★primary 目录为准"
                    "（无 ★primary 时是会话文件目录）。目录内的 settings/hooks 等配置不生效，"
                    "只有其规则文件（如有）被注入。",
                )
            )
            lines.append("</context_folders>")
        lines.append(f"<project>{snap['project_slug']}</project>")
        lines.append("</environment>")
        return "\n".join(lines)

    def update_text(self, old: dict, new: dict) -> str | None:
        of = old.get("context_folders") or []
        nf = new.get("context_folders") or []
        if of != nf:
            names = [
                f"{f.get('name') or f.get('id')}"
                + t(" (missing, inactive)", "（已失效）")
                for f in nf
            ]
            if not names:
                return t(
                    "All context directories were unmounted in this session; back to the "
                    "session files directory only.",
                    "本会话已卸载全部上下文目录，恢复为仅会话文件目录。",
                )
            return (
                t(
                    "The context directories mounted in this session changed. Current: ",
                    "本会话挂载的上下文目录已变更，当前：",
                )
                + t(", ", "、").join(names)
                + t(".", "。")
            )
        if old.get("date") != new.get("date"):
            return t(
                f"Date updated to {new['date']} ({new['weekday']}).",
                f"日期已更新为 {new['date']}（{new['weekday']}）。",
            )
        return None  # remaining fields are static within a session


class FolderRulesSection:
    """Rule files of mounted context folders (docs/context-folders-design.md
    §4.2): each ``load_rules`` mount contributes its AGENTS.md / CLAUDE.md / GINNO.md
    text, namespaced by directory path (nearest-wins guidance on conflict).
    access ≠ config — ONLY the rule text is loaded from a mount, never its
    settings/hooks/skills. Char budgets: RULE_FILE_MAX_CHARS per file,
    RULES_TOTAL_MAX_CHARS across all mounts."""

    id = "folder_rules"

    def snapshot(self, ctx: SessionCtx) -> dict | None:
        from . import context_folders as cf

        rules: dict[str, dict] = {}
        for d in ctx.context_dirs or []:
            if not isinstance(d, dict) or d.get("missing") or not d.get("load_rules", True):
                continue
            path = (d.get("path") or "").strip()
            if not path:
                continue
            got = cf.read_rule_text(path)
            if not got:
                continue
            fname, text = got
            rules[path] = {
                "file": fname,
                "name": d.get("name") or "",
                "hash": _sha1(text),
                "text": text,
            }
        return rules or None

    def render(self, snap: dict) -> str:
        from . import context_folders as cf

        parts: list[str] = []
        total = 0
        for path, r in snap.items():
            text = r.get("text") or ""
            remaining = cf.RULES_TOTAL_MAX_CHARS - total
            if remaining <= 0:
                break
            if len(text) > remaining:
                text = text[:remaining] + t(
                    "\n…(total rule-injection budget exhausted; truncated)",
                    "\n…（规则注入总预算用尽，已截断）",
                )
            parts.append(
                f'<folder_rules path="{path}" file="{r.get("file")}">\n{text}\n</folder_rules>'
            )
            total += len(text)
        return "\n".join(parts)

    def update_text(self, old: dict, new: dict) -> str | None:
        return t(*FOLDER_RULES[0 if set(old or {}) != set(new or {}) else 1])


class PermissionsSection:
    """A3 — the model should know whether tools run privileged or gated."""

    id = "permissions"

    def snapshot(self, ctx: SessionCtx) -> dict | None:
        policy = PermissionPolicy.from_settings()
        return {
            "bypass": bool(is_bypass_permissions()),
            "allow": len(policy.allow),
            "deny": len(policy.deny),
            "ask": len(policy.ask),
        }

    def render(self, snap: dict) -> str:
        if snap["bypass"]:
            body = t(
                "Privileged mode: every tool call runs immediately, without user confirmation.",
                "特权模式：所有工具调用直接执行，无需用户确认。",
            )
        else:
            body = t(
                "Approval mode: tool calls match deny→ask→allow rules (currently "
                f"{snap['deny']} deny, {snap['ask']} ask, {snap['allow']} allow). On denial "
                "you receive a [blocked:...] message — switch to another approach or tell "
                "the user directly.",
                "审批模式：工具调用按 deny→ask→allow 规则匹配"
                f"（当前 deny {snap['deny']} 条、ask {snap['ask']} 条、allow {snap['allow']} 条），"
                "被拒时你会收到 [blocked:...] 消息，请改用其他方式或直接向用户说明。",
            )
        return f"<permissions>\n{body}\n</permissions>"

    def update_text(self, old: dict, new: dict) -> str | None:
        if old.get("bypass") != new.get("bypass"):
            if new["bypass"]:
                return t(
                    "Switched to privileged mode: tool calls no longer require user "
                    "confirmation.",
                    "已切换为特权模式：工具调用不再需要用户确认。",
                )
            return t(
                "Switched to approval mode: some tool calls require user confirmation; on "
                "denial you receive a [blocked:...] message.",
                "已切换为审批模式：部分工具调用需要用户确认，被拒时你会收到 [blocked:...] 消息。",
            )
        if old != new:
            return t("The permission policy rules were updated.", "权限策略规则已更新。")
        return None



class AgentSection:
    """A4 — active persona + prompt fingerprint. Covers both mid-session agent
    switches and edits to the agent's prompt in Settings → Agent 管理 (which
    replaced the GINNO.md plan item)."""

    id = "agent"

    def snapshot(self, ctx: SessionCtx) -> dict | None:
        agent = ctx.agent or _agent_by_id(ctx.agent_id)
        if not agent:
            return None
        return {
            "agent_id": agent.id,
            "name": agent.name,
            "prompt_hash": _sha1(agent.system_prompt or ""),
            "tool_count": _agent_allowed_count(agent, ctx.all_tool_names),
        }

    def render(self, snap: dict) -> str:
        return (
            f"You are operating in this turn as **{snap['name']}** "
            f"({snap['tool_count']} tools available in this role)."
        )

    def update_text(self, old: dict, new: dict) -> str | None:
        lines: list[str] = []
        if old.get("agent_id") != new.get("agent_id"):
            line = t(
                f"Switched to **{new['name']}** ({new['tool_count']} tools available)",
                f"已切换为 **{new['name']}**（{new['tool_count']} 个可用工具）",
            )
            if old.get("name"):
                line += t(f", previously {old['name']}", f"，此前是 {old['name']}")
            lines.append(line + t(".", "。"))
        elif old.get("prompt_hash") != new.get("prompt_hash"):
            lines.append(
                t(
                    f"The persona prompt of **{new['name']}** was updated; effective from "
                    "this turn.",
                    f"**{new['name']}** 的角色设定（prompt）已更新，从本轮起生效。",
                )
            )
        elif old.get("tool_count") != new.get("tool_count"):
            lines.append(
                t(
                    f"Available tool count in your current role changed: "
                    f"{old.get('tool_count')} → {new['tool_count']}.",
                    f"你在当前角色下的可用工具数量变化：{old.get('tool_count')} → {new['tool_count']}。",
                )
            )
        return " ".join(lines) if lines else None


# install_skills management guidance (skills_management section body)
_SKILLS_INSTALL_EN = (
    "Installing a skill: first get the source onto the local machine (e.g. bash git "
    "clone), then call install_skills. path is a directory containing one or more "
    "<skill>/SKILL.md subdirectories, or a single skill directory. There are four "
    "targets, default global:\n"
    "- install_skills(path) / install_skills(path, target=\"global\")"
    " → ~/.ginno/skills/<name>/SKILL.md, visible to all sessions;\n"
    "- install_skills(path, target=\"project\")"
    " → ~/.ginno/projects/<this project>/skills/<name>/SKILL.md, this project only, "
    "same name overrides global;\n"
    "- install_skills(path, target=\"agent\") → current agent only, subject to its skill policy. "
    "Never pass an agent id or substitute another target.\n"
    "- install_skills(path, target=\"repo\", project_dir=\"<absolute path to the repo "
    "root>\") → <repo>/.claude/skills/<name>/SKILL.md, for external agents such as "
    "Claude Code; Ginno itself does not load skills from there (use_skill cannot "
    "reach them), but they can be listed."
    " project_dir must be a repo root this session has recognized or has mounted — "
    "see the <projects> section of each turn's [turn context].\n"
    "When the user only says \"import/install a skill\" without saying where, ask "
    "first with ask_user (global, project, current agent or repo); do not default to Ginno's own directory."
    " list_skills() shows what is installed (annotated by scope); uninstall_skill(name) "
    "does not remove private agent skills. Manage those in agent settings."
)
_SKILLS_INSTALL_ZH = (
    "安装 skill：先把源码取到本地（如用 bash git clone），再调用 install_skills。"
    "path 是含一个或多个 <skill>/SKILL.md 子目录的目录，或单个 skill 目录。"
    "目标有四个，默认 global：\n"
    "- install_skills(path) / install_skills(path, target=\"global\")"
    " → ~/.ginno/skills/<name>/SKILL.md，所有会话可见；\n"
    "- install_skills(path, target=\"project\")"
    " → ~/.ginno/projects/<本项目>/skills/<name>/SKILL.md，仅本项目，同名覆盖全局；\n"
    "- install_skills(path, target=\"agent\") → 仅当前智能体，仍受技能策略限制。不可指定其他角色或改装到别处。\n"
    "- install_skills(path, target=\"repo\", project_dir=\"<仓库根目录绝对路径>\")"
    " → <仓库>/.claude/skills/<name>/SKILL.md，供 Claude Code 等外部 agent 使用；"
    "Ginno 自己不加载那里的 skill（use_skill 够不到），但可以列出来。"
    "project_dir 必须是本会话已识别或已挂载的仓库根目录——见每轮 [turn context] "
    "的 <projects> 段。\n"
    "当用户只说「导入/安装 skill」而没说装哪时，先 ask_user 让用户选全局、本项目、当前智能体或仓库，"
    "不要默认装进 Ginno 自己的目录。"
    "list_skills() 查看已安装（按 scope 标注），专属技能请在智能体设置里卸载，其他作用域可用 uninstall_skill(name)。"
)


class SkillsSection:
    """A6 — one-line skill index with a char budget (descriptions dropped
    first, then whole entries, with a tail note so the model knows), PLUS the
    skills directories and how to install/uninstall (2026-08 incident: the
    model was asked to install a skill but knew neither where skills live nor
    that install_skills exists). The snapshot therefore exists even with ZERO
    skills installed — the install context is most needed exactly then."""

    id = "skills"

    def snapshot(self, ctx: SessionCtx) -> dict | None:
        from .graph import tool_allowed  # local import: avoid cycle

        # 统一运行时入口（agent-product-review v1.3 §5）：索引、list_skills、
        # use_skill、斜杠、sticky 共用 resolve_effective_policy 的同一份决策——
        # 角色策略（inherit/selected/none + deny）、子任务上限、会话禁用与平台
        # 开关在一次解析里收口；被排除的技能不进索引（豁免内置单列）。
        scope = SkillScope.for_session(
            agent_id=ctx.agent_id or None,
            session_id=ctx.session_id,
            project_slug=ctx.project_slug or None,
            skill_dirs=ctx.skill_dirs or [],
            access_roots=session_access_roots({"workspace": ctx.workspace, "context_dirs": ctx.context_dirs}),
        )
        if scope.session is None and ctx.tool_policy:
            # 会话未在运行时注册（列举/预览路径）：调用方带来的策略载体兜底。
            # 载体由服务端从已加载的会话 dict 构造（turn / graph_prompts /
            # context_breakdown），不是客户端参数——有它就算「会话定位到了」，
            # 不按未知 sid 归零。
            scope.session = ctx.tool_policy
            scope.session_missing = False
        skills = SkillLoader(scope=scope).load(include_body=False)
        names = sorted(s.name for s in skills)
        agent = ctx.agent or _agent_by_id(ctx.agent_id)
        own = agent_skills_dir(ctx.agent_id)
        return {
            "agent_dir": str(own) if own else None,
            "names": names,
            "index": self._budget_index(skills),
            "global_dir": str(paths.global_skills_dir()),
            "project_dir": str(paths.project_skills_dir(ctx.project_slug or "default")),
            "can_manage": bool(tool_allowed(agent, "install_skills")),
        }

    def _budget_index(self, skills) -> str:
        if not skills:
            return t("(No skills installed yet.)", "(尚未安装任何 skill。)")
        budget = int(
            _ctx_settings().get("skills_index_max_chars", DEFAULT_SKILLS_INDEX_MAX_CHARS)
        )
        header = (
            "Available skills. Call use_skill(name, request) when a skill matches"
            " the user's intent — do not ask the user to type /<name> yourself."
            " The user can also invoke one by starting a message with /<name>:"
        )
        lines = [s.system_prompt_snippet() for s in skills]
        kept: list[str] = []
        used = len(header)
        dropped = 0
        for line in lines:
            if used + len(line) + 1 > budget and kept:
                dropped += 1
                continue
            kept.append(line)
            used += len(line) + 1
        out = "\n".join([header] + kept)
        if dropped:
            out += t(
                f"\n({dropped} more skills are not listed due to the char budget; invoke "
                "them via use_skill or the / prefix.)",
                f"\n(另有 {dropped} 个 skill 因预算未列出，可用 use_skill 或 / 前缀调用。)",
            )
        return out

    def render(self, snap: dict) -> str:
        lines = [
            snap.get("index", ""),
            "<skills_management>",
            t(
                f"Global skills dir: {snap['global_dir']}/<name>/SKILL.md",
                f"全局 skills 目录: {snap['global_dir']}/<name>/SKILL.md",
            ),
            t(
                f"Project skills dir: {snap['project_dir']}/<name>/SKILL.md "
                "(same name overrides the global one)",
                f"项目 skills 目录: {snap['project_dir']}/<name>/SKILL.md（同名时覆盖全局）",
            ),
            t(
                "SKILL.md must contain YAML frontmatter (at least name and description).",
                "SKILL.md 需包含 YAML frontmatter（至少 name、description）。",
            ),
        ]
        if snap.get("agent_dir"):
            lines.append(t(
                f"Current agent skills dir: {snap['agent_dir']}/<name>/SKILL.md",
                f"当前智能体专属 skills 目录: {snap['agent_dir']}/<name>/SKILL.md",
            ))
        if snap.get("can_manage"):
            lines.append(t(_SKILLS_INSTALL_EN, _SKILLS_INSTALL_ZH))
        lines.append("</skills_management>")
        return "\n".join(p for p in lines if p)

    def update_text(self, old: dict, new: dict) -> str | None:
        old_names = set(old.get("names") or [])
        new_names = set(new.get("names") or [])
        if old_names == new_names:
            return None
        added = sorted(new_names - old_names)
        removed = sorted(old_names - new_names)
        parts = [
            t(
                f"count {len(old_names)} → {len(new_names)}",
                f"数量 {len(old_names)} → {len(new_names)}",
            )
        ]
        if added:
            parts.append(t("added " + ", ".join(added), "新增 " + ", ".join(added)))
        if removed:
            parts.append(t("removed " + ", ".join(removed), "移除 " + ", ".join(removed)))
        return (
            t("Skills updated: ", "Skills 已更新：")
            + t("; ", "；").join(parts)
            + t(".", "。")
        )
