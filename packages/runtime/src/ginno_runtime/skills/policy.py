"""Agent skill policy — the ONE decision every skill entry point shares.

Design: docs/agent-product-review 技术方案 v1.3 §5（P05 独立技能）+ §8.3
（P14 子任务技能上限）。在此之前 ``skills_disabled`` 只有会话一层黑名单，
且只在 use_skill / 索引两处生效；斜杠展开、sticky 激活、shell handoff、
工作流节点各自读加载器，互不知晓。本模块把决策收口为
:func:`resolve_effective_policy`，各入口只消费结果、不自行判断::

    candidates = 可访问来源（builtin / global / agent 专属 / project / session 挂载）
    optional   = inherit 全集 / selected 明选 / none 空集
    visible    = ((optional − agent deny) ∩ 子任务上限 − 会话禁用) ∪ 豁免内置
    usable     = visible 中工具依赖无缺口的项（缺口只提示，绝不自动授权）

不变量：
- ``selected`` 精确绑定 ``{scope, source_id, name}``；来源缺失即拒绝，**不回退同名**。
- 豁免内置沿用 ``tool_policy.BUILTIN_SKILLS`` 的按名豁免，单列、仍受平台开关约束。
- 子任务上限（``session["skill_cap"]``）``None`` = 未设上限，``[]`` = 上限为零个——
  永远用 ``is not None`` 判断，空集合不得被旧接口解释成「全部」。
- 决策只读 frontmatter，不读正文（正文由加载器在鉴权通过后才打开）。
"""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import paths
from ..lang import t
from ..tool_policy import BUILTIN_SKILLS

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .loader import Skill

log = logging.getLogger(__name__)

SKILL_SCOPES = ("builtin", "global", "project", "session", "agent")
SKILL_MODES = ("inherit", "selected", "none")
DEFAULT_SKILL_MODE = "inherit"

# 与前端 NewAgentModal 的 ID_RE 同口径（agent id 即目录名，禁止路径字符）。
_AGENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")

# 候选项被隐藏的原因码（API/UI 与拒绝文案共用）。
REASON_AGENT_DENY = "agent_deny"
REASON_AGENT_NONE = "agent_none"
REASON_NOT_SELECTED = "not_selected"
REASON_MISSING = "missing"
REASON_VERSION = "version"
REASON_AMBIGUOUS = "ambiguous"
REASON_CAP = "cap"
REASON_SESSION_MINIMAL = "session_minimal"
REASON_SESSION_DISABLED = "session_disabled"
REASON_PLATFORM = "platform_disabled"
# 会话 id 给了但服务端找不到（无效 / 已删除）：可选技能归零，不回退全量，
# 也不借客户端带来的 agent_id 读别人的清单。
REASON_SESSION_UNKNOWN = "session_unknown"
# 角色本身无法解析（已删除 / 配置损坏 / 已归档）：可选技能归零，不回退全量。
REASON_AGENT_INVALID = "agent_invalid"

# ``SkillLoader._agent_policy`` 的哨兵：角色层无法解析时用它代替「无策略」——
# 「无策略 = 继承全部」只属于合法的旧角色；未知 / 损坏的角色不能回退全量。
UNRESOLVED_AGENT_POLICY: dict[str, Any] = {
    "mode": "none", "refs": [], "deny": [], "unresolved": "unknown"}
CORRUPT_AGENT_POLICY: dict[str, Any] = {
    "mode": "none", "refs": [], "deny": [], "unresolved": "corrupt"}


def classify_skill_policy(raw: Any) -> str:
    """``"empty"``（缺省 / {} / None → 合法继承）、``"ok"``、``"corrupt"``。

    与 :func:`validate_skill_policy` 同一口径：strict 校验抛错即损坏。手改文件
    把策略写坏时运行时按「零个可选技能」处理，而不是静默回到继承全部。"""
    if raw is None or raw == {}:
        return "empty"
    try:
        validate_skill_policy(raw, strict=True)
    except (ValueError, TypeError):
        return "corrupt"
    return "ok"

# 旧会话策略的拒绝文案必须逐字保持（已有测试与 UI 依赖）。
_SESSION_DISABLED_TEXT = (
    "[error] skill '{name}' 已被本会话的工具策略禁用"
    "（输入框 → 上下文管理 可重新开启）。"
)


