"""Instincts 存储（P12：按智能体隔离，agent-product-review 技术方案 §8.1）。

布局（每个智能体一个根，互不可见）::

    agents/<agent_id>/instincts/
        observations.jsonl        观察流（本分区独享）
        observer-state.json       分析位点（本分区独享）
        rules/<status>/<id>.yaml  规则，一文件一条
        drafts/skills/<name>/     演化出的专属技能草稿（审核后才启用）
        tombstones/<id>.json      硬删墓碑，禁止旧导入/旧草稿复活
        quarantine/               解析不明的旧条目（只读展示）

读取一律「所属根 + ID」精确寻址，不做跨目录兜底；跨人 ID 等同不存在。
旧的全局库（``instincts/global``、``instincts/projects``、根 observations）由
``legacy.py`` 盘点停用（启动默认不移动；显式确认才隔离），不再被任何读写路径触达；
找回走管理页「待认领」按条预览 → 指定唯一目标。审核通过的技能草稿安装到
``agents/<id>/skills/<name>/SKILL.md``（智能体专属技能层）。
"""

from __future__ import annotations

import json
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from .. import paths
from .types import Instinct, meets_confidence

_STATUS_DIRS = ("active", "pending", "pruned", "evolved", "conflict")

_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

# 每个智能体一把进程内写锁（锁按 agent_id 分区，键有界：只按已存在的 agent 建键）。
_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()


class InstinctOwnerError(ValueError):
    """agent_id 缺失或非法——没有所有者的本能不允许落盘。"""


def check_agent_id(agent_id: str) -> str:
    """校验 agent_id 形态（防路径穿越）；空/非法抛 InstinctOwnerError。"""
    aid = str(agent_id or "").strip()
    if not _AGENT_ID_RE.match(aid) or ".." in aid:
        raise InstinctOwnerError("instinct owner agent_id is missing or invalid")
    return aid


def lock_for(agent_id: str) -> threading.RLock:
    with _LOCKS_GUARD:
        lk = _LOCKS.get(agent_id)
        if lk is None:
            lk = _LOCKS[agent_id] = threading.RLock()
        return lk


def agent_instincts_root(agent_id: str) -> Path:
    """``agents/<agent_id>/instincts``（不保证存在）。"""
    return paths.agents_dir() / check_agent_id(agent_id) / "instincts"


def instincts_dir_for(agent_id: str, status: str = "active") -> Path:
    """``agents/<agent_id>/instincts/rules/<status>/``。"""
    if status not in _STATUS_DIRS:
        raise ValueError(f"unknown status: {status}")
    return agent_instincts_root(agent_id) / "rules" / status


def observations_path(agent_id: str) -> Path:
    return agent_instincts_root(agent_id) / "observations.jsonl"


def drafts_root(agent_id: str) -> Path:
    return agent_instincts_root(agent_id) / "drafts"


def _tombstone_path(agent_id: str, id_: str) -> Path:
    return agent_instincts_root(agent_id) / "tombstones" / f"{_safe_id(id_)}.json"


def _safe_id(id_: str) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", str(id_ or "")).strip(".-")[:64]
    if not s:
        raise ValueError("instinct id must contain alphanumerics")
    return s


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _dump(inst: Instinct) -> str:
    d = inst.to_yaml_dict()
    return yaml.safe_dump(d, allow_unicode=True, sort_keys=False)


def _load(path: Path) -> Instinct:
    d = yaml.safe_load(path.read_text() or "{}")
    return Instinct.from_yaml_dict(d or {})


def new_revision() -> int:
    return int(datetime.now(timezone.utc).timestamp() * 1000) % 10**10


