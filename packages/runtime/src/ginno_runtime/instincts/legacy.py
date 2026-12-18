"""旧全局本能库的停用、隔离与待认领（P12 §8.1 第 4 点 / 验收 P12-07）。

P12 之前规则按 ``instincts/global``、``instincts/projects/<slug>`` 存放，观察流
与分析位点在 ``instincts`` 根下——没有所有者信息。改造后所有读写都按
``agents/<agent_id>/instincts`` 寻址，旧目录不再被任何读写路径触达（零注入是
由「没有读路径」保证的，不依赖文件搬没搬）。

升级处置（幂等，可重复执行）：

1. **盘点 + 逻辑停用（启动默认）**：``disable_legacy_store`` 只读统计并写台账
   ``legacy-quarantine/ledger.json``（state=disabled），**不移动任何原始数据**——
   主审意见：未经确认不改写用户磁盘上的旧库。
2. **物理隔离（显式确认才做）**：``freeze_legacy_store`` 把旧规则目录、观察流、
   位点整目录**重命名**进 ``instincts/legacy-quarantine/<batch>/``（同卷 rename，
   不复制、不删除），回滚 = 改名回去。已隔离过的目录（上一版升级搬走的）照常
   被盘点和认领——条目引用 ``ref`` 与所在批次无关。
3. **中断兼容**：台账逐条落盘；盘点与待认领列表以**目录实际内容**为准，台账只是
   附加信息，所以搬到一半崩溃也不会丢条目或重复计数。
4. **不自动迁移**：旧会话的当前身份不能证明历史归属（启动维护 DATA-03 还会把
   无主会话回填成第一个智能体），所以旧规则一律「待认领、零注入」。要找回某条
   规则，走认领：按条预览 → 指定唯一目标 → 落到目标人的 **pending**（仍不注入）
   → 用户在生效区审核采纳后才注入。

归属可信度（``trust``，只是给认领人的提示，不是自动迁移依据）：

- ``trusted``：全部证据引用都能在会话索引里找到，且指向同一个现存智能体 →
  只允许认领给这个智能体（``suggested_agent_id``）；
- ``mixed``：证据指向多个智能体，或部分会话已不存在 → 归属存疑，需人工指定；
- ``unknown``：没有任何带会话的证据 → 不按「当前会话/默认人」猜归属。

旧观察流（``observations.jsonl``）没有可信证据，**永不迁移**，只计数。
"""

from __future__ import annotations

import json
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..atomic_json import write_json
from .types import DOMAINS

LEGACY_VERSION = 1
QUARANTINE_DIR = "legacy-quarantine"
_LEDGER = "ledger.json"

# 旧库的顶层条目（相对 ~/.ginno/instincts）。
_LEGACY_ITEMS = ("global", "projects", "observations.jsonl", "observer-state.json")
_RULE_TOPS = ("global", "projects")

# 条目引用 = 相对旧库根的路径（与批次无关），只允许旧库出现过的形态。
_REF_RE = re.compile(
    r"^(?:global|projects/[A-Za-z0-9][A-Za-z0-9._-]{0,63})"
    r"/(?:active|pending|pruned|evolved|conflict)/[A-Za-z0-9][A-Za-z0-9._-]{0,63}\.yaml$"
)

_LOCK = threading.RLock()


