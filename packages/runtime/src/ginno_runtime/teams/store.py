"""AgentTeam 编制存储（agent-team-design.md §3.2）。

一个团队 = ``teams/<team_id>.json``：主会话 + 成员实例数组 + 共享 workspace。
成员实例（AgentInstance）是「Agent 实体化」的落点——Agent 只是角色模板，
实例才有自己的 session、状态与记忆（§3.1）。

并发纪律照抄 ``session_meta._IDX_LOCK`` 的 2026-10-05 事故教训：所有写路径
串行（进程内 ``threading.RLock`` 足够——调用方横跨事件循环与后台线程）+
原子落盘（tmp + ``os.replace``），读端永远只见完整文件。

模块契约：读函数绝不抛异常（坏文件按缺失处理）；写函数失败返回 ``None``/
``False``，由调用方决定如何呈现。
"""

from __future__ import annotations

import os
import threading
import time
import uuid

from ginno_runtime import jsonx as json

from .. import paths

# 见模块 docstring：所有写路径必须串行。RLock 而非 Lock——patch 内部会调
# get_team（同一线程重入）。
_LOCK = threading.RLock()

# 成员数硬上限（§5.6）：面板可读性 + 并发 token 成本。超出提示先归档。
MAX_MEMBERS = 6

# 同团队**同时在跑**的成员 turn 上限（§5.6「成本失控」风险项，原型
# 「并发上限 3，当前 2/3」）：只限「投递新开 turn」，steer 不占额度
# （它本来就依附在跑着的 turn 上）。满了排队，turn 结束自动 drain。
MAX_CONCURRENT_RUNNING = 3

# 可配置范围（照 subagent_scheduler/meta.py 的 settings+env 范式）。
MIN_CONCURRENT_RUNNING = 1
MAX_CONCURRENT_RUNNING_LIMIT = 8

# --------------------------------------------------------------------------- #
# 团队空间 v1.3（docs/agent-product-review P08–P09）
# --------------------------------------------------------------------------- #
# 交流模式。空串 = 旧群（负责人路由 / 无负责人广播），升级不改旧行为。
MODES = ("mention", "moderator", "free")
# 默认话题 id：旧群的 main_session_id 即默认话题的公共流。
DEFAULT_TOPIC_ID = "main"
# 一轮讨论的建议预算（P09）：成员响应次数上限 / 转交深度上限。
DEFAULT_MAX_RESPONSES = 6
DEFAULT_MAX_HOP = 3


class Reject(Exception):
    """``mutate_team`` 的回调用它中止一次写入（不落盘，原样带回原因）。"""

    def __init__(self, reason: str, message: str = "", persist: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.message = message or reason
        # persist=True：虽然拒绝本次动作，但回调里的状态变更（如预算触顶 → 话题
        # 暂停）仍要落盘。
        self.persist = persist


def max_concurrent_running() -> int:
    """同团队同时在跑的成员 turn 上限（backlog P2-9）。

    优先级：env ``GINNO_TEAM_MAX_CONCURRENT``（测试用）> settings
    ``team.max_concurrent`` > 默认 3。**每次调用都读**，settings 写入即生效、
    无需重启（设计 §5.6 明文「settings 可调」，此前是硬常量）。
    """
    import os

    raw = os.environ.get("GINNO_TEAM_MAX_CONCURRENT")
    if raw and raw.strip():
        try:
            return _clamp_concurrent(int(raw.strip()))
        except ValueError:
            pass
    try:
        p = paths.settings_path()
        if p.exists():
            from .. import jsonx as _json

            settings = _json.loads(p.read_text() or "{}")
            val = ((settings.get("team") or {}) if isinstance(settings, dict) else {}).get(
                "max_concurrent"
            )
            if val is not None:
                return _clamp_concurrent(int(val))
    except (OSError, ValueError, TypeError):
        pass
    return MAX_CONCURRENT_RUNNING


def _clamp_concurrent(value: int) -> int:
    return max(MIN_CONCURRENT_RUNNING, min(MAX_CONCURRENT_RUNNING_LIMIT, int(value)))


def _write(team_id: str, data: dict) -> None:
    paths.teams_dir().mkdir(parents=True, exist_ok=True)
    p = paths.team_path(team_id)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)


