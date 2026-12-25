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
from conftest import script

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


def test_settings_without_project_context_distinguishes_unverified_from_missing(client, skills, isolated_home):
    """P05-03：设置页不带 project_slug（无项目上下文）时，project 绑定按绑定自报的
    来源核对——来源在 → 不误报失效；来源真没了 → 才进 stale_refs；恢复后 → 警告消失。
    带了别的 project_slug 仍按该上下文判定缺失（见上一用例）。"""
    slug = "proj-y"
    skill_dir = paths.project_skills_dir(slug)
    _write_skill(skill_dir, "K", "PROJECT-K")
    client.put("/api/agents/research/skills", json={"policy": {
        "mode": "selected", "refs": [{"scope": "project", "source_id": slug, "name": "K"}], "deny": []}})
    no_ctx = client.get("/api/agents/research/skills").json()
    assert no_ctx["stale_refs"] == [], no_ctx["stale_refs"]
    assert _item(no_ctx, "K", "project")["status"] == "visible"
    assert "K" in no_ctx["loaded"]["visible"]
    assert _item(no_ctx, "K", "global")["status"] == "shadowed"  # 公共同名 K 被项目版遮蔽，未被换入
    # 来源目录被卸载：无上下文也判定为真实缺失（目录可核对）
    (skill_dir / "K" / "SKILL.md").unlink()
    (skill_dir / "K").rmdir()
    gone = client.get("/api/agents/research/skills").json()
    assert gone["stale_refs"] and gone["stale_refs"][0]["name"] == "K"
    assert "global/local" in gone["stale_refs"][0]["elsewhere"]
    # 恢复：按原引用生效，不再报失效
    _write_skill(skill_dir, "K", "PROJECT-K-2")
    back = client.get("/api/agents/research/skills").json()
    assert back["stale_refs"] == [] and _item(back, "K", "project")["status"] == "visible"
    # 来源 id 不能逃出 projects/ 目录：路径形态的 source_id 被忽略
    client.put("/api/agents/research/skills", json={"policy": {"mode": "selected", "refs": [
        {"scope": "project", "source_id": "../../skills", "name": "K"}], "deny": []}})
    esc = client.get("/api/agents/research/skills").json()
    assert [s["scope"] for s in esc["items"] if s["scope"] == "project"] == []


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


# --------------------------------------------------------------------------- #
# 聊天作用域：GET /api/skills?agent_id/session_id 与权限面板 session_view
# --------------------------------------------------------------------------- #
def _new_session(create_session, **_over) -> str:
    # 普通会话创建需要可用 provider：沿用 conftest 的假模型 create_session。
    return create_session([script(text="ok")], agent_id="dev")


def _names(rows) -> set[str]:
    return {r["name"] for r in rows}


def test_chat_scoped_listing_follows_the_same_decision(client, create_session, skills):
    """斜杠菜单 / 搜索的数据源：带 agent/session 时与运行时同一决策；旧的全量
    调用（设置 → 技能）不变。"""
    full = _names(client.get("/api/skills?project_slug=default").json())
    assert {"K", "L"} <= full and "mine" not in full
    assert {"K", "L"} <= _names(client.get("/api/skills?project_slug=default&agent_id=dev").json())
    agents_reg.update_agent("dev", {"skill_policy": {"mode": "selected", "refs": [
        {"scope": "global", "source_id": "local", "name": "K"}], "deny": []}})
    dev = client.get("/api/skills?project_slug=default&agent_id=dev").json()
    assert "K" in _names(dev) and "L" not in _names(dev)
    # session_id 优先给出会话自身的角色与项目；会话禁用即时生效
    sid = _new_session(create_session)
    assert "K" in _names(client.get(f"/api/skills?session_id={sid}").json())
    assert client.put(f"/api/sessions/{sid}/tool_policy", json={"mode": "custom", "skills_disabled": ["K"]}).json()["ok"]
    scoped = client.get(f"/api/skills?session_id={sid}").json()
    assert "K" not in _names(scoped)  # 禁用后斜杠菜单不再列出（无需等下一轮）
    assert "K" in _names(client.get("/api/skills?project_slug=default").json())  # 设置页全量不受影响


