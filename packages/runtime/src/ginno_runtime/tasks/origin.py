"""后台任务的发起身份（docs/agent-product-review 技术方案 §8.2 · P13）。

任务中心的「智能体标签」表示**任务发起时**的智能体。身份在创建点
（``registry.spawn`` / ``register_external`` / ``adopt_shell``）从可信执行
上下文固化——唯一可信源是服务端绑定的 ``origin_session``，不是模型自报：

* ``agent``  个人会话 → ``meta.agent_id``（P03：一个个人会话固定一个智能体）；
* ``member`` 团队成员实例的会话 → 成员 ``agent_id`` + 显示名 + 团队名；
* ``team``   团队主会话（用户 @ 成员的协作空间，不是成员实例）→ 只记团队，
  文案「团队 · 未指定」；
* ``system`` 无发起会话（纯系统任务）；
* ``unknown`` 无法确认——**绝不**按同名、当前人或默认人猜测。

历史兼容（``resolve_legacy``）：旧记录缺 ``origin_kind`` 时按 ``origin_session``
补全一次并持久化（index + 内存 record），重启不再重算。但旧记录**没有任务
创建时的身份证据**：

* 个人会话的 ``meta.agent_id`` 是可变的——每轮可被 ``agent_override`` 改写
  （ws/invoke.py），升级前的会话没有绑定历史；``maintenance`` DATA-03 还会把
  无智能体的旧会话直接填成默认人。所以个人会话来源的旧记录一律 ``unknown``，
  不得用当前身份回填；
* 无 ``origin_session`` 的旧记录同样 ``unknown``——「没有会话」不等于「纯系统」；
* 团队归属只认「名册 + 时间」两件证据（名册本身可重挂，不能单独证明历史
  归属）：会话是团队主会话 → ``team``，是某个成员实例的会话 → ``member``，且
  团队/成员实例的 ``created`` 不晚于任务 ``started_at``——团队后建、成员实例
  后加（移除后重挂同一会话）都说明任务发起时这份编制还不存在，一律
  ``unknown``。实例的 agent_id 在 ``add_member`` 时固定，``PATCH members``
  不允许改 agent_id；``main_session_id`` 没有 HTTP 写入口（maintenance 只清空）。

显示侧（``view`` / ``facets``）按 ID 解析最新名称，失效回退名称快照；
同名角色附短 ID。一次调用只读一遍 agents/teams 目录，不逐行请求。
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from . import store

KIND_AGENT = "agent"
KIND_MEMBER = "member"
KIND_TEAM = "team"
KIND_SYSTEM = "system"
KIND_UNKNOWN = "unknown"
ORIGIN_KINDS = (KIND_AGENT, KIND_MEMBER, KIND_TEAM, KIND_SYSTEM, KIND_UNKNOWN)

# 固化在任务 record 上的键（全部可空；``origin_kind`` 是「已固化」的哨兵）。
ORIGIN_KEYS = (
    "origin_kind",
    "origin_agent_id",
    "origin_agent_name_snapshot",
    "origin_team_id",
    "origin_team_name_snapshot",
    "origin_member_id",
)

SHORT_ID_LEN = 6
NAME_MAX = 80


def system_origin() -> dict[str, Any]:
    return {key: None for key in ORIGIN_KEYS} | {"origin_kind": KIND_SYSTEM}


def unknown_origin() -> dict[str, Any]:
    return {key: None for key in ORIGIN_KEYS} | {"origin_kind": KIND_UNKNOWN}


def _clip(text: Any) -> str:
    return str(text or "").strip()[:NAME_MAX]


def _agents_by_id() -> dict[str, Any]:
    from ..agents import registry as agent_registry

    return {a.id: a for a in agent_registry.list_agents()}


def _teams_by_id() -> dict[str, dict]:
    from ..teams import store as team_store

    return {str(t.get("id")): t for t in team_store.list_teams() if t.get("id")}


def _find_meta(session_id: str):
    from ..session_meta import _find_meta as find

    return find(session_id)


def resolve_from_session(
    session_id: str | None,
    *,
    agents: dict[str, Any] | None = None,
    teams: dict[str, dict] | None = None,
) -> dict[str, Any]:
    """按可信会话 ID 解析发起身份；返回 ORIGIN_KEYS 字段（不抛异常）。

    解析失败一律 ``unknown``/``system``，不猜测。
    """
    if not session_id:
        return system_origin()
    try:
        found = _find_meta(session_id)
    except Exception:  # noqa: BLE001 — 坏索引不拖垮任务系统
        found = None
    if found is None:
        return unknown_origin()
    meta = found[0] or {}
    agents = _agents_by_id() if agents is None else agents
    teams = _teams_by_id() if teams is None else teams

    # 团队反查：成员会话 → 实例身份；主会话 → 仅团队。
    hit = _team_hit(session_id)
    if hit is not None:
        team, member = hit
        return _team_origin(team, member, agents)

    agent_id = str(meta.get("agent_id") or "") or None
    if not agent_id and meta.get("type") == "subagent" and meta.get("parent_session_id"):
        # 子任务优先实际发起身份：子会话没记 agent_id 时沿 parent_session_id
        # 走一跳（会话元数据里的结构字段，不是展示会话/默认人）。
        parent = _find_meta(str(meta["parent_session_id"]))
        agent_id = str(((parent[0] if parent else None) or {}).get("agent_id") or "") or None
    if not agent_id:
        return unknown_origin()
    return {
        "origin_kind": KIND_AGENT,
        "origin_agent_id": agent_id,
        "origin_agent_name_snapshot": _agent_name(agents, agent_id),
        "origin_team_id": None,
        "origin_team_name_snapshot": None,
        "origin_member_id": None,
    }


def _team_hit(session_id: str):
    """(team, member|None)；团队目录坏了当作不属于任何团队。"""
    try:
        from ..teams import store as team_store

        return team_store.team_of_session(session_id)
    except Exception:  # noqa: BLE001
        return None


def _team_origin(team: dict, member: dict | None, agents: dict[str, Any]) -> dict[str, Any]:
    team_id = str(team.get("id") or "") or None
    team_name = _clip(team.get("name")) or None
    if member is not None:
        agent_id = str(member.get("agent_id") or "") or None
        display = _clip(member.get("display_name"))
        return {
            "origin_kind": KIND_MEMBER,
            "origin_agent_id": agent_id,
            "origin_agent_name_snapshot": display or _agent_name(agents, agent_id),
            "origin_team_id": team_id,
            "origin_team_name_snapshot": team_name,
            "origin_member_id": str(member.get("instance_id") or "") or None,
        }
    return {
        "origin_kind": KIND_TEAM,
        "origin_agent_id": None,
        "origin_agent_name_snapshot": None,
        "origin_team_id": team_id,
        "origin_team_name_snapshot": team_name,
        "origin_member_id": None,
    }


def _existed_at(stamp: Any, started_at: Any) -> bool:
    """``stamp``（团队/成员实例/会话的 created）是否不晚于任务发起时刻。

    任一侧缺数字即视为无证据（False）——旧记录缺 ``started_at`` 时不猜。
    """
    try:
        return float(stamp) <= float(started_at)
    except (TypeError, ValueError):
        return False


def resolve_legacy(
    session_id: str | None,
    *,
    started_at: Any = None,
    agents: dict[str, Any] | None = None,
    teams: dict[str, dict] | None = None,
) -> dict[str, Any]:
    """升级前写的旧记录（缺 ``origin_kind``）的来源补全——只认结构性证据。

    与 ``resolve_from_session``（创建点、当下即事实）不同：这里的「现在」
    晚于任务创建，个人会话当前绑定的智能体可能已被换绑过，不能回填。

    * 无会话 / 会话已删且不在任何团队名册 → ``unknown``（不猜 system）；
    * 团队主会话 → ``team``；成员实例会话 → ``member``；
    * 个人会话（含子会话）→ ``unknown``：没有创建时的身份证据。

    团队两条还必须满足「编制在任务发起时已存在」：``team.created`` /
    ``member.created`` / 会话 meta ``created`` 均不晚于 ``started_at``
    （传 None 一律 ``unknown``）。名册是可重挂的——建队可把任意既有会话
    指成主会话、成员实例可移除后以同一会话重加——单看「现在在名册里」
    不能证明任务发起时的归属。
    """
    if not session_id:
        return unknown_origin()
    # 团队编制是结构性证据：以名册为准，不要求会话元数据仍在
    # （主会话被删不影响「这条任务来自该团队」的事实）。
    hit_team = _team_hit(session_id)
    if hit_team is None:
        return unknown_origin()
    team, member = hit_team
    if not _existed_at(team.get("created"), started_at):
        return unknown_origin()
    if member is not None and not _existed_at(member.get("created"), started_at):
        return unknown_origin()
    try:
        found = _find_meta(session_id)
    except Exception:  # noqa: BLE001 — 坏索引不拖垮任务系统
        found = None
    meta = (found[0] if found else None) or {}
    if member is not None and meta and meta.get("type") != "team-member":
        # 成员会话一律由服务端建队接口创建（type=team-member；仅渠道绑定会改写）；
        # 名册里挂着别的类型的会话，说明是事后 member_add_session 挂进去的，
        # 不是成员实例自己的会话——不算证据。
        return unknown_origin()
    agents = _agents_by_id() if agents is None else agents
    teams = _teams_by_id() if teams is None else teams
    return _team_origin(team, member, agents)


def _agent_name(agents: dict[str, Any], agent_id: str | None) -> str | None:
    cfg = agents.get(agent_id or "")
    if cfg is not None:
        return _clip(getattr(cfg, "name", "") or agent_id) or None
    return agent_id


def stamp(record: dict[str, Any]) -> dict[str, Any]:
    """就地固化发起身份（record 尚未带 ``origin_kind`` 时）。返回同一 dict。"""
    if record.get("origin_kind") in ORIGIN_KINDS:
        return record
    record.update(resolve_from_session(record.get("origin_session")))
    return record


# --------------------------------------------------------------------------- #
# 显示侧：按 ID 解析最新名称，失效回退快照
# --------------------------------------------------------------------------- #

NAME_SOURCE_LIVE = "live"
NAME_SOURCE_SNAPSHOT = "snapshot"
NAME_SOURCE_ID = "id"
NAME_SOURCE_NONE = "none"


def short_id(agent_id: str | None) -> str | None:
    return agent_id[:SHORT_ID_LEN] if agent_id else None


def _is_terminal(status: str | None) -> bool:
    return bool(status) and status != store.STATUS_RUNNING


def view(record: dict[str, Any], agents: dict[str, Any], teams: dict[str, dict],
         name_counts: Counter | None = None) -> dict[str, Any]:
    """任务 record → 标签视图（不含路径/日志/源会话标题等敏感来源）。"""
    kind = record.get("origin_kind") or KIND_UNKNOWN
    if kind not in ORIGIN_KINDS:
        kind = KIND_UNKNOWN
    agent_id = record.get("origin_agent_id") or None
    team_id = record.get("origin_team_id") or None
    member_id = record.get("origin_member_id") or None
    snapshot = _clip(record.get("origin_agent_name_snapshot")) or None

    agent_name: str | None = None
    name_source = NAME_SOURCE_NONE
    agent_missing = False
    agent_archived = False
    if agent_id:
        cfg = agents.get(agent_id)
        if cfg is None:
            agent_missing = True
            agent_name = snapshot
            name_source = NAME_SOURCE_SNAPSHOT if snapshot else NAME_SOURCE_ID
        else:
            as_dict = cfg.to_dict() if hasattr(cfg, "to_dict") else dict(cfg)
            agent_archived = bool(as_dict.get("archived", False))
            if kind == KIND_MEMBER and member_id and team_id in teams:
                try:
                    from ..teams import store as team_store

                    member = team_store.get_member(team_id, member_id) or {}
                except Exception:  # noqa: BLE001
                    member = {}
                agent_name = _clip(member.get("display_name")) or None
            if not agent_name:
                agent_name = _clip(as_dict.get("name")) or snapshot or agent_id
            name_source = NAME_SOURCE_LIVE
    elif snapshot:
        agent_name = snapshot
        name_source = NAME_SOURCE_SNAPSHOT

    team_name: str | None = None
    team_missing = False
    if team_id:
        team = teams.get(team_id)
        if team is None:
            team_missing = True
            team_name = _clip(record.get("origin_team_name_snapshot")) or None
        else:
            team_name = _clip(team.get("name")) or _clip(record.get("origin_team_name_snapshot")) or None

    return {
        "kind": kind,
        "agent_id": agent_id,
        "agent_name": agent_name,
        "name_source": name_source,
        "agent_missing": agent_missing,
        "agent_archived": agent_archived,
        "short_id": short_id(agent_id),
        "name_duplicate": bool(agent_name and name_counts and name_counts.get(agent_name, 0) > 1),
        "member_id": member_id,
        "team_id": team_id,
        "team_name": team_name,
        "team_missing": team_missing,
    }


class OriginCatalog:
    """一批 record 共用的 agents/teams 快照——避免逐行请求角色详情。"""

    def __init__(self) -> None:
        try:
            self.agents = _agents_by_id()
        except Exception:  # noqa: BLE001 — 角色目录坏了，标签退回快照
            self.agents = {}
        try:
            self.teams = _teams_by_id()
        except Exception:  # noqa: BLE001
            self.teams = {}
        self.name_counts = Counter(
            _clip(a.to_dict().get("name") if hasattr(a, "to_dict") else getattr(a, "name", ""))
            for a in self.agents.values()
        )

    def view(self, record: dict[str, Any]) -> dict[str, Any]:
        return view(record, self.agents, self.teams, self.name_counts)

    def resolve(self, session_id: str | None) -> dict[str, Any]:
        return resolve_from_session(session_id, agents=self.agents, teams=self.teams)

    def resolve_legacy(self, session_id: str | None, **kw: Any) -> dict[str, Any]:
        return resolve_legacy(session_id, agents=self.agents, teams=self.teams, **kw)


def facet_key(origin: dict[str, Any]) -> tuple[str, str]:
    """筛选键：成员/个人按 agent_id，团队任务按 team_id，其余按 kind。"""
    if origin["kind"] in (KIND_AGENT, KIND_MEMBER) and origin["agent_id"]:
        return ("agent", origin["agent_id"])
    if origin["kind"] == KIND_TEAM and origin["team_id"]:
        return ("team", origin["team_id"])
    return ("kind", origin["kind"])


def facets(records: list[dict[str, Any]], catalog: OriginCatalog) -> list[dict[str, Any]]:
    """全部任务（不受筛选影响）的发起身份分组计数，供筛选条渲染。"""
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for rec in records:
        v = catalog.view(rec)
        key = facet_key(v)
        g = groups.get(key)
        if g is None:
            g = {**v, "filter": key[0], "filter_id": key[1], "running": 0, "total": 0}
            groups[key] = g
        g["total"] += 1
        if not _is_terminal(rec.get("status")):
            g["running"] += 1
    out = list(groups.values())
    out.sort(key=lambda g: (-g["total"], -(g["running"]), g.get("agent_name") or "", g["filter_id"]))
    return out
