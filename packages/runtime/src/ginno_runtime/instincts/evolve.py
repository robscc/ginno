"""Instincts evolve：同域高置信规则聚类 → 起草 SKILL.md（设计 §9，P2；P12 按智能体隔离）。

确定性聚类（无 LLM）：在**单个智能体**的库内按 (scope, project_slug, domain)
分组，组内 confidence ≥ 0.7 且 status=active 的规则 ≥ 3 条 → 可 evolve。产物是
**本人专属技能草稿**，落 ``agents/<id>/instincts/drafts/skills/<name>/SKILL.md``
——不进公共技能库、不自动启用；审核后按当前技能策略启用。源 instinct 置
``status=evolved`` + ``evolved_to=<skill name>``（不再注入，由 skill 承载）。
幂等：已 evolved 的不重复参与；同名草稿追加后缀。

**审核（P12-06）**：草稿目录 ``agents/<id>/instincts/drafts/skills/`` 不在任何技能加载
路径上，所以未审核的草稿不可激活。审核通过 = 复制到
``agents/<id>/skills/<name>/SKILL.md``（与 skills 分支约定的智能体专属技能目录同一
路径，不写全局/项目公共库），并在草稿旁写 ``review.json`` 记 state=approved；
驳回只写 state=rejected、不安装。状态以 ``review.json`` 为准，列表不混淆。
"""

from __future__ import annotations

import re
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

from . import store
from .types import Instinct

MIN_CLUSTER = 3
MIN_CONFIDENCE = 0.7


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:48] or "instincts"


def find_clusters(agent_id: str) -> list[dict[str, Any]]:
    """扫描某智能体可 evolve 的聚类（只读，管理页预览用）。"""
    groups: dict[tuple, list[Instinct]] = defaultdict(list)
    for inst in store.list_instincts(agent_id, status="active", min_confidence=MIN_CONFIDENCE):
        groups[(inst.scope, inst.project_slug, inst.domain)].append(inst)
    out = []
    for (scope, slug, domain), members in sorted(groups.items()):
        if len(members) >= MIN_CLUSTER:
            out.append(
                {
                    "agent_id": agent_id,
                    "scope": scope,
                    "project_slug": slug,
                    "domain": domain,
                    "count": len(members),
                    "ids": [m.id for m in members],
                    "avg_confidence": round(
                        sum((m.confidence or 0.0) for m in members) / len(members), 3
                    ),
                }
            )
    return out


def _skill_md(name: str, domain: str, members: list[Instinct]) -> str:
    today = time.strftime("%Y-%m-%d")
    lines = [
        "---",
        f"name: {name}",
        f"description: 从 {len(members)} 条高置信本能规则沉淀的 {domain} 技能草稿，使用前请按实际需要调整。",
        "trigger: user-invocable",
        "---",
        "",
        f"# {name}",
        "",
        f"> 由 instincts evolve 于 {today} 沉淀（{domain} 域，{len(members)} 条规则，"
        f"平均置信度 {sum((m.confidence or 0.0) for m in members) / len(members):.2f}）。",
        "",
        "## 行为规则",
        "",
    ]
    for i, m in enumerate(members, 1):
        lines.append(f"{i}. **当** {m.trigger}")
        lines.append(f"   **则** {m.behavior}")
        lines.append("")
    lines += [
        "## 完成标准",
        "",
        "按上述规则执行；规则冲突时以置信度高者优先，遇到输入缺失先询问用户。",
        "",
    ]
    return "\n".join(lines)


