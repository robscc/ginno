"""会话订阅投影(topbar-unification.md §3;2026-12-04 起面板改纯订阅)。

右上角「订阅会话」面板的数据源。视野里的成员 = **订阅**(目标方
``subscribers`` 反查 + 订阅方 ``linked_auto`` 戳):

- **auto 派生**(运行时投影,不落新库;2026-11-19 用户决策:面板改纯订阅/
  意图语义——spawned/delegated 的 parent==me 扫描分支已移除):
  - watching/assigned —— 订阅派生 + 动作戳(见下);
  - assigned/watching —— 动作发生时在**发起方** meta 落 ``linked_auto``
    戳(assign 不在发送方留任何记录、subscribers 在目标方,反向派生需要
    跨项目全量扫,设计明确禁止);
- **手动挂载(``linked_user``)/隐藏(``linked_hidden``)已下线**(2026-12-04):
  挂载已经会触发对方回复提醒,与「回传进度」订阅是同一件事却没有回传方式
  与取消入口(本机 284 会话仅 1 处使用)。存量一次性迁移为 digest 订阅
  (worker_bus.watch.migrate_mounted_links)。
- **incoming**(谁在派我或订阅我):目标方视角 ``subscribers``(watch 现成)+
  ``in_links`` 戳(assign 时落)。

每行附 ``subscriptions: [{want, since}]``——回传方式独立于关系来源展示
(此前 rel 优先级让「派活」盖住订阅,面板看不出已订阅)。

所有写走 _IDX_LOCK 串行 + touch=False(视野变更不得 bump 侧栏排序)。
"""

from __future__ import annotations

import time

from . import paths
from .server_shared import _SESSIONS
from .session_relations import active, readonly, sync_readonly
from .session_meta import (
    _IDX_LOCK,
    _find_meta,
    _session_meta_list,
    _write_index,
)
from .worker_bus.registry import TERMINAL_PROJECTED, _mtype, project_status

# 戳/手动挂的容量上限——关联数是个位数量级,防的是异常循环写爆索引。
_LINK_CAP = 32

# rel 展示优先级:结构性关系 > 动作戳(存量索引里仍可能有 delegated/
# spawned 旧戳;mounted 仅为读旧数据保留)。订阅方式走独立字段 subscriptions,
# 不再参与优先级竞争。
_PRECEDENCE = {"mounted": 0, "delegated": 1, "spawned": 2, "assigned": 3, "watching": 4}


def _resolve_slug(session_id: str) -> str | None:
    """slug 解析:内存条目缺 project_slug(异常形态)不炸——退回磁盘扫描。"""
    s_mem = _SESSIONS.get(session_id)
    slug = (s_mem or {}).get("project_slug")
    if not slug:
        found = _find_meta(session_id)
        slug = found[1] if found else None
    return slug


def stamp_link(owner_id: str, other_id: str, rel: str, *, field: str = "linked_auto") -> bool:
    """在 ``owner_id`` 的 meta ``field`` 里追加 ``{id, rel, ts}`` 戳(幂等:
    同 id 同 rel 只刷 ts;同 id 不同 rel 按 _PRECEDENCE 留一个——展示层
    一行一 rel)。assign 回执成功后调(sender=linked_auto/assigned,
    target=in_links);watch 注册成功后调(subscriber=linked_auto/watching)。
    失败(会话不存在等)静默 False——戳是视野增强,不阻塞主流程。"""
    if not owner_id or not other_id or owner_id == other_id:
        return False
    slug = _resolve_slug(owner_id)
    if not slug:
        return False
    with _IDX_LOCK:
        items = _session_meta_list(slug)
        entry = next((m for m in items if m.get("id") == owner_id), None)
        if entry is None:
            return False
        if sync_readonly(entry):
            return False
        entry[field] = stamped(entry, other_id, rel, field)
        _write_index(slug, items)
        if owner_id in _SESSIONS:
            _SESSIONS[owner_id][field] = entry[field]
    return True