def test_session_view_shows_recoverable_but_never_the_parent_ceiling(client, create_session, skills):
    sid = _new_session(create_session)
    view = client.get(f"/api/skills/session_view?session_id={sid}&project_slug=default").json()
    assert view["ok"] and view["agent_unresolved"] == "" and view["scope"]["agent_id"] == "dev"
    assert {"K", "L"} <= _names(view["skills"]) and view["recoverable"] == []
    # 本会话禁用 K：可恢复
    assert client.put(f"/api/sessions/{sid}/tool_policy", json={"mode": "custom", "skills_disabled": ["K"]}).json()["ok"]
    view = client.get(f"/api/skills/session_view?session_id={sid}").json()
    assert [r["skill"]["name"] for r in view["recoverable"]] == ["K"] and "K" not in _names(view["skills"])
    # 子任务：上限不含 K（父禁用 K 时派发）。子会话自己把 K 写进禁用名单再打开，K 仍是 locked
    child = client.post("/api/sessions", json={
        "project_slug": "default", "workspace": "/tmp/ginno-skill-api", "agent_id": "dev",
        "type": "subagent", "parent_session_id": sid,
    }).json()
    assert child.get("ok", True), child
    cid = child["id"]
    view = client.get(f"/api/skills/session_view?session_id={cid}").json()
    assert "K" not in _names(view["skills"]) and [r["name"] for r in view["recoverable"]] == []
    assert {r["name"]: r["reason"] for r in view["locked"]}["K"] == "cap"
    assert client.put(f"/api/sessions/{cid}/tool_policy", json={"mode": "custom", "skills_disabled": ["K"]}).json()["ok"]
    view = client.get(f"/api/skills/session_view?session_id={cid}").json()
    assert [r["name"] for r in view["recoverable"]] == []  # 父上限：面板不给开关
    assert {r["name"]: r["reason"] for r in view["locked"]}["K"] == "cap"
    assert "L" in _names(view["skills"])
    # P03×P05：个人会话固定一个智能体。客户端传 agent_id 不能把会话切到别的角色——
    # 服务端只用会话自身的可信绑定（见下方 session_identity 测试）。
    agents_reg.update_agent("dev", {"skill_policy": {"mode": "none", "refs": [], "deny": []}})
    view = client.get(f"/api/skills/session_view?session_id={sid}").json()
    assert _names(view["skills"]) <= {"browser"} and {r["name"] for r in view["recoverable"]} == set()
    assert {r["name"]: r["reason"] for r in view["locked"]}["K"] == "agent_none"


def test_session_view_reports_an_unresolvable_agent(client, create_session, skills):
    sid = _new_session(create_session)
    (paths.agents_dir() / "dev.json").unlink()
    assert agents_reg.get_agent("dev") is None
    view = client.get(f"/api/skills/session_view?session_id={sid}").json()
    assert view["agent_unresolved"] == "unknown"
    assert _names(view["skills"]) <= {"browser"}  # 豁免内置单列；其余全部 locked
    assert {r["name"]: r["reason"] for r in view["locked"]}["K"] == "agent_invalid"
    # 斜杠菜单数据源同样不回退全量
    assert _names(client.get(f"/api/skills?session_id={sid}").json()) <= {"browser"}


# --------------------------------------------------------------------------- #
# P03×P05：个人会话固定身份——HTTP 读路径只用服务端可信绑定
# --------------------------------------------------------------------------- #
def _research_views(client, sid: str) -> dict:
    """同一 dev 会话，客户端冒充 research + 别的项目：四个读面一次取齐。"""
    q = f"session_id={sid}&agent_id=research&project_slug=elsewhere"
    return {
        "list": client.get(f"/api/skills?{q}").json(),
        "view": client.get(f"/api/skills/session_view?{q}").json(),
    }


def _no_research_leak(rows) -> None:
    names = {r["name"] if isinstance(r, dict) and "name" in r else r["skill"]["name"] for r in rows}
    assert "mine" not in names, names