def evolve_cluster(agent_id: str, scope: str, project_slug: str, domain: str) -> dict[str, Any]:
    """把本人的一个聚类沉淀为专属技能**草稿**；源规则置 evolved。"""
    from .scope import resolve_scope

    if resolve_scope(agent_id) is None:
        return {"ok": False, "error": "unknown owner"}
    members = [
        m
        for m in store.list_instincts(
            agent_id, project_slug=project_slug, domain=domain,
            status="active", min_confidence=MIN_CONFIDENCE,
        )
        if m.scope == scope
    ]
    if len(members) < MIN_CLUSTER:
        return {"ok": False, "error": f"cluster too small ({len(members)} < {MIN_CLUSTER})"}

    base = _slug(f"instincts-{domain}-{project_slug or 'global'}")
    name = base
    drafts = store.drafts_root(agent_id) / "skills"
    target = drafts / name / "SKILL.md"
    n = 2
    while target.exists():
        name = f"{base}-{n}"
        target = drafts / name / "SKILL.md"
        n += 1
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(_skill_md(name, domain, members), encoding="utf-8")
    except OSError as e:
        return {"ok": False, "error": f"write failed: {e}"}

    for m in members:
        m.status = "evolved"
        m.evolved_to = name
        store.save_instinct(m)

    return {
        "ok": True,
        "name": name,
        "skill": name,  # 与前端 evolve.done 的 {skill} 对齐
        "path": str(target),
        "draft": True,
        "evolved_ids": [m.id for m in members],
    }

# ── 技能草稿审核（P12-06）─────────────────────────────────────────────────

_REVIEW_FILE = "review.json"
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def skill_drafts_dir(agent_id: str) -> Path:
    return store.drafts_root(agent_id) / "skills"


def _review_path(agent_id: str, name: str) -> Path:
    return skill_drafts_dir(agent_id) / name / _REVIEW_FILE


def _read_review(agent_id: str, name: str) -> str:
    """draft | approved | rejected（review.json 缺失/损坏 → draft）。"""
    import json

    try:
        doc = json.loads(_review_path(agent_id, name).read_text(encoding="utf-8") or "{}")
    except (OSError, ValueError):
        return "draft"
    state = doc.get("state") if isinstance(doc, dict) else None
    return state if state in ("draft", "approved", "rejected") else "draft"


def agent_skill_dir(agent_id: str, name: str) -> Path:
    """审核通过后的落点：``agents/<id>/skills/<name>``（智能体专属技能层）。"""
    from .. import paths

    return paths.agent_skills_dir(store.check_agent_id(agent_id)) / name


def list_skill_drafts(agent_id: str) -> list[dict[str, Any]]:
    """本人的全部技能草稿及审核状态（草稿 / 已通过 / 已驳回）。"""
    root = skill_drafts_dir(agent_id)
    out = []
    if root.is_dir():
        for d in sorted(root.iterdir()):
            if not d.is_dir() or not (d / "SKILL.md").is_file():
                continue
            state = _read_review(agent_id, d.name)
            out.append({
                "agent_id": agent_id, "name": d.name, "state": state,
                "draft": True,
                "installed": agent_skill_dir(agent_id, d.name).exists(),
                "source_ids": sorted(i.id for i in store.list_instincts(agent_id, status="evolved")
                                     if i.evolved_to == d.name),
            })
    return out


def review_skill_draft(agent_id: str, name: str, approve: bool) -> dict[str, Any]:
    """审核一份草稿：通过 → 安装到本人专属技能目录；驳回 → 只记状态。

    草稿和已驳回的都可以再审（改主意是合法操作）；目录名做白名单校验，不接受
    路径片段。返回 ``{ok, name, state, installed, path}``。
    """
    import json

    aid = store.check_agent_id(agent_id)
    if not _NAME_RE.match(str(name or "")) or ".." in str(name):
        return {"ok": False, "error": "bad skill name"}
    src = skill_drafts_dir(aid) / name / "SKILL.md"
    if not src.is_file():
        return {"ok": False, "error": "draft not found"}
    target_dir = agent_skill_dir(aid, name)
    try:
        if approve:
            target_dir.mkdir(parents=True, exist_ok=True)
            (target_dir / "SKILL.md").write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
        state = "approved" if approve else "rejected"
        _review_path(aid, name).write_text(json.dumps({
            "state": state, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "draft": True,
            "installed": bool(approve),
        }, ensure_ascii=False), encoding="utf-8")
    except OSError as e:
        return {"ok": False, "error": f"write failed: {e}"}
    return {
        "ok": True, "name": name, "state": state,
        "installed": target_dir.exists(),
        "path": str(target_dir / "SKILL.md") if approve else "",
    }