def _read(team_id: str) -> dict | None:
    p = paths.team_path(team_id)
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8") or "{}")
        return data if isinstance(data, dict) and data.get("id") else None
    except (json.JSONDecodeError, OSError):
        return None


def list_teams(project_slug: str | None = None) -> list[dict]:
    """所有团队（可按 slug 过滤），按创建时间倒序。坏文件静默跳过。"""
    out: list[dict] = []
    try:
        for p in sorted(paths.teams_dir().glob("*.json")):
            if p.name.endswith(".tmp"):
                continue
            try:
                data = json.loads(p.read_text(encoding="utf-8") or "{}")
            except (json.JSONDecodeError, OSError):
                continue
            if not isinstance(data, dict) or not data.get("id"):
                continue
            if project_slug and data.get("project_slug") != project_slug:
                continue
            out.append(data)
    except OSError:
        return []
    out.sort(key=lambda t: t.get("created") or 0, reverse=True)
    return out


def get_team(team_id: str) -> dict | None:
    with _LOCK:
        return _read(team_id)


def unreadable_rosters() -> list[str]:
    """存在但**读不出**的团队编制文件名（不含 .tmp）。

    ``list_teams`` 对坏文件静默跳过（模块契约：读函数不抛），这对「列表展示」
    是对的，但对**孤儿清理**是致命的：清理逻辑把「读不出」当成「不存在」，
    于是坏 roster 团队的全部会话被当孤儿删掉（不可逆）。

    调用方（``api/teams.recover_teams``）在做任何删除前必须先问这里：
    非空即放弃本轮清理——宁可留下孤儿，不可误删数据。
    """
    bad: list[str] = []
    try:
        for p in sorted(paths.teams_dir().glob("*.json")):
            if p.name.endswith(".tmp"):
                continue
            try:
                data = json.loads(p.read_text(encoding="utf-8") or "{}")
            except (json.JSONDecodeError, OSError):
                bad.append(p.stem)
                continue
            # 结构不合法（非 dict / 无 id）同样视为读不出：list_teams 也会跳过它。
            if not isinstance(data, dict) or not data.get("id"):
                bad.append(p.stem)
    except OSError:
        # 目录都读不了 → 无法判断，保守视为「有不可读编制」。
        return ["<teams_dir unreadable>"]
    return bad


def create_team(
    name: str,
    project_slug: str,
    main_session_id: str,
    workspace: str = "",
    context_folders: list[str] | None = None,
    primary_folder: str | None = None,
    leader_instance_id: str = "",
) -> dict | None:
    """建团队。``main_session_id`` 是用户 @ 成员的协作空间（§5.1）。"""
    name = (name or "").strip()
    if not name or not main_session_id:
        return None
    team_id = f"t_{uuid.uuid4().hex[:8]}"
    now = time.time()
    # P2-3: a team without a shared workspace silently falls back to each
    # member's own dir, which is not collaboration. Default to a per-team
    # directory under the project (created up front so file tools work).
    if not (workspace or "").strip():
        ws_dir = paths.home() / "projects" / (project_slug or "default") / "teams" / team_id
        try:
            ws_dir.mkdir(parents=True, exist_ok=True)
            workspace = str(ws_dir)
        except OSError:
            workspace = ""
    data = {
        "id": team_id,
        "name": name,
        "project_slug": project_slug or "default",
        "main_session_id": main_session_id,
        "leader_instance_id": leader_instance_id or "",
        "members": [],
        "shared_workspace": {
            "workspace": workspace or "",
            "context_folders": list(context_folders or []),
            "primary_folder": primary_folder or None,
        },
        "created": now,
        "updated": now,
    }
    with _LOCK:
        try:
            _write(team_id, data)
        except OSError:
            return None
    return data