def test_session_identity_cannot_be_switched_by_client_params(client, create_session, skills):
    """dev 已把可选技能关成 none；同一 sid 传 agent_id=research 不得读到 research
    的专属 mine / 可恢复项 / 锁定项 / 正文 / 工具；project_slug 同样以会话为准。"""
    _write_skill(paths.project_skills_dir("elsewhere"), "FOREIGN", "FOREIGN-BODY")
    sid = _new_session(create_session)
    trusted = client.get(f"/api/skills/session_view?session_id={sid}").json()
    assert trusted["scope"] == {"agent_id": "dev", "session_id": sid, "project_slug": "default"}
    assert {"K", "L"} <= _names(trusted["skills"]) and "FOREIGN" not in _names(trusted["skills"])
    agents_reg.update_agent("dev", {"skill_policy": {"mode": "none", "refs": [], "deny": []}})

    got = _research_views(client, sid)
    for key, rows in (("list", got["list"]), ("view", got["view"]["skills"])):
        _no_research_leak(rows)
        assert _names(rows) <= {"browser"}, (key, rows)  # dev 的 none 策略仍生效
    view = got["view"]
    assert view["ok"] and view["scope"] == trusted["scope"]  # 回报的是真实绑定，不是客户端冒充的
    assert {r["name"]: r["reason"] for r in view["locked"]}["K"] == "agent_none"
    assert "mine" not in {r["name"] for r in view["locked"]}  # 别人的专属项连灰条都不出现
    assert "FOREIGN" not in {r["name"] for r in view["locked"]}
    assert [r["skill"]["name"] for r in view["recoverable"]] == []
    assert "MINE-BODY" not in json.dumps(got) and "FOREIGN-BODY" not in json.dumps(got)
    assert set(view["ignored_params"]) == {"agent_id", "project_slug"}

    # 合法对照：research 自己的会话读自己的专属技能（不受影响）
    rsid = create_session([script(text="ok")], agent_id="research")
    own = client.get(f"/api/skills/session_view?session_id={rsid}").json()
    assert own["scope"]["agent_id"] == "research" and _item_rows(own["skills"], "mine")
    assert client.get(f"/api/skills?session_id={rsid}").json() and _item_rows(
        client.get(f"/api/skills?session_id={rsid}").json(), "mine")
    # 真实项目目录里的项目技能在会话里可见（会话绑定以服务端为准）
    _write_skill(paths.project_skills_dir("default"), "PROJ-DEV", "PROJ-BODY")
    agents_reg.update_agent("dev", {"skill_policy": {"mode": "inherit", "refs": [], "deny": []}})
    assert "PROJ-DEV" in _names(client.get(f"/api/skills?session_id={sid}&project_slug=elsewhere").json())


def _item_rows(rows, name: str) -> bool:
    return any(r["name"] == name for r in rows)


def test_unknown_session_id_never_falls_back_to_full(client, create_session, skills):
    """无效 / 未知 sid：不得退回全量，也不得借客户端 agent_id 读到别人的清单。
    与 use_skill / 斜杠 / sticky 共用的 SkillScope.for_session 同口径。"""
    from ginno_runtime.skills.loader import SkillLoader
    from ginno_runtime.skills.policy import SkillScope
    from ginno_runtime.commands import resolver
    from ginno_runtime.tools.skill_tools import build_skill_tools

    _write_skill(paths.project_skills_dir("elsewhere"), "FOREIGN", "FOREIGN-BODY")
    bad = "nope-does-not-exist"
    # 豁免内置（browser）沿用单列规则仍在；可选技能一个都不列
    assert _names(client.get(f"/api/skills?session_id={bad}").json()) <= {"browser"}
    assert _names(client.get(f"/api/skills?session_id={bad}&agent_id=research&project_slug=elsewhere").json()) <= {"browser"}
    view = client.get(f"/api/skills/session_view?session_id={bad}&agent_id=research").json()
    assert view["ok"] and _names(view["skills"]) <= {"browser"} and view["recoverable"] == [] and view["locked"] == []
    assert view["ignored_params"] == ["agent_id"]
    assert view["scope"] == {"agent_id": None, "session_id": bad, "project_slug": None}
    assert view["session_unresolved"] == "unknown"
    assert "mine" not in json.dumps(view) and "MINE-BODY" not in json.dumps(view)
    # 已存在但已删除的会话（落盘 meta 也没有）：同样零清单
    sid = _new_session(create_session)
    # 运行时入口同口径：use_skill / 斜杠展开 / sticky 重验都经同一 scope
    scope = SkillScope.for_session(agent_id=None, session_id=bad, project_slug="elsewhere")
    assert scope.session_missing and {s.name for s in SkillLoader(scope=scope).load()} <= {"browser"}
    tools = {t.name for t in build_skill_tools(project_slug="default", session_id=bad, agent_id="research")}
    assert {"use_skill", "list_skills"} <= tools
    listed = next(t for t in build_skill_tools(project_slug="default", session_id=bad, agent_id="research")
                  if t.name == "list_skills")
    # 直接调用工具闭包（不经模型）：未知 sid 下 list_skills 不列任何技能
    res = listed.invoke({"reason": "why"})
    assert isinstance(res, str) and "K" != res.strip() and "mine" not in res and "d-K" not in res, res
    assert "K" not in resolver._user_invocable_skill_names(
        "default", SkillScope.for_session(agent_id=None, session_id=bad))
    assert "K" in resolver._user_invocable_skill_names(
        "default", SkillScope.for_session(agent_id=None, session_id=sid))
    # 正例：合法 sid 的同一入口照常工作
    good = SkillScope.for_session(agent_id=None, session_id=sid)
    assert not good.session_missing and "K" in {s.name for s in SkillLoader(scope=good).load()}
    del sid


