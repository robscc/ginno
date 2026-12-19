"""instincts evolve 单测：聚类门槛/沉淀落点/状态迁移/幂等/同名后缀。"""

from __future__ import annotations

from pathlib import Path

import pytest

from ginno_runtime.instincts import store
from ginno_runtime.instincts.evolve import evolve_cluster, find_clusters
from ginno_runtime.instincts.types import Instinct


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    home = tmp_path / "ginno-home"
    monkeypatch.setattr("ginno_runtime.paths.home", lambda: home)
    # P12：规则与技能草稿都在 agents/<id>/instincts 下；所有者必须是真实智能体
    from ginno_runtime.agents.registry import create_agent

    create_agent({"id": "dev", "name": "Dev"})
    create_agent({"id": "dev2", "name": "Dev 2"})
    yield home


def _mk(id_: str, domain: str = "workflow", conf: float = 0.8, status: str = "active",
        scope: str = "project", slug: str = "p1", agent: str = "dev") -> Instinct:
    return store.save_instinct(Instinct(
        id=id_, agent_id=agent, trigger=f"when {id_}", behavior=f"do {id_}",
        confidence=conf, domain=domain, scope=scope, project_slug=slug,
        status=status,
    ))


def test_cluster_needs_three_active_high_conf():
    _mk("a"); _mk("b")
    assert find_clusters("dev") == []  # 2 条不够
    _mk("c")
    cl = find_clusters("dev")
    assert len(cl) == 1 and cl[0]["count"] == 3
    assert set(cl[0]["ids"]) == {"a", "b", "c"}


def test_low_conf_and_pending_excluded():
    _mk("a"); _mk("b"); _mk("c", conf=0.5)  # 低置信不参与
    assert find_clusters("dev") == []
    _mk("d", status="pending")  # pending 不参与
    assert find_clusters("dev") == []
    _mk("e")  # a,b,e 三条达标
    assert len(find_clusters("dev")) == 1


def test_evolve_writes_skill_and_marks_sources():
    for i in ("a", "b", "c"):
        _mk(i)
    r = evolve_cluster("dev", "project", "p1", "workflow")
    assert r["ok"] is True
    p = Path(r["path"])
    assert p.exists() and p.name == "SKILL.md"
    text = p.read_text()
    assert "name: instincts-workflow-p1" in text
    assert "when a" in text and "do c" in text
    # 源规则置 evolved + evolved_to，且不再出现在 active 列表
    for i in ("a", "b", "c"):
        inst = store.get_instinct("dev", i)
        assert inst.status == "evolved" and inst.evolved_to == r["name"]
    assert store.list_instincts("dev", status="active") == []
    assert find_clusters("dev") == []  # 幂等：evolved 不再参与


def test_evolve_small_cluster_rejected():
    _mk("a"); _mk("b")
    r = evolve_cluster("dev", "project", "p1", "workflow")
    assert r["ok"] is False and "too small" in r["error"]


def test_evolve_name_collision_suffix():
    for i in ("a", "b", "c"):
        _mk(i)
    r1 = evolve_cluster("dev", "project", "p1", "workflow")
    # 再造一批同域规则（不同 id）→ 同名 skill 应追加后缀
    for i in ("d", "e", "f"):
        _mk(i)
    r2 = evolve_cluster("dev", "project", "p1", "workflow")
    assert r2["ok"] is True
    assert r2["name"] != r1["name"] and r2["name"].startswith(r1["name"])
    assert Path(r2["path"]).exists()


def test_domains_isolated():
    for i in ("a", "b", "c"):
        _mk(i, domain="workflow")
    for i in ("x", "y"):
        _mk(i, domain="code-style")
    cl = find_clusters("dev")
    assert len(cl) == 1 and cl[0]["domain"] == "workflow"


def test_evolve_is_per_agent_and_writes_private_draft():
    """P12：只聚类本人的规则；产物是本人专属技能草稿，不落公共技能库。"""
    from ginno_runtime import paths

    for i in ("a", "b"):
        _mk(i)
    for i in ("c", "d", "e"):  # 同域同项目的另一个智能体
        _mk(i, agent="dev2")
    assert find_clusters("dev") == []  # 本人只有 2 条：别人的 3 条不能凑数
    cl = find_clusters("dev2")
    assert len(cl) == 1 and set(cl[0]["ids"]) == {"c", "d", "e"}
    r = evolve_cluster("dev2", "project", "p1", "workflow")
    assert r["ok"] is True and r["draft"] is True
    p = Path(r["path"])
    assert p.exists() and p.name == "SKILL.md"
    assert p.is_relative_to(store.agent_instincts_root("dev2") / "drafts" / "skills")
    assert not p.is_relative_to(paths.global_skills_dir())  # 公共技能库零写入
    assert all(store.get_instinct("dev", i).status == "active" for i in ("a", "b"))
    # 身份不明的所有者拒绝演化
    assert evolve_cluster("ghost", "project", "p1", "workflow")["ok"] is False


# ── P12-06：草稿审核为本人专属技能 ─────────────────────────────────────────


def _evolve_one(agent: str = "dev", tag: str = "") -> dict:
    for i in (f"a{tag}", f"b{tag}", f"c{tag}"):
        _mk(i, agent=agent)
    return evolve_cluster(agent, "project", "p1", "workflow")


