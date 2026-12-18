"""MemoryScope: the single authority for what memory an execution may read/write.

Derived from the trusted execution context (persisted session meta + team
membership + the actor the runtime bound to the turn) — never from a request
body (agent-product-review 技术方案 §6「scope 由执行上下文推导」).

|执行环境|read_private|read_global|capture|capture_target|hindsight_write|
|---|---|---|---|---|---|
|native 个人|policy.read_private|policy.read_global|policy.capture|agent 私有池|policy.hindsight_write|
|团队实例|policy.team_private（默认否）|policy.read_global|policy.capture|团队实例候选文件|默认否|
|hindsight|否（原生不注入）|否|否|—|仅显式工具且策略允许|
|off|否|否|否|不采集|否|
|身份不明 / 与会话绑定不一致|否|否|否|不采集|否|
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from ..agents.registry import DEFAULT_MEMORY_POLICY
from .store import valid_agent_id

MODE_NATIVE = "native"
MODE_HINDSIGHT = "hindsight"
MODE_OFF = "off"


@dataclass(frozen=True)
class MemoryScope:
    session_id: str = ""
    mode: str = MODE_NATIVE
    agent_id: str = ""
    actor_agent_id: str = ""
    team_id: str = ""
    instance_id: str = ""
    project: str = "default"
    identity_ok: bool = False
    policy: dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_MEMORY_POLICY))
    reasons: tuple[str, ...] = ()

    @property
    def is_team(self) -> bool:
        return bool(self.team_id and self.instance_id)

    @property
    def read_private(self) -> bool:
        if not self.identity_ok or self.mode != MODE_NATIVE or not self.agent_id:
            return False
        return bool(self.policy["team_private"]) if self.is_team else bool(self.policy["read_private"])

    @property
    def read_global(self) -> bool:
        # 全局 MEMORY.md 是用户共享的偏好，不归属任何智能体：身份不明也可读，
        # 只有已解析的策略能关掉它。私有记忆则始终要求身份已解析。
        if self.mode != MODE_NATIVE:
            return False
        return bool(self.policy["read_global"]) if self.identity_ok else True

    @property
    def capture(self) -> bool:
        return self.identity_ok and self.mode == MODE_NATIVE and self.policy["capture"] != "off"

    @property
    def capture_target(self) -> str | None:
        return ("team" if self.is_team else "agent") if self.capture else None

    @property
    def hindsight_write(self) -> bool:
        return self.identity_ok and self.mode == MODE_HINDSIGHT and bool(self.policy["hindsight_write"])

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["reasons"] = list(self.reasons)
        out.update(
            read_private=self.read_private,
            read_global=self.read_global,
            capture=self.capture,
            hindsight_write=self.hindsight_write,
            capture_target=self.capture_target,
        )
        return out


def _deny(session_id: str, mode: str, *reasons: str, **kw: Any) -> MemoryScope:
    return MemoryScope(session_id=session_id, mode=mode, identity_ok=False, reasons=reasons, **kw)


def resolve_scope(session_id: str | None, *, actor_agent_id: str | None = None,
                  memory_mode: str | None = None, project: str | None = None) -> MemoryScope:
    """Resolve the memory scope for one execution. Never raises; unknown → deny."""
    from ..agents.registry import get_agent
    from ..session_meta import _resolve_session_meta

    sid = session_id or ""
    # 内存登记优先；被 LRU 逐出的会话回落到磁盘索引（已缓存），保证 scope 不随
    # 注册表容量漂移。索引是主记录的可重建投影，agent_id 以其为准。
    try:
        session = dict(_resolve_session_meta(sid) or {}) if sid else {}
    except Exception:  # noqa: BLE001 — 索引损坏 → 按无身份处理（默认拒绝）
        session = {}
    mode = memory_mode or session.get("memory_mode") or MODE_NATIVE
    if mode not in (MODE_NATIVE, MODE_HINDSIGHT, MODE_OFF):
        mode = MODE_NATIVE

    bound = str(session.get("agent_id") or "")
    actor = str(actor_agent_id or "").strip()
    # 无会话记录（CLI / 无 registry 的调用）信任运行时绑定的 actor；有记录时
    # 两者必须一致——不一致即拒绝（禁止隐式换绑后读别人的私有记忆）。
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

    team_id = instance_id = ""
    if sid:
        try:
            from ..teams.store import team_of_session

            found = team_of_session(sid)
        except Exception:  # noqa: BLE001 — registry broken → treat as non-team but log-free
            found = None
        if found:
            team, member = found
            team_id = str(team.get("id") or "")
            instance_id = str((member or {}).get("instance_id") or "") if member else ""

    reasons: list[str] = []
    if mode == MODE_OFF:
        reasons.append("memory_off")
    return MemoryScope(
        session_id=sid, mode=mode, agent_id=agent_id, actor_agent_id=actor, team_id=team_id,
        instance_id=instance_id, project=project or session.get("project") or "default",
        identity_ok=True, policy=policy, reasons=tuple(reasons),
    )