def update_team(team_id: str, patch: dict) -> dict | None:
    """浅合并顶层字段（``members`` 请用成员专用函数，别整表覆盖）。

    ``leader_instance_id`` 有校验（backlog P2-26）：只接受**编制里真实存在**的
    实例 id，或空串（清空，回落到 role 扫描）。此前可写任意值 → route.py 按它
    路由，把无 @ 消息投给不存在的幽灵成员。
    """
    with _LOCK:
        data = _read(team_id)
        if data is None:
            return None
        for k, v in (patch or {}).items():
            if v is None or k in ("id", "created"):
                continue
            if k in ("leader_instance_id", "moderator_instance_id"):
                lid = str(v or "")
                if lid and not any(
                    m.get("instance_id") == lid for m in (data.get("members") or [])
                ):
                    # 非法值直接忽略（不抛：调用方多为状态回流，不该因此失败）。
                    from ..server_shared import _log

                    _log.warning(
                        "team_%s_patch_rejected team=%s unknown_instance=%s",
                        k.removesuffix("_instance_id"), team_id, lid,
                    )
                    continue
            if k == "mode":
                mode = str(v or "")
                if mode and mode not in MODES:
                    continue
                data["mode"] = mode
                continue
            data[k] = v
        data["updated"] = time.time()
        try:
            _write(team_id, data)
        except OSError:
            return None
        return data


def mutate_team(team_id: str, fn):
    """锁内读改写一次编制（话题 / 投递台账 / 预算这类「检查+写入必须原子」的
    路径专用）。``fn(data)`` 返回任意结果；抛 :class:`Reject` 即放弃写入并
    返回 ``(None, exc)``。返回 ``(新编制, fn 结果)``。"""
    with _LOCK:
        data = _read(team_id)
        if data is None:
            return None, None
        try:
            out = fn(data)
        except Reject as exc:
            if not exc.persist:
                return data, exc
            data["updated"] = time.time()
            try:
                _write(team_id, data)
            except OSError:
                return None, exc
            return data, exc
        data["updated"] = time.time()
        try:
            _write(team_id, data)
        except OSError:
            return None, None
        return data, out


def topic_of_session(team: dict, session_id: str) -> dict | None:
    """某会话是哪个话题的公共流（话题主会话）。旧群 / 非话题会话返回 None。"""
    for tp in (team or {}).get("topics") or []:
        if tp.get("main_session_id") and tp.get("main_session_id") == session_id:
            return tp
    return None


def get_topic(team: dict, topic_id: str) -> dict | None:
    for tp in (team or {}).get("topics") or []:
        if tp.get("topic_id") == topic_id:
            return tp
    return None


def delete_team(team_id: str) -> bool:
    """删编制文件（成员 session 的 checkpoint 由调用方决定是否级联删）。"""
    with _LOCK:
        p = paths.team_path(team_id)
        try:
            if p.exists():
                os.unlink(p)
                return True
        except OSError:
            return False
        return False


# --------------------------------------------------------------------------- #
# 成员实例（AgentInstance）
# --------------------------------------------------------------------------- #

def add_member(
    team_id: str,
    agent_id: str,
    session_id: str,
    display_name: str = "",
    role: str = "member",
    machine: str = "local",
    duty: str = "",
    restrict_tools: list[str] | None = None,
    deny_tools: list[str] | None = None,
) -> dict | None:
    """加一个成员实例。同一 agent 可多次加入（各自独立实例，§3.1）。

    返回新成员条目；超过 ``MAX_MEMBERS`` 或团队不存在时返回 ``None``。
    """
    with _LOCK:
        data = _read(team_id)
        if data is None:
            return None
        members = data.get("members") or []
        if len(members) >= MAX_MEMBERS:
            return None
        now = time.time()
        member = {
            "instance_id": f"ai_{uuid.uuid4().hex[:8]}",
            "agent_id": agent_id,
            # 显示名与 instance_id 解耦（herdr `agent rename` 的等价物）：
            # 改名不动寻址键。缺省用 agent_id。
            "display_name": (display_name or "").strip() or agent_id,
            # 活跃会话（投递/状态都指向它）。成员可多会话（P2 产品重构
            # 2026-10-13）：session_ids 是全部历史/并行上下文，session_id 是
            # 当前活跃那条——换会话 = 换上下文，实例与记忆编制不动。
            "session_id": session_id,
            "session_ids": [session_id],
            "role": role if role in ("leader", "member") else "member",
            # P08：群昵称 = display_name；职责 = duty（仅展示 / 自由模式建议）。
            # P14：收紧项——restrict_tools 为空 = 不额外收紧；非空 = 与成员
            # 原 Agent 的工具上限**求交**（只会收紧，绝不放大）。
            "duty": (duty or "").strip(),
            "restrict_tools": sorted({str(x).strip() for x in (restrict_tools or []) if str(x).strip()}),
            "deny_tools": sorted({str(x).strip() for x in (deny_tools or []) if str(x).strip()}),
            # 语义态与展示信息严格分离（§3.4）：status 驱动逻辑，
            # status_detail 只渲染。初始 idle。
            "status": "idle",
            "status_detail": "",
            # 每客户端独立记 seen（§3.3）：done → idle 的判据。
            "seen": {},
            # 最近一次 turn 完成的时间戳（done 的判据，status.py 步骤 5）。
            # 0 = 从没跑完过 turn → 新成员读作 idle 而非「完成待查看」。
            "last_completed": 0.0,
            # 预留多机（§5.8）：本期恒 "local"。
            "machine": machine or "local",
            "last_active": now,
            "created": now,
        }
        members.append(member)
        data["members"] = members
        data["updated"] = now
        try:
            _write(team_id, data)
        except OSError:
            return None
        return member