class LegacyClaimError(Exception):
    """认领被拒。``code`` 给 API 层映射状态码。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _instincts_home() -> Path:
    from ..paths import home

    return home() / "instincts"


def _quarantine_root() -> Path:
    return _instincts_home() / QUARANTINE_DIR


def _batch_dirs() -> list[Path]:
    q = _quarantine_root()
    if not q.is_dir():
        return []
    return sorted((p for p in q.iterdir() if p.is_dir()), reverse=True)


def _locations() -> list[tuple[Path, str]]:
    """承载旧条目的根：(instincts 根, 原位) + 每个隔离批次。原位优先。"""
    locs: list[tuple[Path, str]] = [(_instincts_home(), "in-place")]
    for b in _batch_dirs():
        locs.append((b, "quarantined"))
    return locs


def _count_lines(p: Path) -> int:
    if not p.is_file():
        return 0
    try:
        return sum(1 for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip())
    except OSError:
        return 0


def _rule_files() -> list[tuple[str, Path]]:
    """全部旧规则文件 [(ref, path)]；同一 ref 只取最先出现的那个位置。"""
    seen: dict[str, Path] = {}
    for root, _ in _locations():
        for top in _RULE_TOPS:
            base = root / top
            if not base.is_dir():
                continue
            for p in sorted(base.rglob("*.yaml")):
                if not p.is_file():
                    continue
                try:
                    rel = p.relative_to(root).as_posix()
                except ValueError:
                    continue
                if _REF_RE.match(rel):
                    seen.setdefault(rel, p)
    return sorted(seen.items())


def _observation_count() -> int:
    n = 0
    for root, _ in _locations():
        n += _count_lines(root / "observations.jsonl")
    return n


def _load_ledger() -> dict[str, Any]:
    p = _quarantine_root() / _LEDGER
    try:
        doc = json.loads(p.read_text(encoding="utf-8") or "null")
    except (OSError, ValueError):
        doc = {}
    if not isinstance(doc, dict):
        doc = {}
    doc.setdefault("claims", {})
    doc.setdefault("batches", [])
    return doc


def _save_ledger(doc: dict[str, Any]) -> None:
    root = _quarantine_root()
    root.mkdir(parents=True, exist_ok=True)
    write_json(root / _LEDGER, doc)


def ledger() -> dict[str, Any] | None:
    """台账全文（None = 从未处置过）。"""
    with _LOCK:
        if not (_quarantine_root() / _LEDGER).is_file():
            return None
        return _load_ledger()


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


# ── 盘点 ─────────────────────────────────────────────────────────────────


def inventory() -> dict[str, Any]:
    """只读盘点（数字，不含正文）。原位与已隔离的条目都算，冻结前后不丢计数。"""
    with _LOCK:
        files = _rule_files()
        doc = _load_ledger()
        claims = doc.get("claims") or {}
        claimed = {r for r, c in claims.items() if c.get("state") == "done"}
        in_place = any(
            (_instincts_home() / item).exists() for item in _LEGACY_ITEMS
        )
        return {
            "version": LEGACY_VERSION,
            "rules": len(files),
            "pending": sum(1 for r, _ in files if r not in claimed),
            "claimed": sum(1 for r, _ in files if r in claimed),
            "unresolvable": sum(1 for r in claims if r not in dict(files)),
            "observations": _observation_count(),
            "frozen": doc.get("state") == "frozen",
            "disabled": bool(doc.get("state")),
            "in_place": in_place,
            "present": bool(files) or in_place or bool(doc.get("batches")),
        }


# ── 启动：只盘点 + 逻辑停用 ─────────────────────────────────────────────


def _reconcile_batches(doc: dict[str, Any]) -> bool:
    """把磁盘上存在但台账没记的隔离批次补记（上次冻结写到一半中断）。"""
    known = {str(b.get("batch")) for b in doc.get("batches") or []}
    changed = False
    for b in _batch_dirs():
        if b.name in known:
            continue
        entries = [
            {"source": item, "target": f"{QUARANTINE_DIR}/{b.name}/{item}",
             "version": LEGACY_VERSION, "state": "quarantined"}
            for item in _LEGACY_ITEMS if (b / item).exists()
        ]
        doc.setdefault("batches", []).append({
            "version": LEGACY_VERSION, "batch": b.name, "at": None,
            "entries": entries, "migrated": 0, "state": "recovered",
            "note": "ledger entry written after the fact (interrupted freeze)",
        })
        changed = True
    return changed


def disable_legacy_store() -> dict[str, Any] | None:
    """启动维护调用：盘点 + 在台账里标「已逻辑停用」，**不动任何文件**。

    幂等；没有旧库也没台账时返回 None。零注入不依赖本函数（没有读路径触达
    旧目录），它只为管理页提供可信的「有 N 条待认领」计数。
    """
    with _LOCK:
        doc = _load_ledger()
        items = [item for item in _LEGACY_ITEMS if (_instincts_home() / item).exists()]
        if not items and not _batch_dirs() and not (_quarantine_root() / _LEDGER).is_file():
            return None
        changed = _reconcile_batches(doc)
        if items:
            # 仍停在原位：登记为 in-place（未移动）。已 frozen 的台账不降级。
            entries = {e.get("source"): e for e in doc.get("entries") or []}
            for item in items:
                if item not in entries:
                    entries[item] = {"source": item, "target": "", "version": LEGACY_VERSION,
                                     "state": "in-place"}
                    changed = True
            if doc.get("state") != "frozen":
                changed = changed or doc.get("state") != "disabled"
                doc.update({
                    "version": LEGACY_VERSION, "state": "disabled",
                    "at": doc.get("at") or _now(),
                    "entries": list(entries.values()), "migrated": doc.get("migrated", 0),
                })
        if changed or not (_quarantine_root() / _LEDGER).exists():
            _save_ledger(doc)
        return doc if (_quarantine_root() / _LEDGER).is_file() else None


# ── 显式物理隔离 ─────────────────────────────────────────────────────────


def freeze_legacy_store(*, confirm: bool = False) -> dict[str, Any]:
    """把仍在原位的旧库整目录移入隔离区（**需调用方确认**）。

    返回最新批次记录；无事可做返回既有台账或空 dict。异常上抛，由调用方吞掉——
    旧库留在原位也等于停用（零注入）。
    """
    if not confirm:
        raise LegacyClaimError("LEGACY_FREEZE_UNCONFIRMED", "moving the legacy store needs confirmation")
    root = _instincts_home()
    sources = [item for item in _LEGACY_ITEMS if (root / item).exists()]
    with _LOCK:
        doc = _load_ledger()
        _reconcile_batches(doc)
        if not sources:
            return ((doc.get("batches") or [{}])[-1]) if (_quarantine_root() / _LEDGER).is_file() else {}
        batch = f"legacy-v{LEGACY_VERSION}-{time.strftime('%Y%m%d-%H%M%S')}-{len(doc.get('batches') or [])}"
        target = root / QUARANTINE_DIR / batch
        target.mkdir(parents=True, exist_ok=True)
        record: dict[str, Any] = {
            "version": LEGACY_VERSION,
            "batch": batch,
            "at": _now(),
            "entries": [],
            "migrated": 0,
            "state": "frozen",
        }
        doc["batches"].append(record)
        moved: list[dict[str, Any]] = []
        for item in sources:
            (root / item).replace(target / item)
            moved.append({
                "source": item,
                "target": f"{QUARANTINE_DIR}/{batch}/{item}",
                "version": LEGACY_VERSION,
                "state": "quarantined",
            })
            # 逐条落盘：搬到一半中断，已搬的也在台账里（且回滚路径明确）。
            record["entries"] = list(moved)
            doc.update({"state": "frozen", "batch": batch, "at": record["at"],
                        "entries": list(moved)})
            _save_ledger(doc)
        return record


# ── 归属可信度 ───────────────────────────────────────────────────────────


def _session_agent(session_id: str) -> str | None:
    """会话索引里登记的智能体（找不到会话 → None）。只作提示，不作证明。"""
    sid = str(session_id or "").strip()
    if not sid:
        return None
    try:
        from ..session_meta import _find_meta

        found = _find_meta(sid)
    except Exception:
        return None
    if not found:
        return None
    return str(found[0].get("agent_id") or "").strip() or None


def attribute(evidence_refs: list[dict[str, Any]] | None) -> dict[str, Any]:
    """按证据引用推断归属可信度。永远不拿「当前会话/默认人」当证据。"""
    sessions = sorted({
        str(r.get("session_id") or "").strip()
        for r in (evidence_refs or []) if isinstance(r, dict)
    } - {""})
    if not sessions:
        return {"trust": "unknown", "suggested_agent_id": "",
                "reason": "no-session-evidence"}
    owners: dict[str, list[str]] = {}
    missing = 0
    for sid in sessions:
        aid = _session_agent(sid)
        if not aid:
            missing += 1
            continue
        owners.setdefault(aid, []).append(sid)
    if not owners:
        return {"trust": "unknown", "suggested_agent_id": "",
                "reason": "sessions-not-found" if missing else "no-session-evidence"}
    if len(owners) > 1:
        return {"trust": "mixed", "suggested_agent_id": "",
                "reason": "evidence-spans-several-agents"}
    aid = next(iter(owners))
    try:
        from ..agents.registry import get_agent

        agent = get_agent(aid)
    except Exception:
        agent = None
    if agent is None or getattr(agent, "archived_at", None):
        return {"trust": "mixed", "suggested_agent_id": aid,
                "reason": "evidence-owner-missing-or-archived"}
    if missing:
        return {"trust": "mixed", "suggested_agent_id": aid,
                "reason": "some-sessions-not-found"}
    return {"trust": "trusted", "suggested_agent_id": aid, "reason": "all-evidence-one-agent"}


# ── 待认领列表 / 按条预览 ─────────────────────────────────────────────────


def _parse_rule(path: Path) -> dict[str, Any] | None:
    import yaml

    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8") or "{}")
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict):
        return None
    refs = [r for r in (doc.get("evidence_refs") or []) if isinstance(r, dict)]
    status = str(doc.get("status") or "active")
    if status not in ("active", "pending", "pruned", "evolved", "conflict"):
        status = "pending"
    return {
        "id": str(doc.get("id") or path.stem),
        "trigger": str(doc.get("trigger") or ""),
        "behavior": str(doc.get("behavior") or ""),
        "confidence": float(doc.get("confidence") or 0) if isinstance(
            doc.get("confidence"), (int, float)) else 0.0,
        "domain": str(doc.get("domain") or "tool-usage"),
        "scope": str(doc.get("scope") or "project"),
        "project_slug": str(doc.get("project_slug") or ""),
        "source": str(doc.get("source") or "manual"),
        "legacy_status": status,
        "evidence_refs": refs,
        "evidence": doc.get("evidence") if isinstance(doc.get("evidence"), dict) else {},
    }


def _public_item(ref: str, path: Path, location: str, claim: dict[str, Any] | None,
                 parsed: dict[str, Any] | None) -> dict[str, Any]:
    att = attribute(parsed["evidence_refs"]) if parsed else \
        {"trust": "unknown", "suggested_agent_id": "", "reason": "unparseable"}
    return {
        "ref": ref,
        "location": location,
        "parseable": parsed is not None,
        "id": parsed["id"] if parsed else path.stem,
        "trigger": parsed["trigger"] if parsed else "",
        "behavior": parsed["behavior"] if parsed else "",
        "confidence": parsed["confidence"] if parsed else 0.0,
        "domain": parsed["domain"] if parsed else "",
        "scope": parsed["scope"] if parsed else "",
        "project_slug": parsed["project_slug"] if parsed else "",
        "source": parsed["source"] if parsed else "",
        "legacy_status": parsed["legacy_status"] if parsed else "",
        "evidence_count": len(parsed["evidence_refs"]) if parsed else 0,
        "evidence": parsed["evidence"] if parsed else {},
        "trust": att["trust"],
        "suggested_agent_id": att["suggested_agent_id"],
        "attribution": att["reason"],
        "claim": claim,
    }


def list_rules(refs: list[str] | None = None) -> list[dict[str, Any]]:
    """待认领条目（按条预览）。``refs`` 给定时只返回这些条目（认领前预览用）。"""
    with _LOCK:
        files = dict(_rule_files())
        doc = _load_ledger()
        if refs is not None:
            return [_item(doc, ref, files[ref]) for ref in refs if ref in files]
        return [_item(doc, ref, p) for ref, p in sorted(files.items())]


def _item(doc: dict[str, Any], ref: str, p: Path) -> dict[str, Any]:
    claim = (doc.get("claims") or {}).get(ref)
    try:
        location = "quarantined" if p.is_relative_to(_quarantine_root()) else "in-place"
    except ValueError:
        location = "in-place"
    parsed = _parse_rule(p)
    return _public_item(ref, p, location, claim, parsed)


# ── 认领 ─────────────────────────────────────────────────────────────────


def _next_id(aid: str, base: str) -> str:
    """目标库里 ID 空着就沿用；被占则 ``<id>-legacy<n>``。"""
    from .store import _safe_id, get_instinct

    try:
        base = _safe_id(base)
    except ValueError:
        base = "legacy-rule"
    if get_instinct(aid, base) is None:
        return base
    for n in range(2, 200):
        cand = f"{base[:56]}-legacy{n}"
        if get_instinct(aid, cand) is None:
            return cand
    raise LegacyClaimError("LEGACY_ID_EXHAUSTED", "cannot allocate an instinct id for the claim")


def claim_rules(refs: list[str], agent_id: str) -> dict[str, Any]:
    """把选中的旧条目认领给**唯一目标**智能体。

    - 落到目标人的 ``pending``（仍不注入），原始证据与计数不带过去；用户在生效区
      审核采纳后才注入。保留旧库里的 scope/project_slug 触发条件。
    - 幂等/可重试：先写认领意图（state=pending）再落盘，再标 done。重试同一
      (ref → 同一人) 返回既有结果，不产生副本；中断在 pending 的重做。
    - 跨人隔离：已认领给别人的条目 409；trusted 条目只能认领给证据指向的人。
    - 原始文件不动：旧库里的文件原样留在原位/隔离区。
    """
    from .store import get_instinct, save_instinct
    from .types import Instinct

    aid = str(agent_id or "").strip()
    wanted = [str(r or "") for r in (refs or []) if r]
    if not aid:
        raise LegacyClaimError("LEGACY_TARGET_REQUIRED", "claim needs exactly one target agent")
    if not wanted:
        raise LegacyClaimError("LEGACY_REFS_REQUIRED", "claim needs at least one legacy ref")
    unknown = [r for r in wanted if not _REF_RE.match(r)]
    if unknown:
        raise LegacyClaimError("LEGACY_REF_INVALID", f"invalid legacy ref: {unknown[0]}")

    with _LOCK:
        files = dict(_rule_files())
        missing = [r for r in wanted if r not in files]
        if missing:
            raise LegacyClaimError("LEGACY_NOT_FOUND", f"legacy rule not found: {missing[0]}")
        doc = _load_ledger()
        claims = doc.setdefault("claims", {})
        items: list[tuple[str, dict[str, Any]]] = []
        # 先整体校验（任一条不满足 → 整批不落盘），避免半成功。
        for ref in wanted:
            it = _item(doc, ref, files[ref])
            cur = claims.get(ref) or {}
            if cur and cur.get("agent_id") not in (None, aid):
                raise LegacyClaimError(
                    "LEGACY_ALREADY_CLAIMED",
                    f"legacy rule already claimed by agent '{cur.get('agent_id')}'",
                )
            if not it["parseable"]:
                raise LegacyClaimError("LEGACY_UNPARSEABLE", f"legacy rule cannot be parsed: {ref}")
            if it["trust"] == "trusted" and it["suggested_agent_id"] != aid:
                raise LegacyClaimError(
                    "LEGACY_TRUSTED_ELSEWHERE",
                    f"all evidence of this rule points to agent '{it['suggested_agent_id']}'",
                )
            items.append((ref, it))

        results: list[dict[str, Any]] = []
        now = _now()
        for ref, it in items:
            cur = claims.get(ref) or {}
            iid = cur.get("instinct_id") or _next_id(aid, it["id"])
            existing = get_instinct(aid, iid)
            if (cur.get("state") == "done" and cur.get("agent_id") == aid
                    and existing is not None and existing.origin_key == f"legacy|{ref}"):
                results.append({"ref": ref, "status": "already", "agent_id": aid, "instinct_id": iid})
                continue
            # 1) 先记意图（中断后重试据此复用同一 ID，不产生第二份）
            claims[ref] = {
                "agent_id": aid, "instinct_id": iid, "at": cur.get("at") or now,
                "state": "pending", "ref": ref,
            }
            doc["migrated"] = doc.get("migrated", 0)
            _save_ledger(doc)
            # 2) 落盘到目标人（pending，零注入）；同 ID 被本人别的规则占着则换 ID
            if existing is not None and existing.origin_key != f"legacy|{ref}":
                iid = _next_id(aid, f"{it['id']}-c")
                claims[ref]["instinct_id"] = iid
                _save_ledger(doc)
                existing = None
            domain = it["domain"] if it["domain"] in DOMAINS else "tool-usage"
            scope = it["scope"] if it["scope"] in ("project", "global") else "project"
            slug = it["project_slug"] or ("default" if scope == "project" else "")
            source = it["source"] if it["source"] in (
                "permission-deny", "user-correction", "retry-recover", "manual") else "manual"
            save_instinct(Instinct(
                id=iid, agent_id=aid, trigger=it["trigger"], behavior=it["behavior"],
                confidence=min(max(float(it["confidence"] or 0.0), 0.0), 1.0),
                domain=domain, scope=scope, project_slug=slug,
                source=source, status="pending",
                evidence={"observed": 0, "applied": 0, "uncorrected": 0, "corrected": 0,
                          "last_seen": ""},
                evidence_refs=[],
                origin_key=f"legacy|{ref}",
            ))
            # 3) 标完成
            claims[ref]["state"] = "done"
            doc["migrated"] = sum(1 for c in claims.values() if c.get("state") == "done")
            _save_ledger(doc)
            results.append({"ref": ref, "status": "claimed", "agent_id": aid, "instinct_id": iid})
        return {"ok": True, "agent_id": aid, "items": results,
                "claimed": sum(1 for r in results if r["status"] == "claimed"),
                "already": sum(1 for r in results if r["status"] == "already")}