def _loader(agent: str | None):
    from ginno_runtime.skills.loader import SkillLoader
    from ginno_runtime.skills.policy import SkillScope

    # 集成取舍：技能决策统一走 P05 的 SkillScope（专属层 agents/<id>/skills 由 scope.agent_id 携带）
    return SkillLoader(scope=SkillScope(project_slug="p1", agent_id=agent or None))


def test_draft_is_not_loadable_until_reviewed():
    """审核前：草稿不在任何技能加载层上——本人、别人、无身份的加载器都看不到。"""
    from ginno_runtime.instincts.evolve import list_skill_drafts, review_skill_draft
    from ginno_runtime.skills.loader import load_all_skills

    r = _evolve_one()
    assert r["ok"] and r["skill"] == r["name"]
    drafts = list_skill_drafts("dev")
    assert [d["name"] for d in drafts] == [r["name"]]
    assert drafts[0]["state"] == "draft" and drafts[0]["installed"] is False
    assert drafts[0]["source_ids"] == ["a", "b", "c"]
    for who in ("dev", "dev2", None):
        assert _loader(who).get(r["name"]) is None, f"unreviewed draft must not load for {who}"
    assert all(s.name != r["name"] for s in load_all_skills("p1"))  # 公共层也没有
    assert list_skill_drafts("dev2") == []  # 草稿列表按人隔离


def test_review_approve_installs_agent_private_skill_only():
    from ginno_runtime import paths
    from ginno_runtime.instincts.evolve import list_skill_drafts, review_skill_draft

    r = _evolve_one()
    out = review_skill_draft("dev", r["name"], True)
    assert out["ok"] and out["state"] == "approved" and out["installed"] is True
    # 落点 = skills 分支约定的 agents/<id>/skills/<name>/SKILL.md，不写公共库
    target = Path(out["path"])
    assert target == paths.agent_skills_dir("dev") / r["name"] / "SKILL.md"
    assert target.exists() and "name:" in target.read_text()
    assert not (paths.global_skills_dir() / r["name"]).exists()
    assert not (paths.project_skills_dir("p1") / r["name"]).exists()
    # 仅本人可见；别人和无身份的加载器都看不到
    sk = _loader("dev").get(r["name"])
    assert sk is not None and "when a" in sk.body
    assert _loader("dev2").get(r["name"]) is None
    assert _loader(None).get(r["name"]) is None
    d = list_skill_drafts("dev")[0]
    assert d["state"] == "approved" and d["installed"] is True
    # 审核不改源规则：仍是 evolved（由 skill 承载），不回注入
    assert store.list_instincts("dev", status="active") == []


def test_review_reject_then_change_of_mind():
    from ginno_runtime.instincts.evolve import list_skill_drafts, review_skill_draft
    from ginno_runtime import paths

    r = _evolve_one()
    out = review_skill_draft("dev", r["name"], False)
    assert out["ok"] and out["state"] == "rejected" and out["installed"] is False
    assert not (paths.agent_skills_dir("dev") / r["name"]).exists()
    assert _loader("dev").get(r["name"]) is None
    assert list_skill_drafts("dev")[0]["state"] == "rejected"
    # 改主意：驳回后可再通过
    assert review_skill_draft("dev", r["name"], True)["ok"] is True
    assert _loader("dev").get(r["name"]) is not None


def test_review_rejects_bad_names_missing_drafts_and_foreign_owner():
    from ginno_runtime.instincts.evolve import review_skill_draft

    r = _evolve_one()
    assert review_skill_draft("dev", "../escape", True)["ok"] is False
    assert review_skill_draft("dev", "a/b", True)["ok"] is False
    assert review_skill_draft("dev", "no-such-draft", True)["ok"] is False
    assert review_skill_draft("dev2", r["name"], True)["ok"] is False  # 别人的草稿不可审
    # 非法 owner 抛错，不落盘
    with pytest.raises(store.InstinctOwnerError):
        review_skill_draft("../x", r["name"], True)


def test_skill_draft_api_round_trip():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from ginno_runtime.api import instincts as api_mod

    r = _evolve_one()
    app = FastAPI()
    app.include_router(api_mod.agent_router)
    c = TestClient(app)
    base = "/api/agents/dev/instincts/skills/drafts"
    assert [d["name"] for d in c.get(base).json()] == [r["name"]]
    assert c.get("/api/agents/dev2/instincts/skills/drafts").json() == []
    bad = c.post(f"{base}/{r['name']}/review", json={"approve": "yes"})
    assert bad.status_code == 422  # approve 必须是严格布尔，不把字符串当同意
    assert _loader("dev").get(r["name"]) is None
    ok = c.post(f"{base}/{r['name']}/review", json={"approve": True})
    assert ok.status_code == 200 and ok.json()["state"] == "approved"
    assert c.post(f"/api/agents/dev2/instincts/skills/drafts/{r['name']}/review",
                  json={"approve": True}).status_code == 404
    assert c.post("/api/agents/ghost/instincts/skills/drafts/x/review",
                  json={"approve": True}).status_code == 404
    assert _loader("dev").get(r["name"]) is not None and _loader("dev2").get(r["name"]) is None