def unstamp_link(owner_id: str, other_id: str, rel: str, *, field: str = "linked_auto") -> bool:
    """去掉 ``owner_id`` 的 ``field`` 里指向 ``other_id`` 的 **同一个** ``rel`` 戳
    （同 id 的其他关系原样保留）。终态订阅一次性消耗后调用：订阅方只剩一个
    watching 戳时，面板会把它显示成「订阅已失效」让用户手动清理——订阅没了，
    戳也该一起走。失败静默 False（戳是视野增强，不阻塞回传）。"""
    if not owner_id or not other_id or owner_id == other_id:
        return False
    slug = _resolve_slug(owner_id)
    if not slug:
        return False
    with _IDX_LOCK:
        items = _session_meta_list(slug)
        entry = next((m for m in items if m.get("id") == owner_id), None)
        if entry is None or sync_readonly(entry):
            return False
        cur = entry.get(field) or []
        kept = [
            e for e in cur
            if not (isinstance(e, dict) and e.get("id") == other_id and e.get("rel") == rel)
        ]
        if kept == cur:
            return False
        entry[field] = kept
        _write_index(slug, items)
        if owner_id in _SESSIONS:
            _SESSIONS[owner_id][field] = kept
    return True


def stamped(entry: dict, other_id: str, rel: str, field: str = "linked_auto") -> list:
    now = int(time.time())
    cur = [e for e in (entry.get(field) or []) if isinstance(e, dict)]
    kept = [e for e in cur if e.get("id") != other_id]
    prev = next((e for e in cur if e.get("id") == other_id), None)
    if prev is not None and _PRECEDENCE.get(str(prev.get("rel")), 99) <= _PRECEDENCE.get(rel, 99):
        rel = str(prev.get("rel") or rel)  # 旧关系更强,保留
    kept.append({"id": other_id, "rel": rel, "ts": now})
    if len(kept) > _LINK_CAP:
        kept = kept[-_LINK_CAP:]
    return kept


def _subscription_modes(subs: list[dict] | None, subscriber_id: str) -> list[dict]:
    """subscriber_id 在目标 ``subscribers`` 里的登记(digest/terminal 可并存,
    面板一行展示多种回传方式)。旧安装的条目可能缺 want——按 digest 计
    (on_turn_settled_hook 只认显式 digest,但收尾提醒的去重按「有登记」判)。"""
    out: list[dict] = []
    for s in subs or []:
        if not (isinstance(s, dict) and s.get("session_id") == subscriber_id):
            continue
        out.append({
            "want": str(s.get("want") or "digest"),
            "since": int(s.get("since") or 0),
        })
    return out


def _member_row(tid: str, rel: str, tmeta: dict | None, subscriptions: list[dict]) -> dict:
    """成员行(live_status 用磁盘 meta 抢影;meta 缺失按 missing 仍给行——
    面板里可见可退订,而不是整行消失)。``subscriptions`` 是**行主与当前
    会话之间**的订阅登记:members 行 = 我订阅它;incoming 行 = 它订阅我。"""
    row: dict = {
        "id": tid,
        "title": tid[:8],
        "type": "unknown",
        "rel": rel,
        "subscriptions": subscriptions,
        "live_status": "missing",
        "updated": None,
        "terminal": True,
    }
    if tmeta is None:
        return row
    st = project_status(tid, tmeta)
    row.update({
        "title": str(tmeta.get("title") or tid[:8]),
        "type": _mtype(tmeta),
        "live_status": st,
        "updated": tmeta.get("updated"),
        "terminal": st in TERMINAL_PROJECTED,
    })
    return row


def linked_report(session_id: str) -> dict:
    with _IDX_LOCK:
        return _linked_report(session_id)