# --------------------------------------------------------------------------- #
# skill_policy 字段：规范化 / 校验
# --------------------------------------------------------------------------- #
def _clean_ref(raw: Any) -> dict[str, str] | None:
    if not isinstance(raw, dict):
        return None
    scope = raw.get("scope")
    name = raw.get("name")
    if scope not in SKILL_SCOPES or not isinstance(name, str) or not name.strip():
        return None
    source = raw.get("source_id")
    ref = {"scope": str(scope), "source_id": str(source or ""), "name": name.strip()}
    version = raw.get("version")
    if isinstance(version, str) and version.strip():
        ref["version"] = version.strip()
    return ref


def normalize_skill_policy(raw: Any) -> dict[str, Any]:
    """宽读：坏数据降级为默认（inherit），绝不让一个畸形字段废掉整个 agent。"""
    if raw is None or raw == {}:
        return {"mode": DEFAULT_SKILL_MODE, "refs": [], "deny": []}
    if not isinstance(raw, dict):
        return {"mode": DEFAULT_SKILL_MODE, "refs": [], "deny": []}
    mode = raw.get("mode")
    mode = mode if mode in SKILL_MODES else DEFAULT_SKILL_MODE
    refs_raw = raw.get("refs")
    refs: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    if isinstance(refs_raw, list):
        for item in refs_raw:
            ref = _clean_ref(item)
            if ref is None:
                continue
            key = (ref["scope"], ref["source_id"], ref["name"])
            if key in seen:
                continue
            seen.add(key)
            refs.append(ref)
    deny_raw = raw.get("deny")
    deny = sorted({str(x).strip() for x in deny_raw if isinstance(x, str) and x.strip()}) \
        if isinstance(deny_raw, (list, tuple)) else []
    return {"mode": mode, "refs": refs, "deny": deny}


def validate_skill_policy(raw: Any, *, strict: bool = True) -> dict[str, Any]:
    """create/update 路径（strict）：mode / ref 形状非法直接抛错；手改文件
    （strict=False）降级为 normalize + 警告。"""
    if raw is None:
        return {"mode": DEFAULT_SKILL_MODE, "refs": [], "deny": []}
    if not isinstance(raw, dict):
        if strict:
            raise ValueError("skill_policy must be an object {mode, refs, deny}")
        log.warning("skill_policy non-object value ignored")
        return normalize_skill_policy(None)
    mode = raw.get("mode", DEFAULT_SKILL_MODE)
    if mode not in SKILL_MODES:
        if strict:
            raise ValueError(f"skill_policy.mode must be one of {SKILL_MODES}")
        log.warning("skill_policy bad mode=%r ignored", mode)
        return normalize_skill_policy(raw)
    refs_raw = raw.get("refs", [])
    if refs_raw is None:
        refs_raw = []
    if not isinstance(refs_raw, list):
        if strict:
            raise ValueError("skill_policy.refs must be a list")
        refs_raw = []
    deny_raw = raw.get("deny", [])
    if deny_raw is None:
        deny_raw = []
    if not isinstance(deny_raw, list) or not all(isinstance(x, str) for x in deny_raw):
        if strict:
            raise ValueError("skill_policy.deny must be a list of skill names")
        deny_raw = []
    for item in refs_raw:
        ok = isinstance(item, dict) and item.get("scope") in SKILL_SCOPES \
            and isinstance(item.get("name"), str) and item["name"].strip()
        if not ok and strict:
            raise ValueError(
                "skill_policy.refs entries must be {scope: builtin|global|project|session|agent, "
                "source_id, name}"
            )
    if len({(r["scope"], r.get("source_id") or "", r["name"].strip()) for r in refs_raw if isinstance(r, dict)}) \
            != len([r for r in refs_raw if isinstance(r, dict) and _clean_ref(r)]):
        if strict:
            raise ValueError("skill_policy.refs contains duplicate bindings")
    return normalize_skill_policy(raw)


def ref_key(ref: dict[str, Any]) -> tuple[str, str, str]:
    return (str(ref.get("scope")), str(ref.get("source_id") or ""), str(ref.get("name")))


def agent_skills_dir(agent_id: str | None) -> Path | None:
    """专属技能目录 ``~/.ginno/agents/<id>/skills``；非法 id → None（不参与扫描）。"""
    if not agent_id or not _AGENT_ID_RE.match(agent_id):
        return None
    return paths.agents_dir() / agent_id / "skills"


