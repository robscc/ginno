"""Session metadata (per-project ``sessions/_index.json``) access helpers.

Shared by the sessions, usage, files and streaming modules — kept out of
server.py so api/ router modules can use them without importing the app
module (which would create an import cycle).
"""

from __future__ import annotations

import os
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

from ginno_runtime import jsonx as json

from . import paths, task_count_changes, session_env
from .server_shared import _SESSIONS

# 2026-10-05 事故:20 路并发委托各自「读-改-写」同一 _index.json,最后写的
# 抱着过期快照把其余条目全部踩掉(索引只剩 1 条、侧栏清空)。索引所有写
# 路径必须串行(进程内 threading 锁足够——调用方横跨事件循环与委托 bg
# 线程)+ 原子落盘(tmp+rename),读端永远只见完整文件。
_IDX_LOCK = threading.RLock()

_IndexVersion = tuple[int, int, int, int, int]


class _IndexSnapshot(NamedTuple):
    version: _IndexVersion
    rows: list[dict]
    by_id: dict[str, dict]
    nested_fields: tuple[tuple[int, str], ...]


_IDX_CACHE_LIMIT = 32
_IDX_CACHE: OrderedDict[Path, _IndexSnapshot] = OrderedDict()


def _index_version(stat: os.stat_result) -> _IndexVersion:
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _write_index(slug: str, items: list[dict], *, membership: bool = True) -> None:
    # Callers hold _IDX_LOCK across the full read-modify-write transaction.
    p = paths.session_index_path(slug).absolute()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(items, indent=2, ensure_ascii=False))
    os.replace(tmp, p)
    _IDX_CACHE.pop(p, None)
    if membership:
        task_count_changes.changed("sessions", p)


def _session_meta_rewrite_all(slug: str, metas: list[dict]) -> None:
    """整表替换(heal/迁移路径专用)——同样走锁,免得绕开串行约束。"""
    with _IDX_LOCK:
        _write_index(slug, metas)


def backfill_session_types() -> int:
    """一次性迁移:历史会话的 ``type`` 缺省(main 当时没有标注)补写
    ``"main"``。幂等——特殊类型行不动、已补写过的表零写入;返回补写数。
    启动时调用(server lifespan),收敛后每次启动都只是读一遍。"""
    total = 0
    for p in paths.home().glob("projects/*/sessions/_index.json"):
        slug = p.parent.parent.name
        metas = _session_meta_list(slug)
        changed = False
        for m in metas:
            if not str(m.get("type") or "").strip():
                m["type"] = "main"
                changed = True
                total += 1
        if changed:
            _session_meta_rewrite_all(slug, metas)
    return total


def _read_index(slug: str, *, strict: bool = False) -> _IndexSnapshot | list[dict]:
    """Return a shared snapshot or the original uncached fallback. Never mutate a snapshot."""
    p = paths.session_index_path(slug).absolute()
    with _IDX_LOCK:
        try:
            version = _index_version(p.stat())
            if strict and version[2] == 0:
                raise ValueError("empty session index")
            snapshot = _IDX_CACHE.pop(p, None)
            if snapshot is None or snapshot.version != version:
                # Bind the bytes to the opened inode. The path can be replaced
                # between stat and open, or the open file edited during read.
                with p.open("rb") as source:
                    version = _index_version(os.fstat(source.fileno()))
                    raw = source.read()
                    if not raw and strict:
                        raise ValueError("empty session index")
                    rows = json.loads(raw or b"[]")
                    if _index_version(os.fstat(source.fileno())) != version:
                        if strict:
                            raise ValueError("unstable session index")
                        return rows
                if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                    if strict:
                        raise ValueError("invalid session index")
                    return rows
                nested_fields = tuple(
                    (i, key)
                    for i, row in enumerate(rows)
                    for key, value in row.items()
                    if isinstance(value, (dict, list))
                )
                by_id = {}
                for row in rows:
                    if isinstance(sid := row.get("id"), str):
                        by_id.setdefault(sid, row)  # First matching row wins, as in the linear scan.
                snapshot = _IndexSnapshot(version, rows, by_id, nested_fields)
            _IDX_CACHE[p] = snapshot
            if len(_IDX_CACHE) > _IDX_CACHE_LIMIT:
                _IDX_CACHE.popitem(last=False)
        except (FileNotFoundError, NotADirectoryError, json.JSONDecodeError):
            _IDX_CACHE.pop(p, None)
            if strict:
                raise
            return []

    return snapshot