def _linked_report(session_id: str) -> dict:
    """``GET /api/sessions/{id}/linked`` 的投影主体。

    members = 订阅派生(subscribers 反查) + linked_auto 戳(assigned/watching);
    incoming = 我的 subscribers + in_links。每行带 subscriptions(回传方式)。
    排序:活着的(working/waiting)置顶,其余按 updated 倒序。磁盘是 meta
    字段的事实来源(_SESSIONS 副本可能不含新键)。"""
    # Resolve lazily and load each project at most once per report. A damaged
    # project must neither hide readable peers nor count as proof of absence.
    indexes = iter(paths.home().glob("projects/*/sessions/_index.json"))
    loaded: dict[str, list[dict]] = {}
    by_id: dict[str, tuple[dict, str]] = {}
    incomplete = False

    def lookup(sid: str) -> tuple[dict, str] | None:
        nonlocal incomplete
        if sid not in by_id:
            for p in indexes:
                slug = p.parent.parent.name
                try:
                    loaded[slug] = _session_meta_list(slug, strict=True)
                except (OSError, ValueError):
                    incomplete = True
                    continue
                for m in loaded[slug]:
                    if isinstance(m.get("id"), str):
                        by_id.setdefault(m["id"], (m, slug))
                if sid in by_id:
                    break
        return by_id.get(sid)

    found = lookup(session_id)
    if not found:
        return {"ok": False, "error": "index_unavailable" if incomplete else "unknown session"}
    meta, slug = found

    rels: dict[str, str] = {}
    metas = loaded[slug]
    # 1) 同项目订阅派生:谁的 subscribers 里有我(同一份索引,零额外 I/O)。
    #    历史 watch 没有订阅方戳(戳只在动作时落——2026-10-30 实机踩过:
    #    旧订阅的 members 空),这里兜底;新订阅已有戳,watching 优先级最
    #    低不覆盖既有 rel。跨项目历史订阅靠启动对账 backfill_linked_stamps。
    for m in metas:
        mid = str(m.get("id") or "")
        if not mid or mid == session_id:
            continue
        if _subscription_modes(m.get("subscribers"), session_id):
            rels.setdefault(mid, "watching")
    # 2) assigned/watching:动作戳
    for e in meta.get("linked_auto") or []:
        if isinstance(e, dict) and e.get("id"):
            tid = str(e["id"])
            if tid not in rels or _PRECEDENCE.get(str(e.get("rel")), 99) < _PRECEDENCE.get(rels[tid], 99):
                rels[tid] = str(e.get("rel") or "watching")
    # Keep legacy projections intact. Resolve each peer once for both directions.
    peers: dict[str, dict | None] = {}

    def peer(tid: str) -> dict | None:
        if tid not in peers:
            found = lookup(tid)
            peers[tid] = found[0] if found else None
        return peers[tid]

    rows: list[dict] = []
    for tid, rel in rels.items():
        if tid == session_id:
            continue
        tmeta = peer(tid)
        rows.append(_member_row(tid, rel, tmeta, _subscription_modes((tmeta or {}).get("subscribers"), session_id)))
    rows.sort(key=lambda r: (
        0 if r["live_status"] in ("working", "waiting") else 1,
        -(r.get("updated") or 0),
    ))

    # incoming:谁在订阅我 / 派我(方向由字段决定;同一行主可两种并存,
    # subscriptions 列出它订阅我的方式)。
    incoming: dict[str, dict] = {}
    for s in meta.get("subscribers") or []:
        if not (isinstance(s, dict) and s.get("session_id")):
            continue
        tid = str(s["session_id"])
        row = incoming.setdefault(tid, {"rel": "watching_me", "subscriptions": []})
        row["subscriptions"].append({
            "want": str(s.get("want") or "digest"),
            "since": int(s.get("since") or 0),
        })
    for e in meta.get("in_links") or []:
        if isinstance(e, dict) and e.get("id"):
            incoming.setdefault(str(e["id"]), {"rel": "assigned_me", "subscriptions": []})
    inc_rows: list[dict] = []
    for tid, info in incoming.items():
        if tid == session_id:
            continue
        inc_rows.append(_member_row(tid, info["rel"], peer(tid), info["subscriptions"]))
    inc_rows.sort(key=lambda r: -(r.get("updated") or 0))

    assigned_me = {e.get("id") for e in meta.get("in_links") or []
                   if isinstance(e, dict) and e.get("rel") == "assigned-by"}
    assigned = {e.get("id") for e in meta.get("linked_auto") or []
                if isinstance(e, dict) and e.get("rel") == "assigned"}
    relations = []
    for tid, tmeta in peers.items():
        outgoing = _subscription_modes((tmeta or {}).get("subscribers"), session_id)
        incoming_modes = incoming.get(tid, {}).get("subscriptions", [])
        row = _member_row(tid, "", tmeta, outgoing)
        del row["rel"]
        missing = tmeta is None
        # A stamp alone may outlive a one-shot terminal delivery. It can be
        # explicitly cleared, but is never reported as an active subscription.
        stale = rels.get(tid) == "watching" and not outgoing
        state = "available"
        if missing:
            state = "unavailable" if incomplete or active(tid) else "missing"
        owner_locked = readonly(meta) or readonly(_SESSIONS.get(session_id) or {})
        peer_meta = (tmeta or {}, _SESSIONS.get(tid) or {})
        locked = owner_locked or any(readonly(m) for m in peer_meta)
        row.update(
            watching=bool(outgoing), watching_me=bool(incoming_modes),
            assigned=tid in assigned, assigned_me=tid in assigned_me,
            incoming_subscriptions=incoming_modes,
            state=state, readonly=locked,
            stale_watch=stale,
        )
        if locked or state == "unavailable":
            row["actions"] = []
            if (not owner_locked and not missing and incoming_modes
                    and not any(sync_readonly(m) for m in peer_meta)):
                # Only revoke delivery from this session. The channel stays read-only.
                row["actions"] = ["watching_me"]
        elif missing:
            row["actions"] = ["orphan"]
        else:
            row["actions"] = [key for key in ("watching", "watching_me", "assigned", "assigned_me")
                              if row[key] or (key == "watching" and stale)]
            if not row["actions"]:
                continue  # legacy structural stamps are not editable relations
        relations.append(row)
    relations.sort(key=lambda r: (
        0 if r["live_status"] in ("working", "waiting") else 1, -(r.get("updated") or 0), r["id"],
    ))
    live = sum(1 for r in rows if r["live_status"] in ("working", "waiting"))
    return {
        "ok": True,
        "relations": relations,
        "members": rows,
        "incoming": inc_rows,
        "live": live,
    }


