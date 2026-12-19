"""MemoryScope: the single authority for what memory an execution may read/write.

Derived from the trusted execution context (persisted session meta + team
membership + the actor the runtime bound to the turn) — never from a request
body (agent-product-review 技术方案 §6「scope 由执行上下文推导」).

|执行环境|read_private|read_global|capture|capture_target|hindsight_write|
|---|---|---|---|---|---|
|native 个人|policy.read_private|policy.read_global|policy.capture|agent 私有池|policy.hindsight_write|
|团队主会话 / 实例 / 话题 / 子树|policy.team_private **且** 本群显式授权条目|policy.read_global|policy.capture（归档团队不采集）|团队候选文件（待确认）|默认否|
|hindsight|否（原生不注入）|否|否|—|仅显式工具且策略允许|
|off|否|否|否|不采集|否|
|身份不明 / 会话不存在 / 名册缺失或异常 / 与会话绑定不一致|否|仅全局|否|不采集|否|

隔离原则：证据不足一律拒绝私有读取、采集和写入。团队归属以「会话声明的类型 +
名册反查 + 父会话继承」交叉验证——声明了团队类型却查不到名册的会话（孤儿）
不回落成个人会话。``team_private`` 只是角色级总开关，必须叠加该群（成员实例 /
主会话）上用户显式勾选的条目授权才生效，不会跨群暴露。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from ..agents.registry import DEFAULT_MEMORY_POLICY
from .store import valid_agent_id

MODE_NATIVE = "native"
MODE_HINDSIGHT = "hindsight"
MODE_OFF = "off"

TEAM_SESSION_TYPES = ("team", "team-member")
# 明确的个人会话类型：名册里有坏文件时也不受牵连（它们从不是团队会话）。
PERSONAL_SESSION_TYPES = ("main", "subagent", "scheduled", "channel", "delegation")
MAX_PARENT_HOPS = 4


@dataclass(frozen=True)
class MemoryScope:
    session_id: str = ""
    mode: str = MODE_NATIVE
    agent_id: str = ""
    actor_agent_id: str = ""
    team_id: str = ""
    instance_id: str = ""
    # '' | main | member | subtree — 会话在团队里的位置（名册验证过才有值）
    team_role: str = ""
    team_archived: bool = False
    # 本群用户显式授权给该会话读取的私有条目 id（成员实例 / 主会话各自一份）。
    # 能否读到正文以 ``private_grant_revisions`` 为准：授权绑定**内容版本**（条目
    # revision），条目被个人纠正（id 不变、内容原地更新、revision+1）后旧授权
    # 自动失效，须重新授权。``private_grant`` 只用于展示 / 清单。
    private_grant: tuple[str, ...] = ()
    private_grant_revisions: dict[str, int] | None = None
    project: str = "default"
    identity_ok: bool = False
    policy: dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_MEMORY_POLICY))
    reasons: tuple[str, ...] = ()

    @property
    def is_team(self) -> bool:
        return self.identity_ok and bool(self.team_id)

    @property
    def read_private(self) -> bool:
        if not self.identity_ok or self.mode != MODE_NATIVE or not self.agent_id:
            return False
        if self.is_team:
            # 角色级总开关 × 本群显式授权条目：缺一不可，绝不跨群。
            granted = self.granted_entries if self.private_grant_revisions is not None else self.private_grant
            return bool(self.policy["team_private"]) and bool(granted)
        return bool(self.policy["read_private"])

    @property
    def granted_entries(self) -> tuple[tuple[str, int], ...]:
        """``((entry_id, revision), ...)``：该 scope 所持的（条目, 版本）授权。"""
        revs = self.private_grant_revisions
        if revs is None:  # 旧式 scope（手工构造，只有 id）：等同版本 1
            return tuple((i, 1) for i in self.private_grant)
        return tuple((i, revs[i]) for i in self.private_grant if i in revs)

    @property
    def read_global(self) -> bool:
        # 全局 MEMORY.md 是用户共享的偏好，不归属任何智能体：身份不明也可读，
        # 只有已解析的策略能关掉它。私有记忆则始终要求身份已解析。
        if self.mode != MODE_NATIVE:
            return False
        return bool(self.policy["read_global"]) if self.identity_ok else True

    @property
    def capture(self) -> bool:
        if not self.identity_ok or self.mode != MODE_NATIVE or self.policy["capture"] == "off":
            return False
        return not (self.is_team and self.team_archived)

    @property
    def passive_capture(self) -> bool:
        """Turn-end capture. ``capture="review"`` turns passive capture off and
        keeps only explicit ``memory_save`` candidates."""
        return self.capture and self.policy["capture"] != "review"

    @property
    def capture_target(self) -> str | None:
        return ("team" if self.is_team else "agent") if self.capture else None

    @property
    def direct_save(self) -> bool:
        """``write_target="agent"``: an explicit ``memory_save`` in a personal
        session writes straight into the bound agent's private store. Every
        other scope / ``write_target="review"`` keeps explicit saves as
        candidates (private pool → distil → user accepts)."""
        return self.identity_ok and self.mode == MODE_NATIVE and not self.is_team and self.policy["write_target"] == "agent"

    @property
    def auto_save(self) -> bool:
        """``capture="auto-save"`` may auto-apply a distilled draft to the agent's
        own private memory. Needs ``write_target="agent"`` too ("review" = never
        auto-applied) and never applies to a team scope."""
        return self.direct_save and self.policy["capture"] == "auto-save"

    @property
    def hindsight_write(self) -> bool:
        if self.is_team and self.team_archived:
            return False
        return self.identity_ok and self.mode == MODE_HINDSIGHT and bool(self.policy["hindsight_write"])

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["reasons"] = list(self.reasons)
        out["private_grant"] = list(self.private_grant)
        out["private_grant_revisions"] = dict(self.private_grant_revisions) if self.private_grant_revisions is not None else None
        out.update(
            read_private=self.read_private,
            read_global=self.read_global,
            capture=self.capture,
            passive_capture=self.passive_capture,
            hindsight_write=self.hindsight_write,
            capture_target=self.capture_target,
            write_target=str(self.policy["write_target"]),
            direct_save=self.direct_save,
            auto_save=self.auto_save,
            team_role=self.team_role,
        )
        return out


def _deny(session_id: str, mode: str, *reasons: str, **kw: Any) -> MemoryScope:
    kw.pop("identity_ok", None)
    return MemoryScope(session_id=session_id, mode=mode, identity_ok=False, reasons=reasons, **kw)


def grant_map(obj: dict | None) -> dict[str, int]:
    """``{entry_id: revision}``：授权绑定的内容版本。

    新形态 ``{"private_memory": {"entries": [{"id": ..., "revision": n}, ...]}}``。
    旧数据只有裸 id 串（无版本）：按版本 1 处理——条目只要被编辑过（revision>1）
    就不再匹配，**旧授权不会自动放行更新后的内容**；从未编辑过的老条目照常可读。
    """
    if not isinstance(obj, dict):
        return {}
    raw = obj.get("private_memory")
    if not isinstance(raw, dict) or not isinstance(raw.get("entries"), list):
        return {}
    out: dict[str, int] = {}
    for e in raw["entries"]:
        if isinstance(e, str) and e:
            out[e] = 1
        elif isinstance(e, dict) and isinstance(e.get("id"), str) and e["id"]:
            try:
                out[e["id"]] = max(int(e.get("revision") or 1), 1)
            except (TypeError, ValueError):
                out[e["id"]] = 1
    return out


def grant_ids(obj: dict | None) -> tuple[str, ...]:
    """User-granted private entry ids on one team / member record.

    Only the explicit shape ``{"private_memory": {"entries": ["<id>", ...]}}``
    counts. A bare boolean (``private_memory: true``) grants nothing —
    「指定成员 + 所选条目」是硬要求。
    """
    return tuple(dict.fromkeys(grant_map(obj)))


class _Broken:
    pass


_BROKEN = _Broken()


def _team_lookup(session_id: str) -> tuple[dict, dict | None] | None | _Broken:
    """Roster lookup. ``(team, member|None)`` / ``None`` (not a team session) /
    ``_BROKEN`` when the roster store is unreadable or malformed."""
    from ..teams.store import team_of_session

    try:
        found = team_of_session(session_id)
    except Exception:  # noqa: BLE001 — 名册读不出 → 不当成个人会话
        return _BROKEN
    if found is None:
        return None
    team, member = found
    if not isinstance(team, dict) or not str(team.get("id") or ""):
        return _BROKEN
    if member is not None and (not isinstance(member, dict) or not str(member.get("instance_id") or "")):
        return _BROKEN
    return team, member


def _unreadable_rosters() -> bool:
    try:
        from ..teams.store import unreadable_rosters

        return bool(unreadable_rosters())
    except Exception:  # noqa: BLE001 — 问不出来就按「有坏名册」处理
        return True


def _resolve_team(session: dict, session_id: str) -> tuple[dict, dict | None, str, str | None]:
    """Return (team, member|None, role, deny_reason).

    Evidence order: roster hit on this session → roster hit on an ancestor
    (subagent subtree inherits its parent's team). A session that *declares* a
    team type but has no roster evidence is denied instead of falling back to
    personal. A broken roster store denies every session without an explicit
    personal type (one corrupt file must not leak private memory to sessions
    of unknown origin).
    """
    stype = str(session.get("type") or "")
    declared = stype in TEAM_SESSION_TYPES
    found = _team_lookup(session_id)
    hops = 0
    ancestor: dict = session
    # 只有 subagent 子会话继承父会话的团队；自称 team/team-member 却不在名册里的
    # 会话是孤儿，不能借父链（如被移除成员的会话仍挂在主会话下）重新取得团队身份。
    inherit = stype == "subagent"
    while inherit and found is None and hops < MAX_PARENT_HOPS:
        parent_id = str(ancestor.get("parent_session_id") or "")
        parent = None
        if parent_id:
            try:
                from ..session_meta import _resolve_session_meta

                parent = _resolve_session_meta(parent_id)
            except Exception:  # noqa: BLE001 — 父链断了 → 只信本会话的证据
                parent = None
        if not isinstance(parent, dict):
            break
        hops += 1
        ancestor = parent
        found = _team_lookup(parent_id)
        if found is not None and found is not _BROKEN:
            declared = True
    if found is _BROKEN:
        if declared or stype not in PERSONAL_SESSION_TYPES:
            return {}, None, "", "team_roster_unreadable"
        return {}, None, "", None
    if found is None:
        if declared:
            return {}, None, "", "team_roster_missing"
        if stype not in PERSONAL_SESSION_TYPES and _unreadable_rosters():
            return {}, None, "", "team_roster_unreadable"
        return {}, None, "", None
    team, member = found
    role = "member" if (member is not None and hops == 0) else ("main" if hops == 0 else "subtree")
    return team, member, role, None


def resolve_scope(session_id: str | None, actor_agent_id: str | None = None,
                  memory_mode: str | None = None, project: str | None = None) -> MemoryScope:
    """Resolve the memory scope for one execution. Never raises; unknown → deny."""
    from ..agents.registry import get_agent
    from ..session_meta import _resolve_session_meta

    sid = session_id or ""
    session: dict = {}
    if sid:
        # 内存登记优先；被 LRU 逐出的会话回落到磁盘索引（已缓存），保证 scope
        # 不随注册表容量漂移。索引是主记录的可重建投影，agent_id 以其为准。
        try:
            meta = _resolve_session_meta(sid)
        except Exception:  # noqa: BLE001 — 索引损坏 → 按无身份处理（默认拒绝）
            meta = None
        if not isinstance(meta, dict):
            # sid 有值但任何登记处都查不到：没有可核验的归属证据 → 拒绝私有读写。
            return _deny(sid, memory_mode or MODE_NATIVE, "session_not_found",
                         actor_agent_id=str(actor_agent_id or ""))
        session = dict(meta)
    mode = memory_mode or session.get("memory_mode") or MODE_NATIVE
    if mode not in (MODE_NATIVE, MODE_HINDSIGHT, MODE_OFF):
        mode = MODE_NATIVE

    bound = str(session.get("agent_id") or "")
    actor = str(actor_agent_id or "").strip()
    # 无会话（CLI 直调、无 sid）时信任运行时绑定的 actor；有会话记录时两者
    # 必须一致——不一致即拒绝（禁止隐式换绑后读别人的私有记忆）。
    agent_id = bound or actor
    if not agent_id:
        return _deny(sid, mode, "no_identity")
    if not valid_agent_id(agent_id):
        return _deny(sid, mode, "invalid_identity", agent_id=agent_id, actor_agent_id=actor)
    if bound and actor and bound != actor:
        return _deny(sid, mode, "identity_mismatch", agent_id=bound, actor_agent_id=actor)
    agent = get_agent(agent_id)
    if agent is None:
        return _deny(sid, mode, "identity_not_found", agent_id=agent_id, actor_agent_id=actor)
    policy = dict(agent.memory_policy)

    team: dict = {}
    member: dict | None = None
    team_id = instance_id = team_role = ""
    archived = False
    grant: tuple[str, ...] = ()
    grant_revs: dict[str, int] = {}
    if sid:
        team, member, team_role, deny = _resolve_team(session, sid)
        if deny:
            return _deny(sid, mode, deny, agent_id=agent_id, actor_agent_id=actor)
        if team:
            team_id = str(team.get("id") or "")
            instance_id = str((member or {}).get("instance_id") or "")
            archived = bool(team.get("archived"))
            wanted = grant_map(member) if member is not None else grant_map(team)
            if wanted:
                # 只保留该角色现存的条目：删除（墓碑）后授权自动失效，不复活。
                from .store import MemoryStoreError, agent_store

                try:
                    live_ids = {e.id for e in agent_store(agent_id).entries()}
                except MemoryStoreError:
                    live_ids = set()
                wanted = {i: r for i, r in wanted.items() if i in live_ids}
            grant, grant_revs = tuple(wanted), wanted
            roster_agent = str((member or {}).get("agent_id") or "")
            if team_role == "member" and roster_agent and roster_agent != agent_id:
                # 名册记着这个实例属于谁；会话被换绑到别的角色 → 拒绝（不读任何一方的私有记忆）。
                return _deny(sid, mode, "team_member_mismatch", agent_id=agent_id, actor_agent_id=actor)

    reasons: list[str] = []
    if mode == MODE_OFF:
        reasons.append("memory_off")
    if archived:
        reasons.append("team_archived")
    return MemoryScope(
        session_id=sid, mode=mode, agent_id=agent_id, actor_agent_id=actor, team_id=team_id,
        instance_id=instance_id, team_role=team_role, team_archived=archived, private_grant=grant,
        private_grant_revisions=grant_revs,
        project=project or session.get("project") or "default",
        identity_ok=True, policy=policy, reasons=tuple(reasons),
    )