# --------------------------------------------------------------------------- #
# 作用域与决策
# --------------------------------------------------------------------------- #
@dataclass
class SkillEntry:
    """一个来源上的一个技能（同名技能在不同来源上是不同 entry）。"""

    skill: Skill
    scope: str
    source_id: str

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.scope, self.source_id, self.skill.name)

    def ref(self) -> dict[str, str]:
        out = {"scope": self.scope, "source_id": self.source_id, "name": self.skill.name}
        if self.skill.version:
            out["version"] = self.skill.version
        return out


@dataclass
class SkillScope:
    """决策输入。全部来自受信会话 / 项目 / 角色，前端不能提交。"""

    agent_id: str | None = None
    project_slug: str | None = None
    skill_dirs: tuple[str, ...] = ()
    access_roots: tuple[str, ...] = ()
    # 运行时会话 dict 或落盘 meta：读 tool_policy / skill_cap。
    session: dict | None = None
    # ``session_id`` 给了却解析不到会话：决策归零（见 REASON_SESSION_UNKNOWN）。
    # 注意与「没给 session_id」（旧语义）区分——靠 for_session 置位，不手填。
    session_missing: bool = False

    @classmethod
    def for_session(
        cls,
        *,
        agent_id: str | None,
        session_id: str | None,
        project_slug: str | None = None,
        skill_dirs: list[str] | tuple[str, ...] | None = None,
        access_roots: tuple[str, ...] = (),
    ) -> SkillScope:
        """工具闭包 / 斜杠入口用：只拿得到 session_id 时按需解析会话策略。

        先查运行时注册表（``server_shared._SESSIONS``，与 turn 同一真源），
       未加载再回落到落盘 meta。**sid 给了却查不到 → ``session_missing``，决策
        归零**（无效 / 已删除的会话不得退回全量）；查询异常同样拒绝可选技能，避免越过会话限制。"""
        session: dict | None = None
        if session_id:
            try:
                from .. import server_shared

                session = server_shared._SESSIONS.get(session_id)
                if session is None:
                    from ..session_meta import _find_meta

                    found = _find_meta(session_id)
                    session = found[0] if found else None
                missing = session is None
            except Exception:  # noqa: BLE001 — 无法验证会话策略时收紧权限
                log.warning("skill scope: session lookup failed sid=%s", session_id, exc_info=True)
                missing = True
        else:
            missing = False
        return cls(
            agent_id=(agent_id or (session or {}).get("agent_id") or None),
            project_slug=project_slug or (session or {}).get("project_slug") or None,
            skill_dirs=tuple(skill_dirs or (session or {}).get("skill_dirs") or ()),
            access_roots=access_roots,
            session=session,
            session_missing=missing,
        )

    @classmethod
    def for_http(
        cls,
        *,
        agent_id: str | None,
        session_id: str | None,
        project_slug: str | None = None,
    ) -> tuple[SkillScope, list[str]]:
        """HTTP 读面（``/api/skills``、``/api/skills/session_view``）的专用入口。

        一个个人会话固定一个智能体（P03）：会话已创建后，角色与项目只认服务端
        的可信绑定（运行时注册表 / 落盘 meta），客户端提交的 ``agent_id`` /
        ``project_slug`` 一律忽略——否则同 sid 传别人的 agent_id 就能读到对方的
        专属技能、可恢复项与锁定项。团队实例的成员会话同理：其 ``agent_id`` 就是
        服务端绑定的成员，按它路由。

        没有 ``session_id`` = 新建草稿 / 公共管理：保留显式的 ``agent_id`` /
        ``project_slug``（草稿 @ 了谁就按谁预览）。

        返回 ``(scope, ignored_params)``：``ignored_params`` 是被会话绑定覆盖掉的
        参数名（与绑定一致的参数不算冲突，不报）；``session_id`` 查不到时 scope
        带 ``session_missing``，决策归零。"""
        if not session_id:
            return cls.for_session(agent_id=agent_id, session_id=None, project_slug=project_slug), []
        scope = cls.for_session(agent_id=None, session_id=session_id)
        if scope.session is None:
            return scope, [p for p, v in (("agent_id", agent_id), ("project_slug", project_slug)) if v]
        ignored: list[str] = []
        if agent_id and agent_id != (scope.agent_id or ""):
            ignored.append("agent_id")
        if project_slug and project_slug != (scope.project_slug or ""):
            ignored.append("project_slug")
        return scope, ignored

    @classmethod
    def from_session(cls, session: dict) -> SkillScope:
        from .loader import session_access_roots

        return cls(
            agent_id=session.get("agent_id") or None,
            project_slug=session.get("project_slug") or None,
            skill_dirs=tuple(session.get("skill_dirs") or ()),
            access_roots=session_access_roots(session),
            session=session,
        )

    @classmethod
    def from_state(cls, state: dict) -> SkillScope:
        """图状态（无会话策略）——仅 agent 层与来源，用于无快照时的兜底。"""
        from .loader import session_access_roots

        return cls(
            agent_id=(state or {}).get("agent_id") or None,
            project_slug=(state or {}).get("project_slug") or None,
            skill_dirs=tuple((state or {}).get("skill_dirs") or ()),
            access_roots=session_access_roots(state or {}),
            session=None,
        )