def backfill_linked_stamps() -> int:
    with _IDX_LOCK:
        return _backfill_linked_stamps()


def _backfill_linked_stamps() -> int:
    """启动对账:历史 watch 订阅只在目标方留 subscribers(戳是后来才加的,
    只在新动作落),订阅方 ``linked_auto`` 缺戳 → 投影 members 漏行。全局扫
    一遍索引把缺的补上(跨项目订阅也覆盖——linked_report 的 1b 兜底只看
    本项目)。幂等:只写缺戳的,收敛后每次启动零写入。返回补写数。"""
    all_metas: list[dict] = []
    by_id: dict[str, dict] = {}
    for p in paths.home().glob("projects/*/sessions/_index.json"):
        for m in _session_meta_list(p.parent.parent.name):
            all_metas.append(m)
            if m.get("id"):
                by_id[str(m["id"])] = m
    added = 0
    for m in all_metas:
        tid = str(m.get("id") or "")
        if not tid or sync_readonly(m):
            continue
        for s in m.get("subscribers") or []:
            if not (isinstance(s, dict) and s.get("session_id")):
                continue
            sub_id = str(s["session_id"])
            if sub_id == tid or sub_id not in by_id:
                continue
            cur = [e for e in (by_id[sub_id].get("linked_auto") or []) if isinstance(e, dict)]
            if any(str(e.get("id")) == tid for e in cur):
                continue  # 已有戳(任意 rel)——不重复写
            if stamp_link(sub_id, tid, "watching"):
                added += 1
    return added