def save_instinct(inst: Instinct) -> Instinct:
    """新建或更新（更新时目录随 status 变化迁移；pruned 软删同机制）。

    所有者取 ``inst.agent_id``；条目 ID 在本所有者根下唯一。更新时
    revision+1（新建取毫秒时间戳），硬删墓碑阻止旧 ID 复活。
    """
    aid = check_agent_id(inst.agent_id)
    inst.id = _safe_id(inst.id)
    with lock_for(aid):
        old = get_instinct(aid, inst.id)
        if old is None and _tombstone_path(aid, inst.id).exists():
            raise InstinctOwnerError(f"instinct '{inst.id}' was permanently deleted")
        inst.updated = _now()
        if old is not None:
            inst.created = old.created
            inst.revision = int(old.revision or 1) + 1
            if not inst.evidence_refs:
                inst.evidence_refs = list(old.evidence_refs or [])
        else:
            inst.created = inst.created or inst.updated
            inst.revision = inst.revision if inst.revision > 1 else new_revision()
        target_dir = instincts_dir_for(aid, inst.status)
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / f"{inst.id}.yaml"
        tmp = target.with_suffix(".yaml.tmp")
        tmp.write_text(_dump(inst), encoding="utf-8")
        # 先落新状态目录、再删旧目录：list_instincts / get_instincts 不持锁，软删
        # （active → pruned）若先删后写，并发读者会看到条目瞬时「不存在」（2026-12-19
        # P12-03 打包实测：UI 停用后轮询列表短暂为空）。两份并存的一瞬按 _STATUS_DIRS
        # 顺序取到旧状态，仍优于凭空消失。
        tmp.replace(target)
        for st in _STATUS_DIRS:
            if st == inst.status:
                continue
            old_file = instincts_dir_for(aid, st) / f"{inst.id}.yaml"
            if old_file.exists():
                old_file.unlink()
    return inst


def delete_instinct(agent_id: str, id_: str, hard: bool = False) -> bool:
    """默认软删（移 pruned/）；hard=True 物理删除并写墓碑。"""
    aid = check_agent_id(agent_id)
    with lock_for(aid):
        for st in _STATUS_DIRS:
            p = instincts_dir_for(aid, st) / f"{_safe_id(id_)}.yaml"
            if not p.exists():
                continue
            if not hard:
                inst = _load(p)
                inst.status = "pruned"
                save_instinct(inst)
            else:
                p.unlink()
                tomb = _tombstone_path(aid, id_)
                tomb.parent.mkdir(parents=True, exist_ok=True)
                tomb.write_text(
                    json.dumps({"id": id_, "deleted_at": _now()}, ensure_ascii=False),
                    encoding="utf-8",
                )
            return True
    return False


def get_instinct(agent_id: str, id_: str) -> Instinct | None:
    """按所属根 + ID 精确寻址；不存在（含跨人 ID）返回 None。"""
    aid = check_agent_id(agent_id)
    for st in _STATUS_DIRS:
        p = instincts_dir_for(aid, st) / f"{_safe_id(id_)}.yaml"
        if p.exists():
            inst = _load(p)
            inst.agent_id = aid  # 所有者以目录为准，不信正文自报
            return inst
    return None


def list_instincts(
    agent_id: str,
    *,
    status: str | None = None,
    project_slug: str | None = None,
    domain: str | None = None,
    min_confidence: float | None = None,
) -> list[Instinct]:
    """列出某智能体的条目（管理页/API 用）。没有 agent_id 就没有列表——不做全库扫描。"""
    aid = check_agent_id(agent_id)
    out: list[Instinct] = []
    for st in _STATUS_DIRS:
        if status and st != status:
            continue
        d = instincts_dir_for(aid, st)
        if not d.exists():
            continue
        for f in sorted(d.glob("*.yaml")):
            try:
                inst = _load(f)
            except Exception:
                continue
            inst.agent_id = aid
            if project_slug and inst.project_slug != project_slug:
                continue
            if domain and inst.domain != domain:
                continue
            if not meets_confidence(inst, min_confidence):
                continue
            out.append(inst)
    out.sort(key=lambda i: (-_sort_confidence(i), i.id))
    return out