def _as_session(carrier: dict | None) -> dict:
    """容忍两种载体：完整会话 dict（``session["tool_policy"]``）或裸策略 dict
    （``{"mode","skills_disabled",…}``，历史调用方 turn.py 重建路径就这么传）。"""
    if not isinstance(carrier, dict):
        return {}
    if "tool_policy" in carrier or "agent_id" in carrier or "skill_cap" in carrier:
        return carrier
    if "mode" in carrier or "skills_disabled" in carrier or "mcp_disabled" in carrier:
        return {"tool_policy": carrier}
    return carrier


def session_skill_cap(session: dict | None) -> list[str] | None:
    """子任务技能上限：``None`` = 未设；``[]`` = 上限为零个。"""
    cap = _as_session(session).get("skill_cap")
    if cap is None:
        return None
    if not isinstance(cap, (list, tuple)):
        return None
    return [str(x) for x in cap]


def parent_skill_cap(parent: dict | None, *, parent_session_id: str | None = None) -> list[str]:
    """派子任务时按父会话解析「可选技能」集合，固化为子会话的技能上限。

    父之后放宽不扩大已派发的子任务；子只能继续收紧。解析失败按「无法判定
    归属默认拒绝」返回空集合——调用方必须用 ``is not None`` 区分「未设上限」。"""
    session = parent
    if parent_session_id:
        try:
            from .. import server_shared

            live = server_shared._SESSIONS.get(parent_session_id)
            if live:
                session = {**(parent or {}), **live}
        except Exception:  # noqa: BLE001
            pass
    try:
        from ..agents.registry import get_agent
        from .loader import SkillLoader

        scope = SkillScope.from_session(session or {})
        if scope.agent_id and get_agent(scope.agent_id) is None:
            # 父身份无效（已删除）→ 无法判定归属，默认拒绝（空集合）。
            return []
        policy = SkillLoader(scope=scope).policy()
        return sorted(policy.optional) if policy else []
    except Exception:  # noqa: BLE001 — 无法判定 → 默认拒绝
        log.warning("skill cap: parent policy unresolved sid=%s", parent_session_id, exc_info=True)
        return []


