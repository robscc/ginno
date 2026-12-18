"""Instincts REST API（P0 子集 + P12 按智能体隔离，agent-product-review §8.1 第 3 点）。

主入口（P12）：``/api/agents/{agent_id}/instincts`` 下复用 CRUD、observations、
observer-state、analyze、conflicts、evolve、import、export 子路由，另有
``policy`` 读写 ``AgentConfig.instinct_policy``（learn / apply）。

兼容入口：``/api/instincts`` 同一组处理函数，但 ``agent_id`` 必须以查询参数
显式给出——**旧无作用域入口不再返回全库**（缺身份 → 400
``INSTINCT_AGENT_REQUIRED``）。

不变量：
- 管理入口按路径里的 agent_id 寻址；该智能体不存在 → 404 ``AGENT_NOT_FOUND``；
- 规则 ID 只在本人根下解析，跨人 ID 等同不存在（404）；
- 导入预览不落盘；导入只写目标人、重建冲突 ID、剥离原始证据；混合批次 422；
- 归档冻结的智能体拒绝一切写入（409）。

错误体统一 ``{code, field, message, retryable}``（放在 HTTPException.detail）。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, StrictBool

from ..agents.registry import get_agent, update_agent, validate_instinct_policy
from ..instincts import (
    Instinct,
    delete_instinct,
    get_instinct,
    list_instincts,
    recent_observations,
    save_instinct,
)
from ..instincts.store import InstinctOwnerError
from ..instincts.types import DOMAINS, SOURCES

agent_router = APIRouter(prefix="/api/agents/{agent_id}/instincts", tags=["instincts"])
# 兼容入口：同一组处理函数，agent_id 改走查询参数（见模块 docstring）。
router = APIRouter(prefix="/api/instincts", tags=["instincts"])


def _err(status: int, code: str, message: str, *, field: str = "", retryable: bool = False):
    return HTTPException(status_code=status, detail={
        "code": code, "field": field, "message": message, "retryable": retryable,
    })


def _owner(agent_id: str | None) -> str:
    """解析并校验管理对象：缺身份 400；不存在 404。"""
    aid = str(agent_id or "").strip()
    if not aid:
        raise _err(400, "INSTINCT_AGENT_REQUIRED",
                   "instincts are per-agent: specify agent_id", field="agent_id")
    try:
        agent = get_agent(aid)
    except Exception:
        agent = None
    if agent is None:
        raise _err(404, "AGENT_NOT_FOUND", f"agent '{aid}' not found", field="agent_id")
    return aid


def _writable(aid: str) -> str:
    agent = get_agent(aid)
    if getattr(agent, "archived_at", None):
        raise _err(409, "AGENT_ARCHIVED", f"agent '{aid}' is archived; instincts are frozen",
                   retryable=False)
    return aid


def _get_rule(aid: str, instinct_id: str) -> Instinct:
    try:
        inst = get_instinct(aid, instinct_id)
    except ValueError:
        inst = None
    if inst is None:
        raise _err(404, "INSTINCT_NOT_FOUND", "instinct not found", field="instinct_id")
    return inst


class InstinctBody(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    trigger: str = Field(min_length=1)
    behavior: str = Field(min_length=1)
    # 省略 = 不给分数（手写规则默认如此，不虚构 0.5）；给了分数就按分数走学习门槛。
    confidence: float | None = None
    domain: str = "tool-usage"
    scope: str = "project"
    project_slug: str = ""
    source: str = "manual"
    status: str = "pending"
    evidence: dict[str, Any] | None = None


class EvolveBody(BaseModel):
    scope: str = "project"
    project_slug: str = ""
    domain: str = "workflow"


class IdsBody(BaseModel):
    ids: list[str] = []


class ResolveBody(BaseModel):
    keep_id: str
    drop_id: str


class ImportBody(BaseModel):
    instincts: list[dict[str, Any]] = []
    preview: bool = False


class PolicyBody(BaseModel):
    learn: StrictBool | None = None
    apply: StrictBool | None = None


class LegacyClaimBody(BaseModel):
    refs: list[str] = Field(min_length=1, max_length=200)


class LegacyFreezeBody(BaseModel):
    confirm: StrictBool = False


class SkillReviewBody(BaseModel):
    approve: StrictBool


def _validate(body: InstinctBody) -> None:
    if body.domain not in DOMAINS:
        raise _err(422, "INSTINCT_BAD_DOMAIN", f"domain must be one of {DOMAINS}", field="domain")
    if body.source not in SOURCES:
        raise _err(422, "INSTINCT_BAD_SOURCE", f"source must be one of {SOURCES}", field="source")
    if body.scope not in ("project", "global"):
        raise _err(422, "INSTINCT_BAD_SCOPE", "scope must be project|global", field="scope")
    if body.scope == "project" and not body.project_slug:
        raise _err(422, "INSTINCT_PROJECT_REQUIRED", "project scope requires project_slug",
                   field="project_slug")
    if body.confidence is not None and not 0.0 <= body.confidence <= 1.0:
        raise _err(422, "INSTINCT_BAD_CONFIDENCE", "confidence out of range", field="confidence")
    if body.status not in ("pending", "active", "pruned"):
        raise _err(422, "INSTINCT_BAD_STATUS", "status must be pending|active|pruned",
                   field="status")


def _to_instinct(aid: str, body: InstinctBody) -> Instinct:
    ev = body.evidence or {}
    return Instinct(
        id=body.id,
        agent_id=aid,  # 所有者只取路径，不信请求体
        trigger=body.trigger,
        behavior=body.behavior,
        confidence=body.confidence,
        domain=body.domain,
        scope=body.scope,
        project_slug=body.project_slug,
        source=body.source,
        status=body.status,
        evidence={
            "observed": int(ev.get("observed", 0)),
            "applied": int(ev.get("applied", 0)),
            "uncorrected": int(ev.get("uncorrected", 0)),
            "corrected": int(ev.get("corrected", 0)),
            "last_seen": str(ev.get("last_seen", "")),
        },
    )


# ── 处理函数（两个 router 共用）────────────────────────────────────────


def api_list_instincts(
    agent_id: str | None = None,
    project_slug: str | None = None,
    status: str | None = None,
    domain: str | None = None,
    min_confidence: float | None = None,
) -> list[dict[str, Any]]:
    aid = _owner(agent_id)
    return [i.to_yaml_dict() for i in list_instincts(
        aid, project_slug=project_slug, status=status,
        domain=domain, min_confidence=min_confidence)]


def api_observations(agent_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    aid = _owner(agent_id)
    return recent_observations(aid, limit=max(1, min(limit, 500)))


def api_observer_state(agent_id: str | None = None) -> dict[str, Any]:
    """observer 状态（管理页状态行）：位点/待分析数/上次分析/错误 + 模型解析。"""
    from ..instincts import legacy
    from ..instincts.observer import _load_state, _resolve_observer_provider
    from ..instincts.store import observations_path
    from ..instincts.types import load_instincts_config

    aid = _owner(agent_id)
    cfg = load_instincts_config()
    st = _load_state(aid)
    total = 0
    p = observations_path(aid)
    if p.exists():
        try:
            total = len(p.read_text(encoding="utf-8").splitlines())
        except Exception:
            total = 0
    try:
        resolved = _resolve_observer_provider(cfg)
    except Exception:
        resolved = ""
    agent = get_agent(aid)
    policy = getattr(agent, "instinct_policy", None) or {}
    try:
        inv = legacy.inventory()
    except Exception:
        inv = {}
    return {
        "agent_id": aid,
        "enabled": cfg.enabled,
        "learn": policy.get("learn", True) is not False,
        "apply": policy.get("apply", True) is not False,
        "offset": st["offset"],
        "total": total,
        "fresh": max(0, total - min(st["offset"], total)),
        "last_analyze_ts": st["last_analyze_ts"],
        "last_error": st["last_error"],
        "observer_model": cfg.observer_model,
        "resolved_provider": resolved,
        "min_observations": cfg.min_observations,
        "correction_min_observations": cfg.correction_min_observations,
        "analyze_gap_min": cfg.analyze_gap_min,
        "legacy": inv,
    }


async def api_analyze(agent_id: str | None = None) -> dict[str, Any]:
    """立即分析（管理页按钮）：模板路径 + observer 强制跑（跳过节流）。只分析本人分区。

    归档角色与其它写入口一致：409 AGENT_ARCHIVED（归档后学习 / 自动写入为 0）。"""
    from ..instincts import maybe_analyze
    from ..instincts.observer import run_observer

    aid = _writable(_owner(agent_id))
    maybe_analyze(aid)
    return await run_observer(aid, force=True)


def api_policy_get(agent_id: str | None = None) -> dict[str, Any]:
    aid = _owner(agent_id)
    return {"agent_id": aid, **validate_instinct_policy(getattr(get_agent(aid), "instinct_policy", None),
                                                         strict=False)}


def api_policy_put(agent_id: str | None = None, body: PolicyBody | None = None) -> dict[str, Any]:
    aid = _writable(_owner(agent_id))
    cur = validate_instinct_policy(getattr(get_agent(aid), "instinct_policy", None), strict=False)
    body = body or PolicyBody()
    if body.learn is not None:
        cur["learn"] = body.learn
    if body.apply is not None:
        cur["apply"] = body.apply
    try:
        update_agent(aid, {"instinct_policy": cur})
    except ValueError as e:
        raise _err(422, "INSTINCT_POLICY_INVALID", str(e), field="instinct_policy")
    return {"agent_id": aid, **cur}


def api_create_instinct(body: InstinctBody, agent_id: str | None = None) -> dict[str, Any]:
    aid = _writable(_owner(agent_id))
    _validate(body)
    if get_instinct(aid, body.id):
        raise _err(409, "INSTINCT_EXISTS", f"instinct '{body.id}' already exists", field="id")
    try:
        return save_instinct(_to_instinct(aid, body)).to_yaml_dict()
    except InstinctOwnerError as e:
        raise _err(409, "INSTINCT_TOMBSTONED", str(e), field="id")


def api_get_instinct(instinct_id: str, agent_id: str | None = None) -> dict[str, Any]:
    return _get_rule(_owner(agent_id), instinct_id).to_yaml_dict()


def api_update_instinct(instinct_id: str, body: InstinctBody, agent_id: str | None = None) -> dict[str, Any]:
    aid = _writable(_owner(agent_id))
    _validate(body)
    old = _get_rule(aid, instinct_id)
    if body.id != old.id:
        raise _err(422, "INSTINCT_ID_IMMUTABLE", "instinct id cannot change", field="id")
    inst = _to_instinct(aid, body)
    inst.created = old.created  # 编辑保创建时间
    inst.evidence_refs = list(old.evidence_refs or [])
    try:
        return save_instinct(inst).to_yaml_dict()
    except InstinctOwnerError as e:
        raise _err(409, "INSTINCT_TOMBSTONED", str(e), field="id")


def api_delete_instinct(
    instinct_id: str, agent_id: str | None = None, hard: bool = False
) -> dict[str, Any]:
    aid = _writable(_owner(agent_id))
    try:
        ok = delete_instinct(aid, instinct_id, hard=hard)
    except ValueError:
        ok = False
    if not ok:
        raise _err(404, "INSTINCT_NOT_FOUND", "instinct not found", field="instinct_id")
    return {"ok": True}


def api_conflicts(agent_id: str | None = None, project_slug: str = "") -> list[dict[str, Any]]:
    """确定性冲突对扫描（trigger 重叠 ≥0.6 且 behavior 肯定/否定对立）——仅本人规则。"""
    from ..instincts.store import find_conflicts

    aid = _owner(agent_id)
    pairs = find_conflicts(aid, project_slug=project_slug)
    out = []
    for p in pairs:
        a = get_instinct(aid, p["a"])
        b = get_instinct(aid, p["b"])
        if a and b:
            out.append({
                "a": a.to_yaml_dict(), "b": b.to_yaml_dict(),
                "trigger_overlap": p["trigger_overlap"],
            })
    return out


def api_conflicts_freeze(body: IdsBody, agent_id: str | None = None) -> dict[str, Any]:
    from ..instincts.store import mark_conflict

    aid = _writable(_owner(agent_id))
    ids = [i for i in (body.ids or []) if isinstance(i, str)]
    n = mark_conflict(aid, ids)
    if n != len(set(ids)):
        raise _err(404, "INSTINCT_NOT_FOUND", "some ids are not active rules of this agent",
                   field="ids")
    return {"ok": True, "frozen": n}


def api_conflicts_resolve(body: ResolveBody, agent_id: str | None = None) -> dict[str, Any]:
    from ..instincts.store import resolve_conflict

    aid = _writable(_owner(agent_id))
    if not resolve_conflict(aid, body.keep_id, body.drop_id):
        raise _err(404, "INSTINCT_NOT_FOUND", "keep_id/drop_id not found for this agent",
                   field="keep_id")
    return {"ok": True}


def api_evolve_clusters(agent_id: str | None = None) -> list[dict[str, Any]]:
    """可 evolve 的聚类预览（本人同域 ≥3 条 active 且 confidence ≥0.7）。"""
    from ..instincts.evolve import find_clusters

    return find_clusters(_owner(agent_id))


def api_evolve(body: EvolveBody, agent_id: str | None = None) -> dict[str, Any]:
    """把本人的一个聚类沉淀为专属技能草稿；源规则置 evolved（不再注入）。"""
    from ..instincts.evolve import evolve_cluster

    aid = _writable(_owner(agent_id))
    if body.domain not in DOMAINS:
        raise _err(422, "INSTINCT_BAD_DOMAIN", "bad domain", field="domain")
    r = evolve_cluster(aid, body.scope, body.project_slug, body.domain)
    if not r.get("ok"):
        raise _err(400, "INSTINCT_EVOLVE_FAILED", r.get("error") or "evolve failed")
    return r


def api_export(agent_id: str | None = None, include_evidence: bool = False) -> dict[str, Any]:
    """导出本人的全部条目。默认不含原始证据引用（会话/回合标识）。"""
    from ..instincts.types import MAX_EVIDENCE_REFS

    aid = _owner(agent_id)
    items = []
    for i in list_instincts(aid):
        d = i.to_yaml_dict()
        if not include_evidence:
            d.pop("evidence_refs", None)
        else:
            d["evidence_refs"] = d.get("evidence_refs", [])[-MAX_EVIDENCE_REFS:]
        items.append(d)
    return {"version": 2, "agent_id": aid, "exported_at": _now_iso(), "instincts": items}


def _import_id(aid: str, inst: Instinct, taken: set[str], by_origin: dict[str, str]) -> str:
    """目标库里 ID 空着就沿用；被占（别人/本人的同名规则）则重建为 ``<id>-<hash>``。"""
    import hashlib

    base = inst.id
    if base not in taken and get_instinct(aid, base) is None:
        return base
    # 本人导出的回灌：沿用原 ID（走「更新或跳过」，重复导入幂等、不产生副本）。
    if (inst.agent_id or aid) == aid:
        return base
    # 同一份导出以前导过：沿用上次重建出的 ID（不产生第二个副本）。
    key = f"{inst.agent_id or ''}|{base}"
    if key in by_origin:
        return by_origin[key]
    inst.origin_key = key
    digest = hashlib.sha1(key.encode()).hexdigest()[:6]
    for n in range(0, 50):
        cand = f"{base[:56]}-{digest}{'' if n == 0 else n}"
        if cand not in taken and get_instinct(aid, cand) is None:
            return cand
    raise ValueError("cannot allocate import id")


def _plan_import(aid: str, raw_items: list[dict[str, Any]]) -> dict[str, Any]:
    """导入计划（预览与执行共用）：解析 → 混合批次校验 → 重建冲突 ID。"""
    owners = {
        str(r.get("agent_id") or "") for r in raw_items if isinstance(r, dict)
    } - {""}
    if len(owners) > 1:
        raise _err(422, "INSTINCT_IMPORT_MIXED",
                   "batch mixes instincts of several agents; import one agent at a time",
                   field="instincts")
    plan: list[tuple[Instinct, str]] = []  # (inst, new_id)
    taken = {i.id for i in list_instincts(aid)}
    by_origin = {i.origin_key: i.id for i in list_instincts(aid) if i.origin_key}
    skipped = 0
    for raw in raw_items:
        try:
            inst = Instinct.from_yaml_dict(dict(raw) if isinstance(raw, dict) else {})
            if not inst.id or not inst.trigger or not inst.behavior:
                raise ValueError("incomplete")
            inst.id = inst.id[:64]
            inst.origin_key = ""
            new_id = _import_id(aid, inst, taken, by_origin)
        except Exception:
            skipped += 1
            continue
        taken.add(new_id)
        plan.append((inst, new_id))
    return {"plan": plan, "skipped": skipped}


def api_import(body: ImportBody, agent_id: str | None = None) -> dict[str, Any]:
    """导入本人的条目。预览（preview=true）只返回计划不落盘。

    只写目标人：所有者强制改写为路径里的 agent_id，原始证据引用一律剥离，
    与目标库冲突的 ID 重建；同 ID 已存在且不比现有更新 → 跳过（重复导入幂等）。
    """
    raw_items = list(body.instincts or [])
    if len(raw_items) > 2000:
        raise _err(422, "INSTINCT_IMPORT_TOO_LARGE", "at most 2000 entries per import",
                   field="instincts")
    aid = _writable(_owner(agent_id))
    try:
        planned = _plan_import(aid, raw_items)
    except ValueError as e:
        raise _err(422, "INSTINCT_IMPORT_INVALID", str(e), field="instincts")
    plan, skipped = planned["plan"], planned["skipped"]
    add = [(i, nid) for i, nid in plan if nid != i.id or get_instinct(aid, nid) is None]
    update = [(i, nid) for i, nid in plan if (i, nid) not in add]
    if body.preview:
        return {
            "ok": True, "preview": True, "agent_id": aid,
            "would_add": len(add), "would_update": len(update), "would_skip": skipped,
            "rebuilt_ids": [{"from": i.id, "to": nid} for i, nid in plan if nid != i.id],
        }
    added = updated = 0
    for inst, new_id in plan:
        cur = get_instinct(aid, new_id)
        if cur is not None and (inst.updated or "") <= (cur.updated or ""):
            skipped += 1  # 不比现有更新：跳过（重复导入幂等）
            continue
        inst.agent_id = aid
        inst.id = new_id
        inst.evidence_refs = []  # 原始证据不入库
        try:
            save_instinct(inst)
        except InstinctOwnerError:
            skipped += 1  # 硬删墓碑：旧 ID 不复活
            continue
        if cur is None:
            added += 1
        else:
            updated += 1
    return {"ok": True, "agent_id": aid, "added": added, "updated": updated, "skipped": skipped}


# ── 旧库待认领（P12-07）与技能草稿审核（P12-06）─────────────────────────


def api_legacy_list(agent_id: str | None = None, refs: str | None = None) -> dict[str, Any]:
    """旧库盘点 + 按条预览。``refs``（逗号分隔）给定时只返回这些条目。

    旧库没有所有者，列表对所有管理对象是同一份（它是用户自己的历史数据）；
    认领之后规则正文只进入目标人的库。
    """
    from ..instincts import legacy

    aid = _owner(agent_id)
    inv = legacy.inventory()
    rules = legacy.list_rules([r for r in (refs or "").split(",") if r] if refs is not None else None)
    return {"agent_id": aid, "inventory": inv, "rules": rules}


def api_legacy_claim(body: LegacyClaimBody, agent_id: str | None = None) -> dict[str, Any]:
    """把选中的旧条目认领给路径里的**唯一**目标智能体（落到 pending，零注入）。"""
    from ..instincts import legacy

    aid = _writable(_owner(agent_id))
    try:
        return legacy.claim_rules(body.refs, aid)
    except legacy.LegacyClaimError as e:
        code = e.code
        status = 409 if code == "LEGACY_ALREADY_CLAIMED" \
            else 404 if code == "LEGACY_NOT_FOUND" \
            else 422 if code in ("LEGACY_TRUSTED_ELSEWHERE", "LEGACY_UNPARSEABLE",
                                 "LEGACY_REF_INVALID", "LEGACY_ID_EXHAUSTED",
                                 "LEGACY_REFS_REQUIRED", "LEGACY_TARGET_REQUIRED") \
            else 400
        raise _err(status, code, str(e), field="refs", retryable=code == "LEGACY_ID_EXHAUSTED")


def api_legacy_freeze(body: LegacyFreezeBody, agent_id: str | None = None) -> dict[str, Any]:
    """显式物理隔离：把仍在原位的旧库改名进 legacy-quarantine（需 confirm=true）。

    启动默认只盘点 + 逻辑停用，不移动数据；零注入不依赖本操作。
    """
    from ..instincts import legacy

    _owner(agent_id)
    if not body.confirm:
        raise _err(422, "LEGACY_FREEZE_UNCONFIRMED",
                   "moving the legacy store into quarantine needs confirm=true", field="confirm")
    rec = legacy.freeze_legacy_store(confirm=True)
    return {"ok": True, "batch": rec.get("batch", ""), "moved": len(rec.get("entries") or []),
            "inventory": legacy.inventory()}


def api_skill_drafts(agent_id: str | None = None) -> list[dict[str, Any]]:
    """本人的演化技能草稿及审核状态（草稿/已通过/已驳回）。"""
    from ..instincts.evolve import list_skill_drafts

    return list_skill_drafts(_owner(agent_id))


def api_skill_review(
    name: str, body: SkillReviewBody, agent_id: str | None = None
) -> dict[str, Any]:
    """审核一份草稿：通过 → 安装为**本人专属**技能（agents/<id>/skills），驳回 → 不安装。"""
    from ..instincts.evolve import review_skill_draft

    aid = _writable(_owner(agent_id))
    r = review_skill_draft(aid, name, body.approve)
    if not r.get("ok"):
        raise _err(404 if "not found" in r.get("error", "") else 422,
                   "SKILL_DRAFT_NOT_FOUND" if "not found" in r.get("error", "") else "SKILL_REVIEW_FAILED",
                   r.get("error") or "review failed", field="name")
    return r


def _now_iso() -> str:
    import datetime
    return datetime.datetime.now().isoformat(timespec="seconds")


# ── 注册：静态子路由先于 ``/{instinct_id}``（FastAPI 按声明顺序匹配）────


def _register(r: APIRouter) -> None:
    r.get("")(api_list_instincts)
    r.post("")(api_create_instinct)
    r.get("/observations")(api_observations)
    r.get("/observer-state")(api_observer_state)
    r.post("/analyze")(api_analyze)
    r.get("/policy")(api_policy_get)
    r.put("/policy")(api_policy_put)
    r.get("/conflicts")(api_conflicts)
    r.post("/conflicts/freeze")(api_conflicts_freeze)
    r.post("/conflicts/resolve")(api_conflicts_resolve)
    r.get("/evolve/clusters")(api_evolve_clusters)
    r.post("/evolve")(api_evolve)
    r.get("/export")(api_export)
    r.post("/import")(api_import)
    r.get("/legacy")(api_legacy_list)
    r.post("/legacy/claim")(api_legacy_claim)
    r.post("/legacy/freeze")(api_legacy_freeze)
    r.get("/skills/drafts")(api_skill_drafts)
    r.post("/skills/drafts/{name}/review")(api_skill_review)
    r.get("/{instinct_id}")(api_get_instinct)
    r.put("/{instinct_id}")(api_update_instinct)
    r.delete("/{instinct_id}")(api_delete_instinct)


_register(agent_router)
_register(router)
