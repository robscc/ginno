"""SKILL.md loader.

Skill format (Claude-Code-inspired):

    <package>/skills/builtin/<name>/SKILL.md         (built-in, ships with Ginno)
    ~/.ginno/skills/<name>/SKILL.md                  (global, user-installed)
    ~/.ginno/projects/<slug>/skills/<name>/SKILL.md  (project-scoped override)

Per-agent private skills (``agents/<id>/skills``) are an opt-in tier: only
loaders constructed with ``agent_id`` see them (see SkillLoader.agent_id).

Precedence on name conflict: builtin < global < project < agent < session (a user copy
overrides a built-in without breaking it; built-ins can't be deleted).
A copy that omits `tools:`/`sticky:` inherits those bindings from the
built-in it shadows, so an old copy can't orphan a lazy tool family.

    ---
    name: summarize-notes
    description: Summarize a set of Obsidian notes into a brief
    trigger: user-invocable       # or model-invocable | both
    tools: [read, write]
    ---

    # Skill body — instructions injected when triggered.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, replace
from typing import Any
from pathlib import Path

import yaml

import logging

from .. import paths
from . import cache as skill_cache
from . import integrity
from .policy import (
    EffectiveSkillPolicy,
    SkillEntry,
    SkillScope,
    agent_skills_dir,
    CORRUPT_AGENT_POLICY,
    UNRESOLVED_AGENT_POLICY,
    classify_skill_policy,
    resolve_effective_policy,
)

log = logging.getLogger(__name__)

_SkillMeta = skill_cache.SkillMeta


def _raw_skill_policy(agent_id: str) -> Any:
    """角色文件里**未经规范化**的 ``skill_policy``。

    ``registry._read`` 出于容错会把坏策略洗成继承；技能决策必须看到原值才能把
    「手改坏的策略」与「合法的无策略」区分开。文件读不出 → None（调用方已先按
    未知角色处理）。"""
    import json

    try:
        from ..agents.registry import _agent_path

        p = _agent_path(agent_id)
        if not p.exists():
            return None
        data = json.loads(p.read_text() or "{}")
        return data.get("skill_policy") if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001 — 读不到原值按「无法判定」处理
        return {"mode": "__unreadable__"}

# 公共技能库（~/.ginno/skills）的 source_id；与 scope=project 的 slug、
# scope=session 的目录路径、scope=agent 的 agent id 并列。
GLOBAL_SOURCE_ID = "local"

_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n(.*)$", re.DOTALL)


@dataclass
class Skill:
    name: str
    description: str
    trigger: str = "both"  # user-invocable | model-invocable | both
    allowed_tools: list[str] = field(default_factory=list)
    # Declares this skill as the sync adapter for an external TODO platform
    # (todo-provider design); makes it show up in todo provider discovery.
    todo_provider: str = ""
    # Lazy toolset activation (browser-skill design): the skill's `tools:`
    # family binds only through skill activation, and ONE use_skill keeps it
    # bound for the REST OF THE SESSION (the sticky_skills state channel —
    # unlike active_skills, which the WS layer resets every turn).
    sticky: bool = False
    background: bool = True
    body: str = ""
    path: Path | None = None
    builtin: bool = False  # shipped with Ginno; not deletable via the API
    # 来源精确绑定（agent-product-review v1.3 §5）：scope ∈ builtin/global/
    # project/session/agent，source_id 为该来源的稳定标识（builtin="builtin"、
    # global="local"、project=<slug>、session=<目录>、agent=<agent id>）。
    # 空 = 未经过加载器枚举（测试直接构造的 Skill）。
    scope: str = ""
    source_id: str = ""
    # frontmatter ``version:``（可选）；缺省 "" = 未声明，不做版本校验。
    version: str = ""
    # 安装完整性快照（skills/integrity.py）：status ∈ ok/pending/changed/
    # unrecorded/builtin；带 source/scan/install_scripts/approved_scripts。
    # None = 不参与锚定的来源（会话挂载等）。
    integrity: dict[str, Any] | None = None

    def system_prompt_snippet(self) -> str:
        """One-line summary for injection into system prompt index."""
        return f"- {self.name}: {self.description}"

    def model_invocable(self) -> bool:
        return self.trigger in ("model-invocable", "both")

    def user_invocable(self) -> bool:
        return self.trigger in ("user-invocable", "both")

    def digest(self) -> str:
        """正文内容摘要（sha256 前 16 位）；无正文 = ""。"""
        if not self.body:
            return ""
        from .policy import skill_digest

        return skill_digest(self.body)

    def effective_tools(self) -> list[str]:
        """Tools this skill is allowed to use once activated.

        Frontmatter ``tools:`` wins. Script-backed skills that omit it still
        need a shell to run the companion ``*.py``, so default to ``bash``.
        """
        if self.allowed_tools:
            return list(self.allowed_tools)
        return ["bash"]


def wrap_skill_body(skill: Skill, request: str = "") -> str:
    """Wrap a SKILL.md body the same way slash substitution and ``use_skill`` do.

    ``$ARGUMENTS`` in the body is replaced with the request (empty when none),
    matching Claude-Code-style skill templates. The skill directory is
    appended so script-backed skills know where to run from.
    """
    body = (skill.body or "").strip()
    body = body.replace("$ARGUMENTS", request or "")
    blocks = [
        f'<skill name="{skill.name}">',
        body,
        "</skill>",
    ]
    if skill.path is not None:
        blocks.append(f"\nSkill directory: {skill.path.parent}")
    if request:
        blocks.append(f"\n\nUser request: {request}")
    else:
        blocks.append("\n\n(Follow the skill instructions above.)")
    return "\n".join(blocks)


def _meta_from_yaml(p: Path, yaml_text: str) -> _SkillMeta:
    meta = yaml.safe_load(yaml_text) or {}
    tools = meta.get("tools", []) or []
    # 保持旧行为：合法的 tools 是列表；非列表原样保留（materialize 时不强转）。
    if isinstance(tools, list):
        tools = tuple(tools)
    return _SkillMeta(
        name=meta.get("name", p.parent.name),
        description=meta.get("description", ""),
        trigger=meta.get("trigger", "both"),
        allowed_tools=tools,
        todo_provider=str(meta.get("todo_provider") or ""),
        sticky=bool(meta.get("sticky", False)),
        background=meta.get("background", True) is True,
        version=str(meta.get("version") or "").strip(),
    )


def _skill_from_meta(p: Path, meta: _SkillMeta, builtin: bool = False, *, body: str = "") -> Skill:
    """从不可变元数据构造**新的**可变 Skill 实例（模板绝不跨调用共享）。"""
    tools = meta.allowed_tools
    return Skill(
        name=meta.name,
        description=meta.description,
        trigger=meta.trigger,
        allowed_tools=list(tools) if isinstance(tools, tuple) else tools,
        todo_provider=meta.todo_provider,
        sticky=meta.sticky,
        background=meta.background,
        body=body,
        version=meta.version,
        path=p,
        builtin=builtin,
    )


def _parse_skill_meta(p: Path) -> _SkillMeta | None:
    """Frontmatter-only parse, cached by ``(path, file version)`` (PERF-01).

    Only the metadata is cached — never the instruction body. Any rewrite /
    replace / retarget changes the version and re-parses."""
    try:
        version = skill_cache.file_version(p)
    except OSError:
        return None  # vanished between enumeration and parse
    hit, meta = skill_cache.meta_lookup(str(p), version)
    if hit:
        return meta
    try:
        with p.open(encoding="utf-8") as stream:
            first = stream.readline()
            if first.strip() != "---":
                meta = None
            else:
                lines = [first]
                for line in stream:
                    lines.append(line)
                    if line.strip() == "---":
                        break
                m = _FRONTMATTER_RE.match("".join(lines))
                meta = _meta_from_yaml(p, m.group(1)) if m else None
    except OSError:
        return None  # deleted between enumeration and parse
    skill_cache.meta_store(str(p), version, meta)
    return meta


def _parse_skill_file(p: Path, builtin: bool = False, *, include_body: bool = True) -> Skill | None:
    if include_body:
        # Bodies are never cached: they are read fresh, only after authorisation.
        raw = p.read_text(encoding="utf-8")
        return _parse_skill_text(p, raw, builtin)
    meta = _parse_skill_meta(p)
    return _skill_from_meta(p, meta, builtin) if meta is not None else None


def _parse_skill_text(p: Path, raw: str, builtin: bool = False) -> Skill | None:
    m = _FRONTMATTER_RE.match(raw)
    if not m:
        return None
    meta = _meta_from_yaml(p, m.group(1))
    return _skill_from_meta(p, meta, builtin, body=m.group(2).strip())


def _iter_skill_files(root: Path) -> list[tuple[str, tuple[int, int, int, int]]]:
    """轻量枚举 ``<root>/*/SKILL.md`` → [(路径字符串, 文件版本)]（只 scandir + stat）。

    与 ``sorted(root.glob("*/SKILL.md"))`` 同语义（包含隐藏目录 / 跟随目录链接），
    但每个技能只 stat 一次、不构造 Path，快约 7 倍——这是每次校验的固定成本。"""
    out: list[tuple[str, tuple[int, int, int, int]]] = []
    try:
        with os.scandir(root) as it:
            entries = list(it)
    except OSError:
        return out
    for e in entries:
        try:
            if not e.is_dir():
                continue
            p = os.path.join(e.path, "SKILL.md")
            st = os.stat(p)
        except OSError:
            continue
        out.append((p, (st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)))
    out.sort()
    return out


def _root_signature(root: Path) -> tuple:
    """目录枚举签名（路径 + 每个 SKILL.md 的文件版本）——用于缓存失效判定。"""
    return (str(root), tuple(_iter_skill_files(root)))


def _scan_dir(
    root: Path,
    builtin: bool,
    into: dict[str, Skill],
    *,
    include_body: bool = True,
    scope: str = "",
    source_id: str = "",
    include_blocked: bool = False,
) -> list[Skill]:
    """枚举一层 ``<root>/*/SKILL.md``；返回列表（保持字典入参兼容旧调用方）。

    Ginno 自有层（global/project/agent）逐个目录比对安装清单的内容哈希：
    ``pending``（待确认安装脚本/高风险内容）或 ``changed``（安装后字节被改）
    的技能不进入运行时（索引 / use_skill / 斜杠 / 策略）；管理页传
    ``include_blocked=True`` 时仍返回并带 ``integrity`` 供重新确认。会话挂载
    与内置层不做锚定（``integrity=None`` / ``builtin``）。"""
    out: list[Skill] = []
    if not root.exists():
        return out
    # 总闸状态每次扫描只看一次：关闭时逐技能省掉 inspect_skill_dir 的判定开销。
    integrity_on = integrity.integrity_enabled()
    for p_str, _version in _iter_skill_files(root):
        p = Path(p_str)
        s = _parse_skill_file(p, builtin=builtin, include_body=include_body)
        if s:
            s.scope, s.source_id = scope, source_id
            if builtin:
                s.integrity = {"status": "builtin"}
            elif scope in ("global", "project", "agent"):
                if integrity_on:
                    info = integrity.inspect_skill_dir(p.parent, scope, source_id, s.name)
                else:
                    info = integrity.disabled_info(scope, source_id, s.name)
                s.integrity = info
                if info["status"] in integrity.BLOCKED_STATUSES and not include_blocked:
                    continue
            out.append(s)
            into[s.name] = s
    return out


def _inherit_binding(s: Skill, prev: Skill) -> None:
    """A user copy overrides a lower tier for the *instructions* — it must
    not silently drop the built-in's tool bindings: the lazy families
    (graph._LAZY_TOOL_PREFIXES) bind only through a `sticky: true` skill's
    `tools:` declaration, and an old copy predating those frontmatter keys
    would orphan the whole family (a user-installed Obsidian-style `todo` did
    exactly that). The binding is inherited as a WHOLE: a copy that omits
    `tools:` takes the built-in's tools+sticky; one that declares its own
    `tools:` owns the entire binding (no inherited stickiness for a
    self-declared toolset)."""
    if prev is None or not prev.builtin or s.builtin:
        return
    s.background = s.background and prev.background
    if not s.allowed_tools:
        s.allowed_tools = list(prev.allowed_tools)
        if not s.sticky:
            s.sticky = prev.sticky


@dataclass(frozen=True)
class _SkillTemplate:
    """不可变条目模板：``integrity`` ∈ None | "builtin" | "disabled" | dict(完整性开启时)。"""

    meta: _SkillMeta
    path: Path
    builtin: bool
    scope: str
    source_id: str
    integrity: Any = None


def _inherit_meta(meta: _SkillMeta, prev: _SkillMeta) -> _SkillMeta:
    """模板层的工具绑定继承（与 :func:`_inherit_binding` 同规则）。"""
    background = meta.background and prev.background
    if not meta.allowed_tools:
        return replace(meta, background=background, allowed_tools=prev.allowed_tools,
                       sticky=meta.sticky or prev.sticky)
    return replace(meta, background=background)


def _materialize(templates: tuple[_SkillTemplate, ...]) -> list[SkillEntry]:
    """模板 → 本次调用独占的可变 Skill/SkillEntry 实例（不跨调用共享）。"""
    import copy

    out: list[SkillEntry] = []
    for t in templates:
        skill = _skill_from_meta(t.path, t.meta, t.builtin)
        skill.scope, skill.source_id = t.scope, t.source_id
        integ = t.integrity
        if integ == "builtin":
            skill.integrity = {"status": "builtin"}
        elif integ == "disabled":
            skill.integrity = integrity.disabled_info(t.scope, t.source_id, skill.name)
        elif isinstance(integ, dict):
            skill.integrity = copy.deepcopy(integ)
        else:
            skill.integrity = None
        out.append(SkillEntry(skill=skill, scope=t.scope, source_id=t.source_id))
    return out


def _merge(entries: list[Skill]) -> dict[str, Skill]:
    """同名按枚举顺序后者胜（旧优先级视图），并继承被遮蔽内置的工具绑定。"""
    merged: dict[str, Skill] = {}
    for s in entries:
        _inherit_binding(s, merged.get(s.name))
        merged[s.name] = s
    return merged


def load_all_skills(
    project_slug: str | None = None, *, include_body: bool = True, include_blocked: bool = False
) -> list[Skill]:
    """Load builtin + global + project skills. Later tiers win on conflict
    (builtin < global < project), so a user copy overrides a built-in —
    except that undeclared ``tools:``/``sticky:`` bindings are inherited
    from the built-in (see _scan_dir)."""
    skills: dict[str, Skill] = {}

    _scan_dir(paths.builtin_skills_dir(), builtin=True, into=skills, include_body=include_body,
              scope="builtin", source_id="builtin")
    _scan_dir(paths.global_skills_dir(), builtin=False, into=skills, include_body=include_body,
              scope="global", source_id=GLOBAL_SOURCE_ID, include_blocked=include_blocked)
    if project_slug:
        _scan_dir(paths.project_skills_dir(project_slug), builtin=False, into=skills, include_body=include_body,
                  scope="project", source_id=project_slug, include_blocked=include_blocked)

    return list(skills.values())


def session_access_roots(context: dict) -> tuple[str, ...]:
    """Existing session grants only; skill_paths never grant filesystem access."""
    roots = [d["path"] for d in context.get("context_dirs", [])
             if d.get("path") and not d.get("missing")]
    if context.get("workspace"):
        roots.append(context["workspace"])
    return tuple(roots)


def validate_skill_paths(values: list[str], access_roots: tuple[str, ...] = ()) -> list[str]:
    """Canonicalize explicit directories using the file tools' permission fence."""
    from ..tools.path_policy import _DenyPolicy

    if len(values) > 20:
        raise ValueError("skill_paths accepts at most 20 directories")
    result = []
    for raw in values:
        p = Path(raw).expanduser()
        if not raw.strip() or not p.is_absolute():
            raise ValueError("skill_paths entries must be absolute directories")
        try:
            p = p.resolve(strict=True)
            if not p.is_dir():
                raise ValueError("skill_paths entries must be directories")
            if _DenyPolicy(None, [Path(r) for r in access_roots]).denied(p):
                raise ValueError("skill_paths entry is protected")
        except (OSError, RuntimeError) as exc:
            raise ValueError("skill_paths entry cannot be resolved") from exc
        if str(p) not in result:
            result.append(str(p))
    return result


@dataclass
class SkillLoader:
    """技能加载器。

    ``scope`` 缺省 = 旧语义（无策略，全量：管理页 / 安装器 / 测试用）。
    给了 :class:`SkillScope` 则 ``load`` / ``get`` 一律经
    :func:`resolve_effective_policy` 过滤——**先鉴权再读正文**：被策略排除的
    技能 ``get`` 直接返回 None，不会打开它的 SKILL.md 正文。所有运行时入口
    （索引、list_skills、use_skill、斜杠展开、sticky 重验、shell handoff、
    工作流节点）都必须带 scope 构造，决策才只有一份。
    """

    project_slug: str | None = None
    extra_dirs: tuple[str, ...] = ()
    access_roots: tuple[str, ...] = ()
    scope: SkillScope | None = None
    # 无 scope 的旧调用方若只给 agent_id：仍扫描本人专属层（不进策略引擎）。
    agent_id: str = ""
    # 无项目上下文时仍要核对的「绑定自报的项目来源」（设置页用，P05-03）：
    # 仅当 project_slug 为空时按这些 slug 扫描项目层——只影响带这些来源的
    # 绑定能否被解析，不会让别的项目技能混进视图以外的任何运行时入口。
    extra_project_sources: tuple[str, ...] = ()

    def _tier_roots(self) -> list[tuple[Path, bool, str, str]]:
        """内置 / 全局 / 角色专属 / 项目（+自报项目来源）各层的目录与归属。"""
        scope = self.scope
        agent_id = scope.agent_id if scope else (self.agent_id or None)
        # 会话来自别的项目时以会话为准（项目技能「仅在来源可用的会话生效」）。
        slug = scope.project_slug if scope is not None and scope.project_slug is not None else self.project_slug
        tiers: list[tuple[Path, bool, str, str]] = [
            (paths.builtin_skills_dir(), True, "builtin", "builtin"),
            (paths.global_skills_dir(), False, "global", GLOBAL_SOURCE_ID),
        ]
        own = agent_skills_dir(agent_id)
        if own is not None:
            tiers.append((own, False, "agent", agent_id or ""))
        if slug:
            tiers.append((paths.project_skills_dir(slug), False, "project", slug))
        for extra_slug in (self.extra_project_sources if not slug else ()):
            # 来源 id 来自已保存的策略字段：拒绝任何能逃出 projects/ 目录的值。
            if not extra_slug or "/" in extra_slug or "\\" in extra_slug or extra_slug in (".", ".."):
                continue
            tiers.append((paths.project_skills_dir(extra_slug), False, "project", extra_slug))
        return tiers

    def _session_skill_files(self) -> list[tuple[Path, Path]]:
        """会话挂载目录里已校验的 ``(root, 真实 SKILL.md 路径)``（每次重验链接）。"""
        from ..tools.path_policy import _DenyPolicy

        scope = self.scope
        # 会话挂载目录来自两处：构造参数 extra_dirs（旧调用方）与 scope.skill_dirs
        # （统一入口，由会话解析而来）。合并去重，顺序保持。
        dirs = tuple(dict.fromkeys((self.extra_dirs or ()) + ((scope.skill_dirs if scope else ()) or ())))
        if not dirs:
            return []
        deny = _DenyPolicy(None, [Path(r) for r in self.access_roots])
        out: list[tuple[Path, Path]] = []
        for raw in dirs:
            try:
                root = Path(validate_skill_paths([raw], self.access_roots)[0])
                candidates = [root / "SKILL.md"] if (root / "SKILL.md").exists() else sorted(root.glob("*/SKILL.md"))
                for candidate in candidates:
                    real = candidate.resolve(strict=True)
                    # Never follow a package's link outside the explicitly selected tree.
                    if not real.is_relative_to(root) or deny.denied(real):
                        continue
                    out.append((root, real))
            except (OSError, RuntimeError, ValueError, yaml.YAMLError):
                # Revalidate on every index/use, including after restore or link changes.
                continue
        return out

    def _cache_key(self, include_blocked: bool) -> tuple:
        """缓存键：所有影响目录枚举的输入（路径 + 作用域），不含策略决策。"""
        scope = self.scope
        agent_id = scope.agent_id if scope else (self.agent_id or None)
        slug = scope.project_slug if scope is not None and scope.project_slug is not None else self.project_slug
        dirs = tuple(dict.fromkeys((self.extra_dirs or ()) + ((scope.skill_dirs if scope else ()) or ())))
        return (
            str(paths.builtin_skills_dir()),
            str(paths.global_skills_dir()),
            agent_id or "",
            slug or "",
            dirs,
            tuple(self.access_roots or ()),
            tuple(self.extra_project_sources or ()),
            bool(include_blocked),
        )

    def _entries_signature(self) -> tuple:
        """轻量枚举校验：每层根目录 + 会话挂载的文件清单与文件版本。"""
        tiers = tuple(_root_signature(root) for root, *_ in self._tier_roots())
        session = tuple(
            (str(root), str(real), skill_cache.version_or_none(real))
            for root, real in self._session_skill_files()
        )
        return (tiers, session)

    def _build_templates(self, *, include_blocked: bool) -> tuple[_SkillTemplate, ...]:
        """扫描全部来源 → 不可变模板（不含正文）。完整性开启时不做任何缓存。"""
        integrity_on = integrity.integrity_enabled()
        templates: list[_SkillTemplate] = []
        for root, builtin, tier_scope, source_id in self._tier_roots():
            for p_str, _version in _iter_skill_files(root):
                p = Path(p_str)
                meta = _parse_skill_meta(p)
                if meta is None:
                    continue
                integ: Any = None
                if builtin:
                    integ = "builtin"
                elif tier_scope in ("global", "project", "agent"):
                    if integrity_on:
                        info = integrity.inspect_skill_dir(p.parent, tier_scope, source_id, meta.name)
                        if info["status"] in integrity.BLOCKED_STATUSES and not include_blocked:
                            continue
                        integ = info
                    else:
                        integ = "disabled"
                templates.append(_SkillTemplate(
                    meta=meta, path=p, builtin=builtin,
                    scope=tier_scope, source_id=source_id, integrity=integ,
                ))
        builtins = {t.meta.name: t for t in templates if t.builtin}
        for root, real in self._session_skill_files():
            try:
                meta = _parse_skill_meta(real)
            except (OSError, yaml.YAMLError):
                continue
            if meta is None:
                continue
            builtin_tpl = builtins.get(meta.name)
            if builtin_tpl is not None:
                meta = _inherit_meta(meta, builtin_tpl.meta)
            templates.append(_SkillTemplate(
                meta=meta, path=real, builtin=False,
                scope="session", source_id=str(root), integrity=None,
            ))
        return tuple(templates)

    def _entries_with_body(self, *, include_blocked: bool) -> list[SkillEntry]:
        """带正文的枚举（管理页 / 旧无 scope 调用）：正文永远现读。"""
        out: list[SkillEntry] = []
        for root, builtin, tier_scope, source_id in self._tier_roots():
            out += [
                SkillEntry(skill=s, scope=tier_scope, source_id=source_id)
                for s in _scan_dir(root, builtin=builtin, into={}, include_body=True,
                                  scope=tier_scope, source_id=source_id,
                                  include_blocked=include_blocked)
            ]
        builtins = {e.skill.name: e.skill for e in out if e.skill.builtin}
        for root, real in self._session_skill_files():
            try:
                skill = _parse_skill_file(real, include_body=True)
            except (OSError, yaml.YAMLError):
                continue
            if skill is None:
                continue
            skill.scope, skill.source_id = "session", str(root)
            builtin_skill = builtins.get(skill.name)
            if builtin_skill is not None:
                _inherit_binding(skill, builtin_skill)
            out.append(SkillEntry(skill=skill, scope="session", source_id=str(root)))
        return out

    def _entries(self, *, include_body: bool, include_blocked: bool = False) -> list[SkillEntry]:
        """按旧优先级枚举全部可访问来源：builtin < global < agent 专属 <
        project < session 挂载。专属目录只属于当前 agent，不参加他人扫描。

        PERF-01：``include_body=False`` 走有界元数据缓存（按路径+文件版本失效）；
        每次调用都做一次轻量枚举校验（scandir+stat，不解析 YAML）。完整性开启时绕过
        缓存、每次重算整目录摘要。"""
        if include_body:
            return self._entries_with_body(include_blocked=include_blocked)
        if integrity.integrity_enabled():
            # 完整性开启：不得用 SKILL.md stat 代替整目录校验 → 每次全量重验。
            return _materialize(self._build_templates(include_blocked=include_blocked))
        key = self._cache_key(include_blocked)
        gen = skill_cache.generation()
        signature = self._entries_signature()
        hit = skill_cache.entries_get(key)
        if hit is not None and hit[0] == signature and hit[1] == gen:
            templates = hit[2]
        else:
            templates = self._build_templates(include_blocked=include_blocked)
            skill_cache.entries_put(key, signature, gen, templates)
        return _materialize(templates)

    def visible_skill(self, name: str, policy: EffectiveSkillPolicy | None) -> Skill | None:
        """按已解析的 ``policy`` 读可见技能正文（同一次调用内复用索引/决策）。

        未给 policy 时退回 :meth:`get`（完整重验）。鉴权仍先于正文：policy 里
        不可见的技能直接 None，不打开 SKILL.md。"""
        if policy is None:
            return self.get(name)
        entry = policy.visible().get(name)
        if entry is None:
            return None
        return self._read_body(entry.skill)

    def entries(self, *, include_body: bool = True, include_blocked: bool = False) -> list[SkillEntry]:
        """全部可访问来源上的条目（含被同名遮蔽者）——设置页「同名来源」展示用。

        带 scope 且 ``include_body`` 时，只给**可见**条目读正文：被策略排除的
        技能正文打开 0 次（鉴权先于加载）。"""
        if self.scope is None:
            return self._entries(include_body=include_body, include_blocked=include_blocked)
        entries = self._entries(include_body=False)
        policy = resolve_effective_policy(entries, self.scope, agent_policy=self._agent_policy())
        keys = {v.key for v in policy.visible().values()}
        if include_body:
            for e in entries:
                if e.key in keys:
                    self._read_body(e.skill)
        return entries

    @staticmethod
    def _read_body(skill: Skill) -> Skill | None:
        """打开已鉴权技能的正文；文件在索引后消失 → None。"""
        if skill.path is None:
            return skill
        try:
            parsed = _parse_skill_file(skill.path, builtin=skill.builtin)
        except FileNotFoundError:
            return None
        if parsed is None:
            return None
        # 保留枚举阶段继承到的工具绑定（用户副本遮蔽内置时的 tools/sticky）。
        skill.body = parsed.body
        skill.version = parsed.version
        return skill

    def _agent_policy(self) -> Any:
        """角色层技能策略。三种「非正常」结果必须区分（v1.3）：

        - ``None``：没有角色 / 角色没有策略 → 继承全部（合法的旧角色）。
        - :data:`UNRESOLVED_AGENT_POLICY`：角色 id 给了但解析不到（已删除 /
          配置文件损坏到读不出 / 已归档）→ 零个可选技能，**不回退全量**。
        - :data:`CORRUPT_AGENT_POLICY`：策略字段本身非法（手改坏）→ 同上。
        """
        if self.scope is None or not self.scope.agent_id:
            return None
        try:
            from ..agents import registry as agents_reg

            agent = agents_reg.get_agent(self.scope.agent_id)
            if agent is None:
                log.warning("skill policy: unknown agent id=%s — no optional skills", self.scope.agent_id)
                return UNRESOLVED_AGENT_POLICY
            # 本分支的 AgentConfig 尚无归档字段；feat/agent13-settings 用 archived_at
            # （ISO 时间戳）。两种形态都按「已归档」处理。
            if getattr(agent, "archived", False) or getattr(agent, "archived_at", None):
                log.warning("skill policy: archived agent id=%s — no optional skills", self.scope.agent_id)
                return UNRESOLVED_AGENT_POLICY
            raw = _raw_skill_policy(agent.id)
            if classify_skill_policy(raw) == "corrupt":
                log.warning("skill policy: corrupt policy on agent id=%s — no optional skills", self.scope.agent_id)
                return CORRUPT_AGENT_POLICY
            return raw
        except Exception:  # noqa: BLE001 — 角色配置读取失败：无法判定归属，默认拒绝
            log.warning("skill policy: agent config unreadable id=%s", self.scope.agent_id, exc_info=True)
            return UNRESOLVED_AGENT_POLICY

    def policy(self) -> EffectiveSkillPolicy | None:
        """当前作用域的技能决策；无 scope → None（旧语义）。只读 frontmatter。"""
        if self.scope is None:
            return None
        return resolve_effective_policy(self._entries(include_body=False), self.scope,
                                        agent_policy=self._agent_policy())

    def _visible_keys(self, entries: list[SkillEntry], include_body: bool) -> tuple[dict, set]:
        policy = resolve_effective_policy(entries, self.scope, agent_policy=self._agent_policy())
        visible = policy.visible()
        return policy, {v.key for v in visible.values()}

    def load(self, *, include_body: bool = True, include_blocked: bool = False) -> list[Skill]:
        if self.scope is not None:
            # 先鉴权再读正文：枚举只读 frontmatter，可见项才打开 SKILL.md。
            entries = self._entries(include_body=False, include_blocked=include_blocked)
            _, keys = self._visible_keys(entries, include_body)
            out = []
            for e in entries:
                if e.key not in keys:
                    continue
                if include_body and self._read_body(e.skill) is None:
                    continue  # 索引后文件消失
                out.append(e.skill)
            return out
        return list(_merge([
            e.skill for e in self._entries(include_body=include_body, include_blocked=include_blocked)
        ]).values())

    def get(self, name: str) -> Skill | None:
        # 经 load()：带 scope 时被策略排除的技能不在结果里 → None，且不读正文
        # （鉴权先于加载）；同时保留「索引后文件被删 → None」的语义。
        skill = next((s for s in self.load(include_body=False) if s.name == name), None)
        return self._read_body(skill) if skill is not None else None

    def build_index_prompt(self) -> str:
        skills = self.load(include_body=False)
        if not skills:
            return ""
        lines = [
            "Available skills. Call use_skill(name, request) when a skill matches"
            " the user's intent — do not ask the user to type /<name> yourself."
            " The user can also invoke one by starting a message with /<name>:"
        ]
        lines += [s.system_prompt_snippet() for s in skills]
        return "\n".join(lines)