@dataclass
class EffectiveSkillPolicy:
    """:func:`resolve_effective_policy` 的结果——只读决策，各入口统一消费。"""

    scope: SkillScope
    mode: str = DEFAULT_SKILL_MODE
    # 同名冲突按旧优先级合并后的视图（builtin < global < agent < project < session）。
    merged: dict[str, SkillEntry] = field(default_factory=dict)
    # 全部来源上的原始条目（含被同名遮蔽者），供「同名来源」展示与精确绑定。
    catalog: dict[tuple[str, str, str], SkillEntry] = field(default_factory=dict)
    optional: dict[str, SkillEntry] = field(default_factory=dict)   # 可选且可见
    exempt: dict[str, SkillEntry] = field(default_factory=dict)     # 豁免内置（单列）
    hidden: dict[str, str] = field(default_factory=dict)            # name → 原因码
    stale_refs: list[dict[str, str]] = field(default_factory=list)  # 失效/缺失的绑定
    agent_policy: dict[str, Any] = field(default_factory=dict)
    # "unknown"（角色不存在 / 已归档）/ "corrupt"（策略损坏）/ ""（正常）。
    agent_unresolved: str = ""
    # "unknown"：scope 带 session_id 却解析不到会话；""（正常）。
    session_unresolved: str = ""

    # ---- 集合 ----
    def visible(self) -> dict[str, SkillEntry]:
        return {**self.optional, **self.exempt}

    def visible_names(self) -> list[str]:
        return sorted(self.visible())

    def is_visible(self, name: str) -> bool:
        return name in self.optional or name in self.exempt

    def is_exempt(self, name: str) -> bool:
        return name in self.exempt

    def session_recoverable(self) -> dict[str, str]:
        """仅被**会话层**（会话禁用 / 精简模式）挡住的可选项——权限面板可以把它们
        重新打开。被角色策略、子任务上限、平台开关挡住的项不在此列：面板展示了
        也放不开，不展示以免误导。"""
        out: dict[str, str] = {}
        for name, reason in self.hidden.items():
            if reason not in (REASON_SESSION_DISABLED, REASON_SESSION_MINIMAL):
                continue
            entry = self.merged.get(name)
            if entry is None or name in self.exempt:
                continue
            out[name] = reason
        return out

    # ---- 拒绝 ----
    def reason(self, name: str) -> str | None:
        """可见 → None；被策略排除 → 原因码；根本不是候选（未知技能）→ None。

        调用方用 ``name in policy`` / ``reason is None and not visible`` 区分
        「未知技能」与「被禁用」两种拒绝文案。"""
        if self.is_visible(name):
            return None
        return self.hidden.get(name)

    def is_candidate(self, name: str) -> bool:
        return name in self.merged or name in self.hidden

    def denial(self, name: str) -> str | None:
        """use_skill / 斜杠 / sticky 共用的拒绝文案；可见或未知 → None。"""
        reason = self.reason(name)
        if reason is None:
            return None
        return denial_text(name, reason, self)

    # ---- 序列化 ----
    def to_snapshot(self) -> dict[str, Any]:
        """写入 AgentState 的每轮快照（图内 sticky / extra_allow 重验用）。"""
        return {
            "mode": self.mode,
            **({"agent_unresolved": self.agent_unresolved} if self.agent_unresolved else {}),
            **({"session_unresolved": self.session_unresolved} if self.session_unresolved else {}),
            "visible": self.visible_names(),
            "hidden": dict(sorted(self.hidden.items())),
        }


def denial_text(name: str, reason: str, policy: EffectiveSkillPolicy | None = None) -> str:
    """拒绝文案：点名技能与原因。会话禁用沿用旧文案（逐字不变）。"""
    if reason == REASON_SESSION_DISABLED:
        return _SESSION_DISABLED_TEXT.format(name=name)
    if reason == REASON_SESSION_MINIMAL:
        return t(
            f"[error] skill '{name}' is unavailable: this session's tool policy is in minimal mode.",
            f"[error] skill '{name}' 不可用：本会话的工具策略为精简模式。",
        )
    if reason == REASON_AGENT_DENY:
        return t(
            f"[error] skill '{name}' is turned off for this agent (Settings → Agents → Skills).",
            f"[error] skill '{name}' 已被该智能体关闭（设置 → 智能体 → 技能）。",
        )
    if reason == REASON_AGENT_NONE:
        return t(
            f"[error] skill '{name}' is unavailable: this agent has optional skills turned off.",
            f"[error] skill '{name}' 不可用：该智能体已关闭可选技能。",
        )
    if reason == REASON_CAP:
        return t(
            f"[error] skill '{name}' exceeds the skill ceiling inherited from the parent task.",
            f"[error] skill '{name}' 超出从父任务继承的技能上限。",
        )
    if reason == REASON_AMBIGUOUS:
        return t(
            f"[error] skill '{name}' is bound from several sources; keep exactly one binding in Settings → Agents → Skills.",
            f"[error] skill '{name}' 绑定了多个来源，请在 设置 → 智能体 → 技能 中只保留一个绑定。",
        )
    if reason == REASON_AGENT_INVALID:
        return t(
            f"[error] skill '{name}' is unavailable: this agent cannot be resolved (removed, archived or its "
            "skill policy is unreadable). No skills were widened.",
            f"[error] skill '{name}' 不可用：该智能体无法解析（已删除、已归档或技能策略损坏），未放宽任何技能。",
        )
    if reason == REASON_PLATFORM:
        return t(
            f"[error] skill '{name}' is unavailable: its toolset is disabled in settings.",
            f"[error] skill '{name}' 不可用：其工具集已在设置中关闭。",
        )
    if reason in (REASON_MISSING, REASON_VERSION) and policy is not None:
        for ref in policy.stale_refs:
            if ref.get("name") != name:
                continue
            where = f"{ref.get('scope')}/{ref.get('source_id') or '—'}"
            if reason == REASON_VERSION:
                return t(
                    f"[error] skill '{name}' binding is stale (version {ref.get('version')} ≠ "
                    f"{ref.get('current') or '—'}, source {where}). Rebind it in Settings → Agents → Skills; "
                    "a same-named skill from another source was NOT substituted.",
                    f"[error] skill '{name}' 的绑定已失效（版本 {ref.get('version')} ≠ "
                    f"{ref.get('current') or '—'}，来源 {where}）。请在 设置 → 智能体 → 技能 重新绑定；"
                    "未自动换成其它来源的同名技能。",
                )
            others = ref.get("elsewhere") or ""
            hint = t(
                f" Same name exists at: {others} — not substituted; rebind explicitly."
                if others else "",
                f" 其它来源存在同名：{others} —— 未自动替换，请显式重绑。" if others else "",
            )
            return t(
                f"[error] skill '{name}' is unavailable: its bound source {where} is missing.{hint}",
                f"[error] skill '{name}' 不可用：绑定的来源 {where} 已缺失。{hint}",
            )
    return t(
        f"[error] skill '{name}' is not enabled for this agent (Settings → Agents → Skills).",
        f"[error] skill '{name}' 未对该智能体启用（设置 → 智能体 → 技能）。",
    )


