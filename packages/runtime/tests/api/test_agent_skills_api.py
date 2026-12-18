"""P05 独立技能 · HTTP API（/api/agents/{id}/skills + 专属技能 + 发布）。

契约：读视图与运行时同一决策；保存策略整字段替换；校验失败 200+{ok:false}；
未知角色 404；发布必须先预览再显式 confirm，重名默认不覆盖；模型没有任何
对应工具（技能授权只能由用户在设置页改）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ginno_runtime import paths
from ginno_runtime import agents as agents_reg

pytestmark = pytest.mark.api


def _write_skill(root: Path, name: str, body: str = "BODY", *, extra: dict | None = None) -> Path:
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: d-{name}\ntrigger: both\n---\n\n{body}\n", encoding="utf-8"
    )
    for rel, content in (extra or {}).items():
        f = d / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(content, encoding="utf-8")
    return d


@pytest.fixture
def skills(isolated_home):
    agents_reg.list_agents()
    paths.global_skills_dir().mkdir(parents=True, exist_ok=True)
    _write_skill(paths.global_skills_dir(), "K")
    _write_skill(paths.global_skills_dir(), "L")
    own = paths.agents_dir() / "research" / "skills"
    _write_skill(own, "mine", "MINE-BODY")
    return {"own": own}


def _item(view: dict, name: str, scope: str | None = None) -> dict:
    hits = [i for i in view["items"] if i["name"] == name and (scope is None or i["scope"] == scope)]
    assert hits, (name, scope, view["items"])
    return hits[0]


def test_view_lists_sources_status_and_exclusive(client, skills):
    r = client.get("/api/agents/research/skills")
    assert r.status_code == 200
    view = r.json()
    assert view["policy"] == {"mode": "inherit", "refs": [], "deny": []}
    assert _item(view, "K")["status"] == "visible" and _item(view, "K")["source_id"] == "local"
    assert _item(view, "mine")["scope"] == "agent" and _item(view, "mine")["source_id"] == "research"
    assert _item(view, "mine")["digest"] and _item(view, "mine")["gaps"] == []
    assert _item(view, "browser")["status"] == "exempt"
    assert [s["name"] for s in view["exclusive"]] == ["mine"] and view["exclusive"][0]["body"].strip() == "MINE-BODY"
    assert set(view["loaded"]["visible"]) >= {"K", "L", "mine", "browser"}
    # 专属技能不出现在别人的视图里
    other = client.get("/api/agents/dev/skills").json()
    assert all(i["name"] != "mine" for i in other["items"])


def test_put_policy_persists_and_is_reflected_in_the_view(client, skills):
    policy = {"mode": "selected", "refs": [{"scope": "global", "source_id": "local", "name": "K"}], "deny": []}
    r = client.put("/api/agents/research/skills", json={"policy": policy})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert agents_reg.get_agent("research").skill_policy == policy
    view = r.json()["view"]
    assert _item(view, "K")["status"] == "visible" and _item(view, "K")["selected"] is True
    assert _item(view, "L")["status"] == "hidden" and _item(view, "L")["reason"] == "not_selected"
    assert view["loaded"]["optional"] == ["K"]
    # 与 GET 一致（同一决策）
    assert client.get("/api/agents/research/skills").json()["loaded"] == view["loaded"]
    # 其余字段不动：PUT /api/agents/{id} 不带 skill_policy 时保留
    before = agents_reg.get_agent("research").tools_allow
    r = client.put("/api/agents/research", json={"name": "Renamed"})
    assert r.json()["ok"] and r.json()["agent"]["skill_policy"] == policy
    assert agents_reg.get_agent("research").tools_allow == before


def test_put_policy_rejects_malformed_and_unknown_agent(client, skills):
    r = client.put("/api/agents/research/skills", json={"policy": {"mode": "all!", "refs": [], "deny": []}})
    assert r.status_code == 200 and r.json()["ok"] is False and "mode" in r.json()["error"]
    assert agents_reg.get_agent("research").skill_policy["mode"] == "inherit"
    assert client.get("/api/agents/nope/skills").status_code == 404
    assert client.put("/api/agents/nope/skills", json={"policy": {"mode": "none"}}).json()["ok"] is False
    assert client.delete("/api/agents/nope/skills/exclusive/x").json()["ok"] is False


def test_missing_source_is_kept_as_stale_ref(client, skills, isolated_home):
    slug = "proj-x"
    _write_skill(paths.project_skills_dir(slug), "K", "PROJECT-K")
    client.put("/api/agents/research/skills", json={"policy": {
        "mode": "selected", "refs": [{"scope": "project", "source_id": slug, "name": "K"}], "deny": []}})
    view = client.get(f"/api/agents/research/skills?project_slug={slug}").json()
    assert _item(view, "K", "project")["status"] == "visible"
    # 在别的项目里打开：项目来源不可用 → 保留绑定 + 提示重绑，不回退公共同名
    other = client.get("/api/agents/research/skills?project_slug=elsewhere").json()
    assert _item(other, "K", "global")["status"] == "hidden"
    assert other["stale_refs"][0]["name"] == "K" and "global/local" in other["stale_refs"][0]["elsewhere"]
    assert "K" not in other["loaded"]["visible"]


def test_exclusive_crud_and_validation(client, skills):
    r = client.post("/api/agents/research/skills/exclusive", json={
        "name": "draft", "body": "---\nname: draft\ndescription: drafted\n---\n\nsteps\n"})
    assert r.status_code == 200 and r.json()["ok"] is True and r.json()["skill"]["name"] == "draft"
    assert (skills["own"] / "draft" / "SKILL.md").exists()
    view = client.get("/api/agents/research/skills").json()
    assert {s["name"] for s in view["exclusive"]} == {"mine", "draft"}
    # 目录名即名称：frontmatter name 必须一致；非法名字（路径字符）拒绝
    bad = client.post("/api/agents/research/skills/exclusive", json={"name": "x", "body": "---\nname: y\n---\n"})
    assert bad.json()["ok"] is False and "must equal" in bad.json()["error"]
    trav = client.post("/api/agents/research/skills/exclusive", json={"name": "../evil", "body": "---\nname: evil\n---\n"})
    assert trav.json()["ok"] is False
    assert not (paths.agents_dir() / "research" / "evil").exists()
    assert client.post("/api/agents/research/skills/exclusive", json={"name": "z", "body": "no frontmatter"}).json()["ok"] is False
    assert client.delete("/api/agents/research/skills/exclusive/draft").json()["ok"] is True
    assert not (skills["own"] / "draft").exists()
    assert client.delete("/api/agents/research/skills/exclusive/draft").json()["ok"] is False


def test_publish_requires_preview_confirm_and_never_overwrites_silently(client, skills):
    url = "/api/agents/research/skills/exclusive/mine/publish"
    # 未确认 → 拒绝，公共库无副本
    r = client.post(url, json={"confirm": False})
    assert r.json()["ok"] is False and "confirm" in r.json()["error"]
    assert not (paths.global_skills_dir() / "mine").exists()
    # 预览：专属/公共副本标记、无敏感、无冲突、影响范围 = 继承全部的角色
    p = client.post(url + "/preview").json()
    assert p["ok"] and p["preview"]["source"]["origin"] == "exclusive" and p["preview"]["target"]["scope"] == "global"
    assert p["preview"]["conflict"] is None and p["preview"]["sensitive"] == []
    assert {a["id"] for a in p["preview"]["affected_agents"]} >= {"dev", "research"}
    assert not (paths.global_skills_dir() / "mine").exists()  # 预览不写库
    # 确认发布：公共库新增 1 份，专属原件保持独立
    r = client.post(url, json={"confirm": True, "overwrite": False})
    assert r.json()["ok"] is True and r.json()["overwrote"] is False
    pub = paths.global_skills_dir() / "mine" / "SKILL.md"
    assert pub.exists() and pub.read_text() == (skills["own"] / "mine" / "SKILL.md").read_text()
    pub.write_text("---\nname: mine\ndescription: changed\n---\nCHANGED\n", encoding="utf-8")
    assert "MINE-BODY" in (skills["own"] / "mine" / "SKILL.md").read_text()
    # 再次发布：重名 → 冲突、不覆盖
    r = client.post(url, json={"confirm": True})
    assert r.json() == {"ok": False, "error": "conflict", "conflict": {"name": "mine", "path": str(paths.global_skills_dir() / "mine")}}
    assert "CHANGED" in pub.read_text()
    # 显式覆盖：成功且留备份
    r = client.post(url, json={"confirm": True, "overwrite": True})
    assert r.json()["ok"] is True and r.json()["overwrote"] is True
    assert "MINE-BODY" in pub.read_text()
    backup = Path(r.json()["backup"])
    assert backup.exists() and "CHANGED" in (backup / "SKILL.md").read_text()
    # 研究员检索：发布后其他角色视图里出现公共副本（scope=global）
    assert _item(client.get("/api/agents/dev/skills").json(), "mine")["scope"] == "global"


def test_publish_preview_flags_sensitive_content_without_echoing_it(client, skills):
    secret = "sk-" + "A1b2C3d4E5f6" * 3
    _write_skill(skills["own"], "leaky", "clean top\n", extra={
        "scripts/run.py": f'API_KEY = "{secret}"\n',
    })
    p = client.post("/api/agents/research/skills/exclusive/leaky/publish/preview").json()
    flags = p["preview"]["sensitive"]
    assert [f["kind"] for f in flags] == ["api_key"]
    assert flags[0]["file"] == "scripts/run.py" and flags[0]["line"] == 1
    assert secret not in json.dumps(p)  # 命中内容不回传


def test_skill_policy_is_not_writable_by_the_model(client, skills):
    """模型没有任何「改技能授权」的工具：技能工具集只有 use/list/install/uninstall。"""
    from ginno_runtime.tools.skill_tools import SKILL_TOOL_NAMES

    assert SKILL_TOOL_NAMES == {"use_skill", "list_skills", "install_skills", "uninstall_skill"}
    routes = {getattr(r, "path", "") for r in client.app.routes}
    assert not any("/skills/policy" in p or "skill_policy" in p for p in routes)


def test_public_skills_listing_is_policy_aware_when_scoped(client, skills):
    """GET /api/skills：不带 agent = 全量（管理页）；带 agent = 同一决策（斜杠菜单/搜索）。"""
    _set = agents_reg.update_agent
    assert {"K", "L"} <= {s["name"] for s in client.get("/api/skills").json()}
    _set("research", {"skill_policy": {"mode": "selected", "refs": [{"scope": "global", "source_id": "local", "name": "K"}], "deny": []}})
    scoped = {s["name"] for s in client.get("/api/skills?agent_id=research").json()}
    assert "K" in scoped and "L" not in scoped
    assert "L" in {s["name"] for s in client.get("/api/skills?agent_id=dev").json()}
    assert "L" in {s["name"] for s in client.get("/api/skills").json()}  # 管理页仍全量