def _session_meta_list(slug: str, *, strict: bool = False) -> list[dict]:
    snapshot = _read_index(slug, strict=strict)
    if not isinstance(snapshot, _IndexSnapshot):
        return snapshot
    # The cache owns the snapshot. Callers can mutate their copy, including
    # nested subagent fields and link stamps. Skip scanning scalar row fields
    # on every hit by recording the nested fields at parse time.
    rows = [row.copy() for row in snapshot.rows]
    pending = [(rows[i], key) for i, key in snapshot.nested_fields]
    _copy_nested(pending)
    return rows


def _copy_nested(pending: list[tuple[dict | list, str | int]]) -> None:
    while pending:
        parent, key = pending.pop()
        child = parent[key].copy()
        parent[key] = child
        entries = child.items() if isinstance(child, dict) else enumerate(child)
        for field, value in entries:
            if isinstance(value, (dict, list)):
                pending.append((child, field))


def _session_meta_update_all(slug: str, update: Callable[[dict], dict]) -> None:
    """Apply per-session field updates to the latest index in one transaction."""
    with _IDX_LOCK:
        items = _session_meta_list(slug)
        changed = False
        for item in items:
            patch = update(item)
            if patch:
                item.update(patch)
                changed = True
        if changed:
            _write_index(slug, items)


def _session_meta_upsert(slug: str, entry: dict) -> None:
    with _IDX_LOCK:
        items = [m for m in _session_meta_list(slug) if m.get("id") != entry["id"]]
        items.insert(0, entry)
        _write_index(slug, items)


def _session_meta_patch(slug: str, session_id: str, patch: dict, *, touch: bool = True) -> dict | None:
    """``touch=False``：不 bump ``updated``——侧栏按 updated 排序，像「已读」
    这类读取型写入不得改变会话位置。"""
    with _IDX_LOCK:
        items = _session_meta_list(slug)
        target = None
        for m in items:
            if m.get("id") == session_id:
                m.update({k: v for k, v in patch.items() if v is not None})
                if touch:
                    m["updated"] = time.time()
                target = m
        if target is None:
            return None
        _write_index(slug, items, membership="id" in patch)
        return target


def _session_meta_remove(slug: str, session_id: str) -> bool:
    with _IDX_LOCK:
        items = _session_meta_list(slug)
        kept = [m for m in items if m.get("id") != session_id]
        if len(kept) == len(items):
            return False
        _write_index(slug, kept)
        from .session_relations import prune_deleted

        prune_deleted({session_id})
        return True


def _session_meta_children(slug: str, session_id: str) -> list[dict]:
    """Direct subagent children (``parent_session_id == session_id``) from the
    on-disk index — the source of truth for the parent links (subagent-design.md
    §4); the in-memory ``_SESSION_CHILDREN`` mirror is only a fast path."""
    return [
        m for m in _session_meta_list(slug) if m.get("parent_session_id") == session_id
    ]


def _session_meta_descendants(slug: str, session_id: str) -> list[dict]:
    """All subagent descendants, depth-first (parent/child links form a tree —
    the depth cap guarantees acyclicity)."""
    out: list[dict] = []

    def _walk(pid: str) -> None:
        for m in _session_meta_children(slug, pid):
            out.append(m)
            _walk(m["id"])

    _walk(session_id)
    return out


def subagent_depth_of(meta: dict | None) -> int:
    """Subagent depth encoded in a session meta: 0/1/2 for subagent sessions,
    -1 for a main conversation (no subagent fields)."""
    if not meta or meta.get("type") != "subagent":
        return -1
    try:
        return int(meta.get("depth"))
    except (TypeError, ValueError):
        return -1


def _find_meta(session_id: str) -> tuple[dict, str] | None:
    for slug_dir in paths.home().glob("projects/*/sessions/_index.json"):
        slug = slug_dir.parent.parent.name
        snapshot = _read_index(slug)
        if isinstance(snapshot, _IndexSnapshot):
            row = snapshot.by_id.get(session_id)
            if row is not None:
                result = row.copy()
                _copy_nested([(result, k) for k, v in row.items() if isinstance(v, (dict, list))])
                return result, slug
        else:
            # Unstable reads are never cached and belong to this caller alone.
            for m in snapshot:
                if m.get("id") == session_id:
                    return m, slug
    return None