def get_member(team_id: str, instance_id: str) -> dict | None:
    with _LOCK:
        data = _read(team_id)
        if data is None:
            return None
        for m in data.get("members") or []:
            if m.get("instance_id") == instance_id:
                return m
        return None


def patch_member(team_id: str, instance_id: str, patch: dict) -> dict | None:
    """改成员字段（status / status_detail / last_active / seen / display_name）。

    ``seen`` 传 dict 时按客户端键合并（不整表覆盖），其余字段直接赋值。
    ``agent_id`` / ``restrict_tools`` / ``deny_tools`` 不可经此改写（P08：群设置
    不复制模型、技能配置；收紧项只能走专用校验入口，见 api/teams）。
    """
    immutable = ("agent_id", "restrict_tools", "deny_tools", "duty")
    with _LOCK:
        data = _read(team_id)
        if data is None:
            return None
        target = None
        for m in data.get("members") or []:
            if m.get("instance_id") == instance_id:
                for k, v in (patch or {}).items():
                    if v is None or k in ("instance_id", "created") or k in immutable:
                        continue
                    if k == "seen" and isinstance(v, dict):
                        m["seen"] = {**(m.get("seen") or {}), **v}
                    else:
                        m[k] = v
                m["last_active"] = time.time()
                target = m
                break
        if target is None:
            return None
        data["updated"] = time.time()
        try:
            _write(team_id, data)
        except OSError:
            return None
        return target


def set_member_limits(team_id: str, instance_id: str, patch: dict) -> dict | None:
    """职责 / 收紧项专用写入口（api/teams 校验后调用）。agent_id 不可改。"""
    with _LOCK:
        data = _read(team_id)
        if data is None:
            return None
        target = None
        for m in data.get("members") or []:
            if m.get("instance_id") != instance_id:
                continue
            for k in ("duty", "restrict_tools", "deny_tools"):
                if k in (patch or {}):
                    m[k] = patch[k]
            target = m
            break
        if target is None:
            return None
        data["updated"] = time.time()
        try:
            _write(team_id, data)
        except OSError:
            return None
        return target


def member_add_session(team_id: str, instance_id: str, session_id: str) -> dict | None:
    """给成员加一条会话并设为活跃（新上下文，编制不动）。幂等去重。"""
    with _LOCK:
        data = _read(team_id)
        if data is None:
            return None
        for m in data.get("members") or []:
            if m.get("instance_id") != instance_id:
                continue
            ids = list(m.get("session_ids") or [])
            if m.get("session_id") and m["session_id"] not in ids:
                ids.insert(0, m["session_id"])  # 兼容 P1 只有 session_id 的存量
            if session_id not in ids:
                ids.append(session_id)
            m["session_ids"] = ids
            m["session_id"] = session_id
            m["last_active"] = time.time()
            data["updated"] = time.time()
            try:
                _write(team_id, data)
            except OSError:
                return None
            return m
        return None