def skill_digest(body: str) -> str:
    return hashlib.sha256((body or "").encode("utf-8")).hexdigest()[:16]


def unmet_tools(skill: Skill, tool_names: list[str] | None) -> list[str] | None:
    """技能**显式声明**的 ``tools:`` 里当前绑定工具集一个都匹配不到的模式。

    未声明 ``tools:`` 的技能不参与（effective_tools 的 bash 兜底只服务于
    脚本型技能的授权，不代表依赖）。``tool_names`` 未知（None）→ None
    （「依赖未知」，不是「无缺口」）。"""
    if tool_names is None or not skill.allowed_tools:
        return None
    from fnmatch import fnmatch

    gaps: list[str] = []
    for pat in skill.allowed_tools:
        if pat and not any(fnmatch(n, pat) for n in tool_names):
            gaps.append(pat)
    return gaps


def declared_tool_gaps(skill: Skill, allow_patterns: list[str] | None) -> list[str]:
    """技能**显式声明**的 ``tools:`` 在一组工具名/白名单模式里一个都落不到的模式。

    ``allow_patterns`` 为 None（依赖未知）→ []；含 ``*`` → []；未声明 ``tools:`` → []。
    只用于提示，绝不改授权。"""
    from fnmatch import fnmatch

    if not allow_patterns or not skill.allowed_tools:
        return []
    if "*" in allow_patterns:
        return []
    return [
        pat for pat in skill.allowed_tools
        if pat and not any(fnmatch(a, pat) or fnmatch(pat, a) for a in allow_patterns if isinstance(a, str))
    ]