def is_readonly_sync_copy(meta: dict) -> bool:
    """跨设备同步来的只读副本（执行权在另一台设备）。判定只有这一处实现
    （session_sync.authority）；这里包一层，避免投影函数依赖同步包的导入时机。"""
    from .session_sync.authority import is_readonly_meta

    return is_readonly_meta(meta)


def public_session_meta(meta: dict) -> dict:
    """Project a session to a client or hook payload without private values."""
    from .mcp.session import public_meta as public_mcp_meta

    from .exec_access import MOUNT_KEY

    visible = public_mcp_meta(meta)
    if "reasoning_mode" not in visible:
        visible = {**visible, "reasoning_mode": "standard"}
    if MOUNT_KEY in visible:
        visible = {key: value for key, value in visible.items() if key != MOUNT_KEY}
    # Derived from the RAW meta: the whitelist above drops sync_import, but the
    # page needs to know that this is a read-only copy of a session on another
    # device (enforcement is server-side; this only lets the UI explain it).
    if is_readonly_sync_copy(meta):
        visible = {**visible, "sync_readonly": True}
    if session_env.META_KEY not in visible:
        return visible
    visible = visible.copy()
    values = session_env.allowed_env(visible.pop(session_env.META_KEY))
    if values:
        visible[session_env.NAMES_KEY] = sorted(values)
    return visible


def load_session_env(slug: str, session_id: str) -> dict[str, str]:
    """Read the turn's private environment, or the legacy session snapshot."""
    if (overlay := session_env.current_turn_env(session_id)) is not None:
        return overlay
    for meta in _session_meta_list(slug):
        if meta.get("id") == session_id:
            return session_env.allowed_env(meta.get(session_env.META_KEY))
    return {}


def replace_session_env(session_id: str, values: dict[str, str]) -> list[str] | None:
    """Persist a validated environment snapshot, returning changed key names."""
    with _IDX_LOCK:
        found = _find_meta(session_id)
        if found is None:
            return None
        meta, slug = found
        saved = session_env.allowed_env(meta.get(session_env.META_KEY))
        updated = sorted(key for key in saved.keys() | values.keys() if saved.get(key) != values.get(key))
        if updated:
            if _session_meta_patch(slug, session_id, {session_env.META_KEY: values}, touch=False) is None:
                return None
            live = _SESSIONS.get(session_id)
            if live is not None:
                if values:
                    live[session_env.NAMES_KEY] = sorted(values)
                else:
                    live.pop(session_env.NAMES_KEY, None)
        return updated


def _resolve_session_meta(session_id: str) -> dict | None:
    """Find a session's meta (with project_slug/workspace) in memory or on disk."""
    s = _SESSIONS.get(session_id)
    if s:
        # 内存条目 → meta 形状投影（2026-11-21 修复模型 chip 显示）：
        # 条目带着 model 对象（ChatOpenAI dump）、graph、以及内部键名
        # model_provider/model_name/session_id——原样返回让 GET/PATCH
        # 出口的 model 变成对象、provider 缺失、id 缺失，与磁盘分支
        # （provider/model/id 字符串）形状漂移。前端 store merge 后
        # ModelChipMenu 的 label = session.model（对象）→ 活跃会话
        # （含 running subagent）点开/换绑 agent 后模型名渲染异常。
        # 这里统一投影成磁盘 meta 的键形状；调用方均为「读 meta 字段」
        # 型（无人依赖条目里的 model/graph 对象——对象一律走 _SESSIONS）。
        out = {k: v for k, v in s.items() if k not in ("model", "graph", "code_mode_initial")}
        if "code_mode_initial" in s:
            out["code_mode_enabled"] = s["code_mode_initial"]
        out.setdefault("id", session_id)
        out.setdefault("provider", s.get("model_provider"))
        out.setdefault("model", s.get("model_name"))
        return out
    for slug_dir in paths.home().glob("projects/*/sessions/_index.json"):
        slug = slug_dir.parent.parent.name
        for m in _session_meta_list(slug):
            if m.get("id") == session_id:
                return m
    return None