def _sort_confidence(inst: Instinct) -> float:
    """列表排序分数：无分数的人工规则排最前（人的明确要求，不参与分数排序）。"""
    if inst.confidence is not None:
        return inst.confidence
    return 1.0 if inst.source == "manual" else 0.0


def iter_agent_ids_with_instincts() -> list[str]:
    """有本能根目录的智能体 ID（衰减治理等分区批处理用）。"""
    root = paths.agents_dir()
    if not root.exists():
        return []
    return sorted(p.parent.name for p in root.glob("*/instincts") if p.is_dir())


# ── 冲突检测（§6「矛盾→conflict」冻结）────────────────────────────────
# 确定性（零 LLM）：同一智能体内 scope+project+domain 的 active 条目中，
# trigger 归一化后 token 集重叠 ≥0.6 且 behavior 一方强肯定、一方强否定 → 冲突。
# 只在本人分区内找冲突；别人的规则对本人不可见，也就不可能「冲突」。

_POS = ("always", "use ", "prefer", "要 ", "应该", "务必", "直接用", "prefer")
_NEG = ("never", "avoid", "don't", "do not", "不要", "禁止", "避免", "别用", "stop using")


def _norm_tokens(text: str) -> set[str]:
    return set(w for w in re.split(r"[^\w\u4e00-\u9fff]+", text.lower()) if len(w) > 1)


def _polarity(behavior: str) -> int:
    """1=肯定式（做什么）、-1=否定式（别做什么）、0=不明。"""
    b = behavior.lower()
    if any(k in b for k in _NEG):
        return -1
    if any(k in b for k in _POS):
        return 1
    return 0


def find_conflicts(agent_id: str, project_slug: str = "") -> list[dict[str, Any]]:
    """扫描本人的 active 条目返回冲突对 [{a, b, trigger_overlap}]；不落盘。"""
    items = [
        i for i in list_instincts(agent_id, status="active")
        if not project_slug or i.project_slug == project_slug
    ]
    out: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, str]] = set()
    for x in range(len(items)):
        for y in range(x + 1, len(items)):
            a, b = items[x], items[y]
            if (a.scope, a.project_slug, a.domain) != (b.scope, b.project_slug, b.domain):
                continue
            ta, tb = _norm_tokens(a.trigger), _norm_tokens(b.trigger)
            if not ta or not tb:
                continue
            overlap = len(ta & tb) / min(len(ta), len(tb))
            if overlap < 0.6:
                continue
            if _polarity(a.behavior) * _polarity(b.behavior) < 0:
                key = tuple(sorted((a.id, b.id)))
                if key in seen_pairs:
                    continue
                seen_pairs.add(key)
                out.append({"a": a.id, "b": b.id, "trigger_overlap": round(overlap, 2)})
    return out


def _set_status(agent_id: str, id_: str, status: str) -> bool:
    with lock_for(agent_id):
        inst = get_instinct(agent_id, id_)
        if inst is None:
            return False
        inst.status = status
        save_instinct(inst)
        return True


def mark_conflict(agent_id: str, ids: list[str]) -> int:
    """把给定 id 的 active 条目置 conflict（返回成功数）。只认本人 active 条目。"""
    aid = check_agent_id(agent_id)
    active = {i.id for i in list_instincts(aid, status="active")}
    n = 0
    for id_ in ids:
        if id_ in active and _set_status(aid, id_, "conflict"):
            n += 1
    return n


def resolve_conflict(agent_id: str, keep_id: str, drop_id: str) -> bool:
    """用户裁决冲突对：keep 回 active、drop 置 pruned。任一跨人 ID 即失败。"""
    aid = check_agent_id(agent_id)
    keep = get_instinct(aid, keep_id)
    drop = get_instinct(aid, drop_id)
    if keep is None or drop is None:
        return False
    ok = _set_status(aid, keep_id, "active")
    return _set_status(aid, drop_id, "pruned") and ok