def resolve_effective_policy(
    catalog: list[SkillEntry],
    scope: SkillScope,
    *,
    agent_policy: Any = None,
) -> EffectiveSkillPolicy:
    """唯一决策点。``catalog`` 为加载器枚举出的全部来源条目（已含工具绑定继承）。"""
    from ..tool_policy import parse as parse_tool_policy
    from ..world_state import _browser_tools_enabled

    policy = EffectiveSkillPolicy(scope=scope, agent_policy=validate_skill_policy(agent_policy, strict=False))
    policy.mode = policy.agent_policy["mode"]
    browser_ok = _browser_tools_enabled()

    for entry in catalog:
        if entry.skill.name == "browser" and not browser_ok:
            # 平台开关优先于一切豁免：browser_* 工具不存在时该内置项不可用。
            policy.hidden[entry.skill.name] = REASON_PLATFORM
            continue
        policy.catalog[entry.key] = entry

    # 1) 旧优先级合并视图（inherit 模式的「全集」）。
    merged: dict[str, SkillEntry] = {}
    for key, entry in policy.catalog.items():
        merged[entry.skill.name] = entry
    policy.merged = merged

    # 2) 豁免内置单列（按名豁免，沿用 tool_policy.BUILTIN_SKILLS 现规则）。
    for name, entry in merged.items():
        if name in BUILTIN_SKILLS:
            policy.exempt[name] = entry

    session = _as_session(scope.session)
    tool_policy = parse_tool_policy(session)
    cap = session_skill_cap(session)

    # 3) 可选集合 = 非豁免的候选（豁免内置不重复计入 optional）。
    deny = set(policy.agent_policy["deny"])
    optional: dict[str, SkillEntry] = {}
    if policy.mode == "inherit":
        optional = {n: e for n, e in merged.items() if n not in policy.exempt}
    elif policy.mode == "selected":
        by_name: dict[str, list[SkillEntry]] = {}
        for ref in policy.agent_policy["refs"]:
            key = (ref["scope"], ref["source_id"], ref["name"])
            entry = policy.catalog.get(key)
            stale = dict(ref)
            if entry is None:
                stale["elsewhere"] = ", ".join(
                    sorted(f"{e.scope}/{e.source_id or '—'}" for k, e in policy.catalog.items() if k[2] == ref["name"])
                )
                policy.stale_refs.append(stale)
                policy.hidden.setdefault(ref["name"], REASON_MISSING)
                continue
            want = ref.get("version")
            if want and entry.skill.version and want != entry.skill.version:
                stale["current"] = entry.skill.version
                policy.stale_refs.append(stale)
                policy.hidden.setdefault(ref["name"], REASON_VERSION)
                continue
            if ref["name"] in policy.exempt:
                continue  # 豁免内置恒可见，不需要也不接受绑定
            by_name.setdefault(ref["name"], []).append(entry)
        for name, entries in by_name.items():
            if len(entries) > 1:
                # 多源同名：必须只留一个绑定，命令才只解析唯一 ID。
                policy.hidden[name] = REASON_AMBIGUOUS
                continue
            optional[name] = entries[0]
    # mode == "none" → 空集（「选择模式空列表等于零个可选技能」）。

    # 3a) 会话 id 给了却解析不到（无效 / 已删除）：可选技能归零，不回退全量，
    #     也不借客户端 agent_id 读别人的清单。
    if scope.session_missing:
        policy.session_unresolved = "unknown"
        for name in list(optional):
            del optional[name]
            policy.hidden[name] = REASON_SESSION_UNKNOWN

    # 3b) 角色层无法解析（未知 / 已归档 / 策略损坏）：可选技能归零，不回退全量。
    unresolved = ""
    if isinstance(agent_policy, dict):
        unresolved = str(agent_policy.get("unresolved") or "")
    policy.agent_unresolved = unresolved
    if unresolved:
        for name in list(optional):
            del optional[name]
            policy.hidden[name] = REASON_AGENT_INVALID

    # 4) 逐层收紧：agent deny → 子任务上限 → 会话禁用（内置豁免不受这三层约束）。
    for name in list(optional):
        reason: str | None = None
        if name in deny:
            reason = REASON_AGENT_DENY
        elif cap is not None and name not in cap:
            reason = REASON_CAP
        elif tool_policy["mode"] == "minimal":
            reason = REASON_SESSION_MINIMAL
        elif name in tool_policy["skills_disabled"]:
            reason = REASON_SESSION_DISABLED
        if reason:
            del optional[name]
            policy.hidden[name] = reason

    # 5) 被策略排除的候选记下灰色原因（设置页 / list_skills 用）。
    for name, entry in merged.items():
        if name in optional or name in policy.exempt or name in policy.hidden:
            continue
        if scope.session_missing:
            policy.hidden[name] = REASON_SESSION_UNKNOWN
        elif unresolved:
            policy.hidden[name] = REASON_AGENT_INVALID
        elif name in deny:
            policy.hidden[name] = REASON_AGENT_DENY
        elif policy.mode == "none":
            policy.hidden[name] = REASON_AGENT_NONE
        elif policy.mode == "selected":
            policy.hidden[name] = policy.hidden.get(name, REASON_NOT_SELECTED)
    policy.optional = optional
    return policy


__all__ = [
    "BUILTIN_SKILLS",
    "CORRUPT_AGENT_POLICY",
    "EffectiveSkillPolicy",
    "REASON_AGENT_INVALID",
    "REASON_SESSION_UNKNOWN",
    "REASON_SESSION_UNKNOWN",
    "UNRESOLVED_AGENT_POLICY",
    "classify_skill_policy",
    "SKILL_MODES",
    "SKILL_SCOPES",
    "SkillEntry",
    "SkillScope",
    "agent_skills_dir",
    "denial_text",
    "normalize_skill_policy",
    "parent_skill_cap",
    "ref_key",
    "resolve_effective_policy",
    "session_skill_cap",
    "skill_digest",
    "unmet_tools",
    "validate_skill_policy",
    "declared_tool_gaps",
]