def member_remove_session(team_id: str, instance_id: str, session_id: str) -> dict | None:
    """移除成员的一条会话。活跃被移除时切到最新剩余；一条不剩返回 None
    （调用方应顺势 remove_member——没有会话的成员实例没有存在意义）。"""
    with _LOCK:
        data = _read(team_id)
        if data is None:
            return None
        for m in data.get("members") or []:
            if m.get("instance_id") != instance_id:
                continue
            ids = [s for s in (m.get("session_ids") or []) if s != session_id]
            m["session_ids"] = ids
            if m.get("session_id") == session_id:
                m["session_id"] = ids[-1] if ids else ""
            m["last_active"] = time.time()
            data["updated"] = time.time()
            if not ids:
                # 必须真写盘（backlog P2-26）：此前这里直接 return None 而注释
                # 谎称「已写盘」，内存改动被丢弃 → 编制里仍留着已删的 session。
                # 调用方随后 remove_member 只是「通常」会收尾，不能依赖它。
                try:
                    _write(team_id, data)
                except OSError:
                    pass
                return None  # 调用方收尾 remove_member
            try:
                _write(team_id, data)
            except OSError:
                return None
            return m
        return None


def remove_member(team_id: str, instance_id: str) -> bool:
    """移除成员实例。**只删成员关系**（P08-01）：原 Agent、其个人历史、其他
    团队里的实例都不动；署名靠 ``departed`` 墓碑保留（instance_id 不复用）。"""
    with _LOCK:
        data = _read(team_id)
        if data is None:
            return False
        before = len(data.get("members") or [])
        gone = [m for m in (data.get("members") or []) if m.get("instance_id") == instance_id]
        data["members"] = [
            m for m in (data.get("members") or [])
            if m.get("instance_id") != instance_id
        ]
        if len(data["members"]) == before:
            return False
        departed = [d for d in (data.get("departed") or []) if d.get("instance_id") != instance_id]
        for m in gone:
            departed.append({
                "instance_id": m.get("instance_id"),
                "agent_id": m.get("agent_id"),
                "display_name": m.get("display_name"),
                "left_at": time.time(),
            })
        data["departed"] = departed
        if str(data.get("leader_instance_id") or "") == instance_id:
            data["leader_instance_id"] = ""
        if str(data.get("moderator_instance_id") or "") == instance_id:
            data["moderator_instance_id"] = ""
        data["updated"] = time.time()
        try:
            _write(team_id, data)
        except OSError:
            return False
        return True


def list_members(team_id: str) -> list[dict]:
    with _LOCK:
        data = _read(team_id)
        return list((data or {}).get("members") or [])


# --------------------------------------------------------------------------- #
# 反查：session → team / member
# --------------------------------------------------------------------------- #

def team_of_session(session_id: str) -> tuple[dict, dict | None] | None:
    """某 session 属于哪个团队。

    返回 ``(team, member_or_None)``：``member`` 为 None 表示这是主会话本身
    （``main_session_id`` 命中），否则是该成员的条目。找不到返回 None。

    投递分支（§5.2 步骤 2）与状态回流都靠它判断「这条消息该走 team 语义
    还是普通 @agent 语义」，所以必须能同时认主会话和成员会话。
    """
    if not session_id:
        return None
    for team in list_teams():
        if team.get("main_session_id") == session_id:
            return team, None
        # v1.3 话题：话题自己的公共流主会话也是「主会话」（member=None），
        # 路由 / 回帖 / 记忆按话题区分（topics.topic_of_session）。
        if topic_of_session(team, session_id) is not None:
            return team, None
        for m in team.get("members") or []:
            if session_id in (m.get("session_ids") or []) or m.get("session_id") == session_id:
                return team, m
    return None


def short_id(instance_id: str) -> str:
    """实例短 ID（P08-02：同身份多实例的候选与署名都要带昵称 + 短 ID）。"""
    return str(instance_id or "").removeprefix("ai_")[-4:]


def member_label(member: dict) -> str:
    """群内展示名：昵称 ·短ID（昵称缺省回落 agent_id）。"""
    name = str((member or {}).get("display_name") or (member or {}).get("agent_id") or "")
    return f"{name} ·{short_id(str((member or {}).get('instance_id') or ''))}"


def member_of_agent(team_id: str, agent_id: str) -> dict | None:
    """团队里某 agent 的**第一个**实例（@agent 只写 id 时的解析目标）。

    同一 agent 多实例时取最先加入的——用户 @dev 通常指「那个 dev」。要精确
    寻址第二个实例得用 instance_id（UI 的 @ 菜单列出全部实例，§5.1）。
    """
    for m in list_members(team_id):
        if m.get("agent_id") == agent_id:
            return m
    return None