def test_session_lookup_error_does_not_expose_skills(client, skills, monkeypatch):
    from ginno_runtime import session_meta

    def broken_index(*args, **kwargs):
        raise OSError("test index unavailable")

    monkeypatch.setattr(session_meta, "_find_meta", broken_index)
    query = "?session_id=missing-index&agent_id=research&project_slug=default"
    assert _names(client.get("/api/skills" + query).json()) <= {"browser"}
    view = client.get("/api/skills/session_view" + query).json()
    assert view["session_unresolved"] == "unknown"
    assert not view["recoverable"] and not view["locked"]
    assert "K" in _names(client.get("/api/skills").json())


def test_no_session_keeps_explicit_draft_target_and_public_management(client, skills):
    """无 sid：公共管理（全量）与显式新建目标（agent_id / project_slug）保持不变。"""
    assert {"K", "L"} <= _names(client.get("/api/skills").json())
    draft = client.get("/api/skills?agent_id=research&project_slug=default").json()
    assert "mine" in _names(draft)  # 新建草稿 @research：看得到 research 的专属技能
    view = client.get("/api/skills/session_view?session_id=&agent_id=research").json()
    assert view["scope"]["agent_id"] == "research" and "mine" in _names(view["skills"])
    assert view.get("ignored_params", []) == [] and view["session_unresolved"] == ""


_SKILLS = "/api/agents/research/skills"
_EXCLUSIVE = _SKILLS + "/exclusive"


def test_policy_revision_matches_snapshot_and_blocks_stale_window(client, skills):
    first = client.get(_SKILLS).json()
    revision = first["agent"]["revision"]
    assert revision == agents_reg.get_agent("research").revision
    saved = client.put(
        _SKILLS, json={"policy": {"mode": "none"}, "expected_revision": revision}
    ).json()["view"]
    assert saved["agent"]["revision"] == revision + 1
    stale = client.put(_SKILLS, json={"policy": first["policy"], "expected_revision": revision})
    assert stale.status_code == 409 and stale.json()["current_revision"] == revision + 1
    assert client.get(_SKILLS).json()["policy"]["mode"] == "none"


def test_exclusive_raw_roundtrip_and_external_change(client, skills):
    path = skills["own"] / "mine" / "SKILL.md"
    raw = "---\r\nname: mine\r\n# keep\r\nmetadata: {foo: bar}\r\ntools: [read_file]\r\n---\r\n\r\nhello  "
    path.write_bytes(raw.encode())
    row = client.get(_SKILLS).json()["exclusive"][0]
    assert row["raw"] == raw and row["body"] == "hello"
    data = {"name": "mine", "body": raw, "expected_revision": row["file_revision"]}
    assert client.post(_EXCLUSIVE, json=data).json()["skill"] == row
    assert path.read_bytes() == raw.encode()
    path.write_bytes(raw.replace("bar", "changed").encode())
    assert client.post(_EXCLUSIVE, json=data).status_code == 409
    assert (
        client.delete(
            _EXCLUSIVE + "/mine", params={"expected_revision": row["file_revision"]}
        ).status_code
        == 409
    )
    assert path.read_bytes() == raw.replace("bar", "changed").encode()