# --------------------------------------------------------------------------- #
# 图状态内的重验（sticky 追加式通道 / extra_allow / shell handoff）
# --------------------------------------------------------------------------- #
_REF_SEP = "\x1f"


def sticky_ref_of(skill: Skill) -> str:
    """激活记录携带的来源标识：``scope␟source_id␟正文摘要``。"""
    return _REF_SEP.join((skill.scope, skill.source_id, skill.digest()))


def skill_allowed_in_state(name: str, state: dict | None) -> bool:
    """图状态里 ``name`` 当前是否仍可用。

    优先用本轮快照 ``state["skill_policy"]["visible"]``（turn 入口按 actor、来源、
    上限与会话策略统一解析）；没有快照（旧 checkpoint / 非会话调用）时按状态里的
    角色与来源现场解析。两者都没有 → 旧语义放行。"""
    snap = (state or {}).get("skill_policy")
    if isinstance(snap, dict) and isinstance(snap.get("visible"), list):
        return name in snap["visible"]
    if not (state or {}).get("agent_id"):
        return True
    from .loader import SkillLoader

    policy = SkillLoader(scope=SkillScope.from_state(state or {})).policy()
    return policy is None or policy.is_visible(name)


def sticky_skill_allowed(
    name: str,
    state: dict | None,
    *,
    loader: Any = None,
    policy: Any = None,
) -> bool:
    """追加式通道读取时重验（v1.3）：策略已排除的不复活；带来源的记录要求
    来源与激活时的正文摘要一致（技能更新后需重新激活）；**只躺在 sticky 通道里、
    没有来源记录的旧条目一律不自动激活**——本轮由 use_skill / 斜杠刚放进
    ``active_skills`` 的名字不受此限（它们是本轮显式激活，不是历史遗留）。

    有快照（``state["skill_policy"]["visible"]``）先按快照判；带角色时再按
    现场解析的可见项核对来源——快照说可见但现场解析不到该条目（来源刚被删、
    角色已失效）同样拒绝。

    ``loader`` / ``policy`` 可选：调用方（``graph._skill_extra_allow`` 等）已在
    本次调用里解析过同一作用域的加载器与策略时传入，避免按技能数重复枚举与
    重复解析（PERF-01）；不传则与旧行为完全一致地现场构造。"""
    snap = (state or {}).get("skill_policy")
    has_snap = isinstance(snap, dict) and isinstance(snap.get("visible"), list)
    if has_snap and name not in snap["visible"]:
        return False
    agent_id = (state or {}).get("agent_id")
    if not agent_id:
        # 无快照且无角色层 → 旧语义放行；有快照时上面已按快照判过。
        return True
    ref = ((state or {}).get("sticky_skill_refs") or {}).get(name)
    activated_now = name in ((state or {}).get("active_skills") or [])
    has_ref = isinstance(ref, str) and bool(ref)
    parts: list[str] = []
    if has_ref:
        parts = ref.split(_REF_SEP)
        if len(parts) != 3:
            return False  # 非法格式：不自动激活
    if not has_snap or has_ref:
        # 无快照（旧 checkpoint）需要现场可见性；带来源记录需要现场来源/摘要核对。
        if loader is None or policy is None:
            from .loader import SkillLoader

            if loader is None:
                loader = SkillLoader(scope=SkillScope.from_state(state or {}))
            if policy is None:
                policy = loader.policy()
    if not has_snap and policy is not None and not policy.is_visible(name):
        return False
    if not has_ref:
        # v1.3：旧的无来源记录只做名称级重验且不自动激活；本轮显式激活除外。
        if not activated_now:
            log.debug("sticky skill %s dropped: legacy record without source", name)
        return activated_now
    scope_id, source_id, digest = parts
    entry = policy.visible().get(name) if policy else None
    if entry is None:
        log.info("sticky skill %s dropped: no longer resolvable for agent=%s", name, agent_id)
        return False  # 快照可见但现场解析不到：不复活
    if entry.scope != scope_id or entry.source_id != source_id:
        return False
    if not digest:
        return True
    current = loader.visible_skill(name, policy)  # 已确认可见后才读正文
    return current is not None and current.digest() == digest