def resolve_session_model(
    session_id: str, session: dict | None = None
) -> tuple[str, str]:
    """The (provider_config_id, model_name) a session's usage should be
    attributed to — the ONE resolution chain every context-window consumer
    must use (seed + WS frame + usage log rows).

    In-memory session registry first (``model_provider`` / ``model_name``,
    resolved at create/rebuild time), then the on-disk session meta
    (``provider`` / ``model``) for sessions the registry no longer holds
    (sidecar restarted, session not yet touched). Before this helper the WS
    frame read the registry only, so a restarted sidecar attributed live
    calls to provider="" → the ring fell back to a 200k window while the
    GET seed resolved the real one from disk — same session, two windows,
    occupancy jumping between them (2026-11-07). Never raises; ("", "")
    only when neither source knows the session.
    """
    s = session if session is not None else _SESSIONS.get(session_id)
    provider = (s or {}).get("model_provider") or ""
    model = (s or {}).get("model_name") or ""
    if not provider or not model:
        try:
            found = _find_meta(session_id)
        except Exception:  # noqa: BLE001 — 显示辅助，解析失败即空
            found = None
        if found:
            provider = provider or found[0].get("provider") or ""
            model = model or found[0].get("model") or ""
    return provider, model



def _session_meta_set_tags(
    slug: str,
    session_id: str,
    icon: str | None,
    labels: list[str],
    *,
    touch: bool = False,
) -> dict | None:
    """Session label/icon（session-label-icon-design.md §1）——两字段全量覆盖。

    meta 存储键用 ``tag_icon``：meta 的 ``icon`` 键自创建起就是 agent 图标
    快照（usage 展示 / 会话重建等消费方），不能被用户打标覆盖；API/list 面
    统一透出为 ``label_icon``。``labels`` 直接存字符串数组（≤3、单个 ≤20
    字符的校验在 api/sessions.py 端点做）。写路径与 _session_meta_patch 同
    通道（_IDX_LOCK 串行 + 原子落盘）；``touch=False``：打标是纯视觉操作，
    不得改变侧栏排序。
    """
    with _IDX_LOCK:
        items = _session_meta_list(slug)
        for m in items:
            if m.get("id") == session_id:
                if icon is None:
                    m.pop("tag_icon", None)  # null = 清除（键整个移除）
                else:
                    m["tag_icon"] = icon
                m["labels"] = list(labels)
                if touch:
                    m["updated"] = time.time()
                _write_index(slug, items, membership=False)
                return m
        return None


def _tags_fields(meta: dict) -> dict:
    """List/get 响应统一装饰：老会话缺字段时透出 null/[]（前端免判空）。"""
    return {"label_icon": meta.get("tag_icon"), "labels": meta.get("labels") or []}


def _session_slug(session_id: str) -> str | None:
    s = _SESSIONS.get(session_id)
    if s:
        return s["project_slug"]
    found = _find_meta(session_id)
    return found[1] if found else None


def session_is_scheduled(session_id: str) -> bool:
    """该会话是否来自定时任务执行（影子会话 ``type="scheduled"``）。

    定时任务是 headless 的一次性会话：不加载 Claude Mods（插件 hooks /
    mods 总线）——它们面向交互用户，且 plugin hooks 的 grants 默认 ask，
    危险命令会在每次任务执行时弹「Mods 授权拦截」toast（2026-10-28）。
    内存表优先（运行中的会话必然在），落盘 meta 兜底；任何异常都按
    「不是定时会话」处理，绝不影响主流程。"""
    try:
        s = _SESSIONS.get(session_id)
        if s is not None:
            return s.get("type") == "scheduled"
        m = _resolve_session_meta(session_id)
        return bool(m) and m.get("type") == "scheduled"
    except Exception:  # noqa: BLE001 — 判定失败按普通会话处理
        return False


def mark_channel_meta(meta: dict, channel: str) -> bool:
    """给渠道会话补 ``type="channel"`` + ``channel`` 标记（幂等）。

    channels.ensure_channel_session（新会话落标 / 旧会话补标）与 adapter
    启动迁移调用。``meta`` 可以是内存条目（主键 session_id）也可以是磁盘
    索引条目（主键 id）——统一解析 id 后走 _session_meta_patch 串行落盘
    （磁盘索引是前端列表的事实来源），内存条目同步补键。touch=False：
    补标记不得把会话顶到侧栏顶端。返回是否实际补写（重入为 False）。"""
    sid = str(meta.get("id") or meta.get("session_id") or "")
    if not sid:
        return False
    if meta.get("type") == "channel" and meta.get("channel") == channel:
        return False
    slug = meta.get("project_slug") or _session_slug(sid) or "default"
    _session_meta_patch(slug, sid, {"type": "channel", "channel": channel}, touch=False)
    meta["type"] = "channel"
    meta["channel"] = channel
    return True