@pytest.mark.parametrize("create", [True, False])
def test_exclusive_two_windows(client, skills, create):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from fastapi.testclient import TestClient

    name = "fresh" if create else "mine"
    revision = client.get(_SKILLS).json()["exclusive"][0]["file_revision"]
    ready = Barrier(2, timeout=10)

    def save(text):
        peer = TestClient(client.app)
        try:
            data = {"name": name, "body": f"---\nname: {name}\n---\n{text}"}
            if not create:
                data["expected_revision"] = revision
            ready.wait()
            return peer.post(_EXCLUSIVE, json=data)
        finally:
            peer.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(save, ["first", "second"]))
    assert sorted(r.status_code for r in results) == [200, 409]
    winner = next(r.json()["skill"] for r in results if r.status_code == 200)
    assert (skills["own"] / name / "SKILL.md").read_bytes() == winner["raw"].encode()


def test_archived_skills_read_only(client, skills):
    row = client.get(_SKILLS).json()["exclusive"][0]
    agents_reg.archive_agent("research")
    assert client.get(_SKILLS).json()["exclusive"] == [row]
    for response in [
        client.put(_SKILLS, json={"policy": {"mode": "none"}}),
        client.post(_EXCLUSIVE, json={"name": "new", "body": "---\nname: new\n---\nnew"}),
        client.post(
            _EXCLUSIVE,
            json={
                "name": "mine",
                "body": row["raw"] + "edit",
                "expected_revision": row["file_revision"],
            },
        ),
        client.post(_EXCLUSIVE + "/mine/publish/preview"),
        client.post(_EXCLUSIVE + "/mine/publish", json={"confirm": True}),
        client.delete(_EXCLUSIVE + "/mine"),
    ]:
        assert response.status_code == 409 and response.json()["code"] == "AGENT_ARCHIVED"
    assert client.get(_SKILLS).json()["exclusive"] == [row]
    assert not (paths.global_skills_dir() / "mine").exists()


def test_publish_rechecks_preview(client, skills):
    url = _EXCLUSIVE + "/mine/publish"
    preview = client.post(url + "/preview").json()["preview"]
    (skills["own"] / "mine" / "extra.txt").write_text("added")
    response = client.post(url, json={"confirm": True, "expected_tree": preview["tree"]["digest"]})
    assert response.status_code == 409 and response.json()["code"] == "PUBLISH_CHANGED"
    assert not (paths.global_skills_dir() / "mine").exists()


def test_policy_response_revision_survives_concurrent_update(client, skills, monkeypatch):
    from ginno_runtime.api import agent_skills

    async def concurrent_save(event, payload):
        if event == "agents.changed":
            agents_reg.update_agent("research", {"skill_policy": {"mode": "inherit"}})

    monkeypatch.setattr(agent_skills, "_push_global_event", concurrent_save)
    revision = client.get(_SKILLS).json()["agent"]["revision"]
    saved = client.put(
        _SKILLS, json={"policy": {"mode": "none"}, "expected_revision": revision}
    ).json()
    assert saved["policy"] == saved["view"]["policy"] and saved["policy"]["mode"] == "none"
    assert saved["view"]["agent"]["revision"] == revision + 1
    current = client.get(_SKILLS).json()
    assert current["agent"]["revision"] == revision + 2 and current["policy"]["mode"] == "inherit"


def test_publish_rechecks_public_copy(client, skills):
    url = _EXCLUSIVE + "/mine/publish"
    assert client.post(url, json={"confirm": True}).json()["ok"]
    preview = client.post(url + "/preview").json()["preview"]
    public = paths.global_skills_dir() / "mine" / "SKILL.md"
    public.write_bytes(b"changed")
    response = client.post(
        url,
        json={
            "confirm": True,
            "overwrite": True,
            "expected_target": preview["conflict"]["tree_digest"],
        },
    )
    assert response.status_code == 409 and public.read_bytes() == b"changed"


@pytest.mark.parametrize("restore", [False, True])
def test_archive_state_serializes_with_exclusive_write(client, skills, monkeypatch, restore):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from ginno_runtime.agents import registry

    if restore:
        agents_reg.archive_agent("research")
    change = registry.restore_agent if restore else registry.archive_agent
    entered = Event()
    lock = registry._UPDATE_LOCK

    class ObservedLock:
        def __enter__(self):
            entered.set()
            lock.acquire()

        def __exit__(self, *args):
            lock.release()

    monkeypatch.setattr(registry, "_UPDATE_LOCK", ObservedLock())
    with ThreadPoolExecutor(max_workers=1) as pool:
        with lock:
            pending = pool.submit(change, "research")
            assert entered.wait(3)
            assert not pending.done()
        assert bool(pending.result(timeout=5).archived_at) is not restore
