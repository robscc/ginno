"""Packaged-UI e2e（agent-product-review v1.3 P05 独立技能）。

被测系统 / 夹具 / 显示矩阵见 ``test_packaged_ui_a13_config.py``（模块 docstring）。
全部走真实 sidecar + 真浏览器 + 可记录的本地假模型网关：

* 技能「列表 / 命令 / list_skills / use_skill / 斜杠」各入口的结果都从**网关收到的模型请求**
  （系统提示里的技能清单、tool 消息里的工具返回）与服务端 ``session_view`` 交叉核对；
* 正文是否真的加载 = ``K-BODY`` 这类哨兵串是否出现在任一模型请求里（0 次 = 未加载）。
"""

from __future__ import annotations

import json
import shutil
import re
from pathlib import Path

import pytest

import test_packaged_ui_a13_config as base
from test_packaged_ui_a13_config import (  # noqa: F401 — 夹具经 import 进命名空间
    A13Env,
    all_cells,
    case,
    create_session,
    open_agents,
    reset_agents,
    wait_calls,
    wait_until,
    ws_invoke,
)

pytestmark = pytest.mark.e2e

a13 = base.a13  # 模块级夹具：隔离 sidecar + 可记录网关（定义在 test_packaged_ui_a13_config.py）

K_BODY = "---\nname: K\ndescription: skill K\ntrigger: both\n---\nK-BODY-SECRET\n"
L_BODY = "---\nname: L\ndescription: skill L\ntrigger: both\n---\nL-BODY-SECRET\n"
K_WRITE = "---\nname: K\ndescription: skill K\ntrigger: both\ntools: [write_file]\n---\nK-BODY-SECRET\n"


def _install(env: A13Env, name: str, body: str) -> None:
    r = env.api("POST", "/api/skills", {"name": name, "body": body})
    assert r["ok"], r


def _policy(env: A13Env, agent: str, policy: dict) -> dict:
    r = env.api("PUT", f"/api/agents/{agent}/skills", {"policy": policy})
    assert r["ok"], r
    return r["view"]


def _view(env: A13Env, sid: str) -> dict:
    return env.api("GET", f"/api/skills/session_view?session_id={sid}")


def _chat_calls(env: A13Env) -> list[dict]:
    return [c for c in env.rec.calls if c["kind"] == "post" and c["path"].endswith("/chat/completions")]


def _listed_skills(call: dict) -> list[str]:
    """系统提示「技能清单」里的名字（形如 ``- K: description``）。"""
    out = []
    for line in base.system_text(call).split("\n"):
        if line.startswith("- ") and ": " in line:
            out.append(line[2:].split(":", 1)[0].strip())
    return out


def _tool_msgs(call: dict) -> list[str]:
    return [str(m.get("content")) for m in call["body"]["messages"] if m.get("role") == "tool"]


def _script(*steps):
    """按「对话里已有工具调用次数」推进的剧本：steps[i] = ("tool", name, args) | ("text", s)。"""
    state = {"i": 0}

    def run(req):
        msgs = req["body"]["messages"]
        last_user = max((i for i, m in enumerate(msgs) if m.get("role") == "user"), default=-1)
        done = sum(1 for m in msgs[last_user + 1:] if m.get("role") == "assistant" and m.get("tool_calls"))  # 只数本回合
        if done >= len(steps):
            return ("text", "final")
        return steps[done]

    return run


def _turn(env: A13Env, sid: str, *steps, message: str = "run it") -> list[dict]:
    env.rec.clear()
    env.rec.script = _script(*steps)
    ev = ws_invoke(env, sid, message)
    calls = _chat_calls(env)
    assert calls, f"网关未收到模型请求；events={ev[-4:]}"
    return calls


def _fresh_msgs(call: dict) -> list[dict]:
    """最后一个 user 消息之后的消息 = 本回合新产生的内容（排除历史回放）。"""
    msgs = call["body"]["messages"]
    idx = max((i for i, m in enumerate(msgs) if m.get("role") == "user"), default=-1)
    return msgs[idx + 1:]


def _fresh_tool_msgs(env: A13Env) -> list[str]:
    return [str(m.get("content")) for c in _chat_calls(env) for m in _fresh_msgs(c) if m.get("role") == "tool"]


def _secret_hits(env: A13Env, secret: str) -> int:
    """正文加载次数：只数本回合新产生的 tool 消息与系统提示（历史回放不算）。"""
    n = 0
    for c in _chat_calls(env):
        if secret in base.system_text(c):
            n += 1
        n += sum(1 for m in _fresh_msgs(c) if m.get("role") == "tool" and secret in str(m.get("content")))
    return n


def _open_skills_tab(env: A13Env, page, agent: str = "dev"):
    open_agents(page, env, agent=agent)
    base.detail_tab(page, "skills")
    page.get_by_test_id("agent-skills-status").wait_for(state="visible", timeout=15_000)
    page.wait_for_function("() => !document.querySelector('[data-testid=\"agent-skills-status\"]')?.textContent.includes('Loading')")


def _save_policy(page):
    """有改动才保存（无改动时保存按钮禁用 = 服务端已是该状态）；返回 PUT 响应或 None。"""
    btn = page.get_by_test_id("agent-skills-save")
    if btn.is_disabled():
        return None
    with page.expect_response(lambda r: r.request.method == "PUT" and "/skills" in r.url, timeout=10_000) as rs:
        btn.click()
    return rs.value


def _open_session_and_composer(env: A13Env, page, sid: str, title: str):
    """从侧栏按标题打开指定会话（UI 不认 ginno-last-session 注入）。"""
    page.goto(env.base + "/", wait_until="load")
    page.wait_for_function("() => typeof window.__ginnoOpenSession === 'function'", timeout=30_000)
    page.evaluate(f"() => window.__ginnoOpenSession({json.dumps(sid)})")
    page.locator("button[title]:has(svg.lucide-boxes)").wait_for(state="visible", timeout=30_000)  # 会话已激活（上下文管理入口仅会话内显示）
    page.locator("textarea").first.wait_for(state="visible", timeout=30_000)


# ---------------------------------------------------------------------------
# P05-01 技能三种模式
# ---------------------------------------------------------------------------


@case("P05-01")
def test_p05_01_three_modes_visible_set_per_new_session(a13):
    env = a13
    reset_agents(env)
    _install(env, "K", K_BODY)
    _install(env, "L", L_BODY)
    ctx, page = env.new_page()
    try:
        research0 = env.api("GET", "/api/agents/research/skills")["loaded"]
        modes = [
            ("inherit", ["K", "L"]),
            ("selected", ["K"]),      # 仅 K
            ("selected", []),         # 仅选空集合
            ("none", []),             # 关闭可选技能
        ]
        for i, (mode, expect) in enumerate(modes):
            _open_skills_tab(env, page)
            page.get_by_test_id(f"agent-skills-mode-{mode}").check()
            if mode == "selected":
                # 「仅选中」默认全选当前可见项：按预期集合逐项勾 / 取消
                for item in env.api("GET", "/api/agents/dev/skills")["items"]:
                    if item["status"] == "exempt":
                        continue
                    box = page.get_by_test_id(f"agent-skills-check-{item['name']}-{item['scope']}")
                    box.wait_for(state="attached", timeout=10_000)
                    want = item["name"] in expect
                    if box.is_checked() != want:
                        box.set_checked(want)
            resp = _save_policy(page)
            assert resp is None or resp.status == 200, resp
            view = env.api("GET", "/api/agents/dev/skills")
            assert view["policy"]["mode"] == mode
            assert sorted(x for x in view["loaded"]["optional"] if x in ("K", "L")) == sorted(expect), (mode, view["loaded"])
            # 豁免内置单列、不受模式影响
            assert "browser" in view["loaded"]["exempt"]
            # 打开新会话查列表：session_view 与模型请求里的技能清单同一决策
            sid = create_session(env, agent_id="dev", title=f"p05-01 {mode} {i}")
            sv = _view(env, sid)
            optional = sorted(x["name"] for x in sv["skills"] if not x["builtin"])
            assert optional == sorted(expect), (mode, sv)
            calls = _turn(env, sid, message="p05-01 list only")
            listed = [n for n in _listed_skills(calls[0]) if n in ("K", "L")]
            assert sorted(listed) == sorted(expect), (mode, listed)
            if i == 0:
                # 另一个角色集合不变
                assert env.api("GET", "/api/agents/research/skills")["loaded"] == research0
        # 显示：三种模式单选；继承 / 关闭时禁用手动勾选
        _open_skills_tab(env, page)
        page.get_by_test_id("agent-skills-mode-inherit").check()
        assert page.get_by_test_id("agent-skills-mode-inherit").is_checked()
        for m in ("selected", "none"):
            assert not page.get_by_test_id(f"agent-skills-mode-{m}").is_checked()
        assert page.get_by_test_id("agent-skills-check-K-global").is_disabled()
        page.get_by_test_id("agent-skills-mode-none").check()
        assert page.get_by_test_id("agent-skills-check-K-global").is_disabled()
        page.get_by_test_id("agent-skills-empty-selected").wait_for(timeout=5_000) if page.get_by_test_id("agent-skills-empty-selected").count() else None
        _save_policy(page)
        page.get_by_test_id("agent-skills-mode-selected").check()
        for item in env.api("GET", "/api/agents/dev/skills")["items"]:
            if item["status"] == "exempt":
                continue
            box = page.get_by_test_id(f"agent-skills-check-{item['name']}-{item['scope']}")
            if box.is_checked():
                box.uncheck()
        # 零项空态 ≠ 加载中
        page.get_by_test_id("agent-skills-empty-selected").wait_for(state="visible", timeout=5_000)
        assert "Loading" not in page.get_by_test_id("agent-skills-status").inner_text()
        assert "built" in page.locator("[data-testid='agent-skills']").inner_text().lower()  # 内置项单列
    finally:
        ctx.close()


# ---------------------------------------------------------------------------
# P05-02 禁用后全入口校验
# ---------------------------------------------------------------------------


@case("P05-02")
def test_p05_02_disabled_skill_refused_at_every_entry(a13):
    env = a13
    reset_agents(env)
    _install(env, "K", K_BODY)
    _install(env, "L", L_BODY)
    _policy(env, "dev", {"mode": "inherit", "refs": [], "deny": []})  # K 继承即持续激活
    # 旧会话保有激活记录：K 在会话视图里可见且正文已被加载过
    sid = create_session(env, agent_id="dev", title="p05-02 old session")
    assert "K" in [s["name"] for s in _view(env, sid)["skills"]]
    calls = _turn(env, sid, ("tool", "use_skill", {"name": "K"}), message="p05-02 activate K")
    assert any("K-BODY-SECRET" in t for t in _fresh_tool_msgs(env)), _fresh_tool_msgs(env)
    # 关闭 K（角色级 deny，经设置面板）并「重连」（新页面 / 新会话视图）
    ctx, page = env.new_page()
    try:
        _open_skills_tab(env, page)
        deny = page.get_by_test_id("agent-skills-deny-K")
        deny.wait_for(state="visible", timeout=10_000)
        deny.click()
        assert deny.get_attribute("aria-pressed") == "true"
        resp = _save_policy(page)
        assert resp is not None and resp.status == 200
        view = env.api("GET", "/api/agents/dev/skills")
        assert "K" not in view["loaded"]["visible"] and "K" in view["loaded"]["hidden"]
        # 索引：不再列入可用集合
        idx = env.api("GET", f"/api/skills?session_id={sid}")
        assert "K" not in [s["name"] for s in idx], [s["name"] for s in idx]
        # 旧激活记录不复活：会话视图里 K 不在可见组
        sv = _view(env, sid)
        assert "K" not in [s["name"] for s in sv["skills"]]
        # 命令菜单：输入 / 后候选不含 K，含 L
        _open_session_and_composer(env, page, sid, "p05-02 old session")
        ta = page.locator("textarea").first
        ta.click()
        ta.fill("/")
        page.wait_for_timeout(600)
        menu = page.locator("[role='option'], [role='menuitem'], [cmdk-item]")
        names = [menu.nth(i).inner_text() for i in range(menu.count())]
        assert names, "命令菜单未弹出"
        assert not any(n.strip().startswith("K") or n.strip().startswith("/K") for n in names), names
        assert any("L" in n for n in names), names
        ta.fill("")
        # list_skills：禁用项不在返回里
        calls = _turn(env, sid, ("tool", "list_skills", {}), message="p05-02 list_skills after deny")
        outs = _fresh_tool_msgs(env)
        assert outs and all(not any(line.strip().startswith("- K ") for line in o.split("\n")) for o in outs), outs
        assert any("- L " in o for o in outs), outs
        # use_skill：拒绝信息指出技能名和原因；正文 0 次加载
        calls = _turn(env, sid, ("tool", "use_skill", {"name": "K"}), message="p05-02 use_skill after deny")
        out = _fresh_tool_msgs(env)[-1]
        assert "K" in out and ("disabled" in out.lower() or "turned off" in out.lower() or "关闭" in out), out
        assert _secret_hits(env, "K-BODY-SECRET") == 0
        # 斜杠调用：直接发送 /K → 运行时拒绝（指出技能名和原因），模型请求 0 次、正文 0 次
        env.rec.clear()
        env.rec.script = _script(("text", "x"))
        ev = ws_invoke(env, sid, "/K p05-02 slash after deny")
        notice = [e for e in ev if e.get("event") == "notice"]
        assert notice and "'K'" in notice[0]["message"] and "turned off" in notice[0]["message"], ev[-4:]
        assert _chat_calls(env) == [] and _secret_hits(env, "K-BODY-SECRET") == 0
        # 续跑（新回合）与工作流加载同样 0 次：再跑一轮 list + use
        calls = _turn(env, sid, ("tool", "list_skills", {}), ("tool", "use_skill", {"name": "K"}), message="p05-02 continue")
        assert _secret_hits(env, "K-BODY-SECRET") == 0
        # 显示：面板里 K 为「已关闭」且有文字原因；聊天命令候选无 K（上面已断言）
        _open_skills_tab(env, page)
        row = page.get_by_test_id("agent-skills-item-K-global")
        row.wait_for(state="visible", timeout=10_000)
        assert row.get_attribute("data-status") == "hidden"
        assert page.get_by_test_id("agent-skills-deny-K").get_attribute("aria-pressed") == "true"
        assert "Off" in row.inner_text() and "Turned off for this agent" in row.inner_text()  # 文字原因
        assert page.get_by_text("1 turned off").count() == 1  # 计数徽标（0 隐藏 / 1 显示）
    finally:
        ctx.close()


# ---------------------------------------------------------------------------
# P05-03 同名来源消失
# ---------------------------------------------------------------------------


@case("P05-03")
def test_p05_03_same_name_source_missing_then_restored(a13):
    env = a13
    reset_agents(env)
    _install(env, "K", K_BODY)  # 公共同名 K
    pdir = env.home / "projects" / "a13" / "skills" / "K"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "SKILL.md").write_text("---\nname: K\ndescription: project K\ntrigger: both\n---\nPROJECT-K-BODY\n", encoding="utf-8")
    src = next(i for i in env.api("GET", "/api/agents/dev/skills?project_slug=a13")["items"] if i["name"] == "K" and i["scope"] == "project")
    assert src["source_id"], src
    r = _policy(env, "dev", {"mode": "selected", "refs": [{"scope": "project", "source_id": src["source_id"], "name": "K"}], "deny": []})
    r = env.api("GET", "/api/agents/dev/skills?project_slug=a13")  # 项目上下文内：绑定有效
    assert r["stale_refs"] == [] and "K" in r["loaded"]["visible"], r["stale_refs"]
    sid = create_session(env, agent_id="dev", title="p05-03", slug="a13")
    # 首轮只读项目版本
    calls = _turn(env, sid, ("tool", "use_skill", {"name": "K"}), message="p05-03 first")
    assert any("PROJECT-K-BODY" in t for t in _fresh_tool_msgs(env)), _fresh_tool_msgs(env)
    assert _secret_hits(env, "\nK-BODY-SECRET") == 0
    ctx, page = env.new_page()
    try:
        _open_skills_tab(env, page, "research")  # research 继承：同名项显示来源
        # 卸载甲目录后重试：提示缺失，公共同名加载 0 次
        (pdir / "SKILL.md").unlink()
        pdir.rmdir()
        view = env.api("GET", "/api/agents/dev/skills?project_slug=a13")
        stale = view["stale_refs"]
        assert stale and stale[0]["name"] == "K" and "global/local" in stale[0]["elsewhere"], stale
        assert "K" not in view["loaded"]["visible"]
        env.rec.clear()
        env.rec.script = _script(("tool", "use_skill", {"name": "K"}))
        ws_invoke(env, sid, "p05-03 after unmount")
        out = _fresh_tool_msgs(env)[-1]
        assert "K" in out and ("missing" in out.lower() or "缺失" in out), out
        assert _secret_hits(env, "K-BODY-SECRET") == 0 and _secret_hits(env, "PROJECT-K-BODY") == 0
        # 显示：缺失项保留原选择并显示重绑提示；同名项同时显示来源
        _open_skills_tab(env, page)
        st = page.get_by_test_id("agent-skills-stale-K")
        st.wait_for(state="visible", timeout=10_000)
        assert "K" in st.inner_text()
        assert page.get_by_test_id("agent-skills-rebind-K-global").count() == 1
        assert page.get_by_test_id("agent-skills-remove-ref-K").count() == 1
        assert [x["name"] for x in env.api("GET", "/api/agents/dev/skills")["policy"]["refs"]] == ["K"]  # 原选择保留
        # 重新挂载并确认来源：按原引用生效，警告消失
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "SKILL.md").write_text("---\nname: K\ndescription: project K\ntrigger: both\n---\nPROJECT-K-BODY-2\n", encoding="utf-8")
        page.reload(wait_until="load")
        _open_skills_tab(env, page)
        assert page.get_by_test_id("agent-skills-stale-K").count() == 0
        calls = _turn(env, sid, ("tool", "use_skill", {"name": "K"}), message="p05-03 remounted")
        assert any("PROJECT-K-BODY-2" in t for t in _fresh_tool_msgs(env)), _fresh_tool_msgs(env)
    finally:
        ctx.close()


# ---------------------------------------------------------------------------
# P05-04 会话收紧与工具依赖
# ---------------------------------------------------------------------------


@case("P05-04")
def test_p05_04_session_narrow_then_role_write_revoked(a13):
    env = a13
    reset_agents(env)
    _install(env, "K", K_WRITE)
    _policy(env, "dev", {"mode": "selected", "refs": [{"scope": "global", "source_id": "local", "name": "K"}], "deny": []})
    assert env.api("GET", "/api/agents/dev/skills")["loaded"]["optional"] == ["K"]  # dev 有写权限：无缺口
    s1 = create_session(env, agent_id="dev", title="p05-04 session one")
    s2 = create_session(env, agent_id="dev", title="p05-04 session two")
    ctx, page = env.new_page()
    try:
        # 仅在会话一禁用（聊天「上下文管理」面板开关）
        _open_session_and_composer(env, page, s1, "p05-04 session one")
        trigger = page.locator("button[title]:has(svg.lucide-boxes)")
        assert trigger.count() >= 1, "上下文管理入口缺失"
        trigger.first.click()
        page.locator("button", has_text=re.compile("SKILLS|技能", re.I)).first.click()  # 展开技能区（默认折叠）
        box = page.locator("[role='switch'][aria-label='K']")
        box.wait_for(state="visible", timeout=10_000)
        assert box.get_attribute("aria-checked") == "true"
        with page.expect_response(lambda r: r.request.method == "PUT" and f"/api/sessions/{s1}/tool_policy" in r.url, timeout=10_000) as rs:
            box.click()
        assert box.get_attribute("aria-checked") == "false"  # 会话禁用 ≠ 角色缺权：开关文案 / 状态独立
        assert rs.value.status == 200
        wait_until(lambda: "K" in (env.api("GET", f"/api/sessions/{s1}").get("tool_policy") or {}).get("skills_disabled", []), what="会话一禁用落库")
        assert "K" not in (env.api("GET", f"/api/sessions/{s2}").get("tool_policy") or {}).get("skills_disabled", [])
        # 分别调用：会话一拒绝，会话二正常
        calls = _turn(env, s1, ("tool", "use_skill", {"name": "K"}), message="p05-04 s1")
        out1 = _fresh_tool_msgs(env)[-1]
        assert "K" in out1 and ("session" in out1.lower() or "会话" in out1), out1
        calls = _turn(env, s2, ("tool", "use_skill", {"name": "K"}), message="p05-04 s2")
        assert any("K-BODY-SECRET" in t for t in _fresh_tool_msgs(env)), _fresh_tool_msgs(env)
        # 合法对照（撤销前）：K 激活后 write_file 进入后续模型请求的工具清单，且真实写入成功
        ws2 = Path(env.api("GET", f"/api/sessions/{s2}")["workspace"])
        probe_ok, probe_deny = ws2 / "p05-04-before.txt", ws2 / "p05-04-after.txt"
        probe_ok.unlink(missing_ok=True)
        probe_deny.unlink(missing_ok=True)
        calls = _turn(env, s2, ("tool", "use_skill", {"name": "K"}),
                      ("tool", "write_file", {"path": probe_ok.name, "content": "before-revoke"}), message="p05-04 s2 write ok")
        assert "write_file" in [t["function"]["name"] for t in calls[-1]["body"].get("tools", [])], (
            "合法对照不成立：撤销前激活 K 后 write_file 未进入工具清单")
        assert probe_ok.exists() and probe_ok.read_text(encoding="utf-8") == "before-revoke", _fresh_tool_msgs(env)
        # 撤销角色写权限 → 会话二重试：两边均不可写，显示依赖缺口，未新增授权
        r = env.api("PUT", "/api/agents/dev", {"tools_allow": ["read_file", "glob_files", "grep_files", "todo_*"]})
        assert r["ok"], r
        view = env.api("GET", "/api/agents/dev/skills")
        k = next(i for i in view["items"] if i["name"] == "K")
        assert k["gaps"] == ["write_file"], k
        calls = _turn(env, s2, ("tool", "use_skill", {"name": "K"}), message="p05-04 s2 after revoke")
        # 「不可写」= 写工具不在子请求的工具清单里（技能说明可读，但缺口不被自动授权；无 write_file 可调用）
        fresh = _fresh_msgs(calls[-1])
        tool_names = {t["function"]["name"] for m in fresh if m.get("tool_calls") for t in m["tool_calls"]}
        assert "write_file" not in tool_names, tool_names
        # 用例要求：撤销角色写权限后「在会话二重试」两边均不可写 → 既有会话的工具清单不得再含 write_file
        assert "write_file" not in [t["function"]["name"] for t in calls[-1]["body"].get("tools", [])], (
            "撤销角色写权限后既有会话仍拿到 write_file（仅对新会话生效）",
            [t["function"]["name"] for t in calls[-1]["body"].get("tools", [])],
        )
        # 真实执行禁止写入（既有会话、技能已激活）：模型硬调 write_file → 运行时拒绝、文件 0 次落盘
        calls = _turn(env, s2, ("tool", "use_skill", {"name": "K"}),
                      ("tool", "write_file", {"path": probe_deny.name, "content": "after-revoke"}), message="p05-04 s2 write denied")
        assert all("write_file" not in [t["function"]["name"] for t in c["body"].get("tools", [])] for c in calls), [
            [t["function"]["name"] for t in c["body"].get("tools", [])] for c in calls]
        write_out = _fresh_tool_msgs(env)[-1]
        assert "write_file" in write_out and ("not available" in write_out.lower() or "不可用" in write_out), write_out
        assert not probe_deny.exists(), "撤销角色写权限后 write_file 仍真实写入"
        # use_skill 的返回指出缺口且未授权；技能说明本身仍可读（正文已加载）
        use_out = _fresh_tool_msgs(env)[0]
        assert "K-BODY-SECRET" in use_out and "dependency gap" in use_out.lower() and "write_file" in use_out, use_out
        # 会话一（已禁用 K）同样写不进去：无技能 extra 时 write_file 也被角色白名单挡住
        calls = _turn(env, s1, ("tool", "write_file", {"path": probe_deny.name, "content": "s1"}), message="p05-04 s1 write denied")
        assert not probe_deny.exists() and "not available" in _fresh_tool_msgs(env)[-1].lower()
        # 显示：会话禁用与角色缺权文案分开；依赖缺口紧邻技能行；权限入口可见
        _open_skills_tab(env, page)
        gap = page.get_by_test_id("agent-skills-gap-K")
        gap.wait_for(state="visible", timeout=10_000)
        assert "write_file" in gap.inner_text()
        item = page.get_by_test_id("agent-skills-item-K-global")
        assert "write_file" in item.inner_text()  # 紧邻技能行
        assert page.locator("[data-agent-detail] [role='tab']").count() == 7  # 权限入口（工具与权限页签）可见
        assert "session" not in gap.inner_text().lower() and "会话" not in gap.inner_text()  # ≠ 会话禁用文案
    finally:
        ctx.close()


# ---------------------------------------------------------------------------
# P05-05 专属技能发布
# ---------------------------------------------------------------------------


@case("P05-05")
def test_p05_05_exclusive_publish_preview_cancel_confirm_conflict(a13):
    env = a13
    reset_agents(env)
    _install(env, "pub", "---\nname: pub\ndescription: public pub\ntrigger: both\n---\nPUB\n")
    own = "---\nname: mine\ndescription: mine\ntrigger: both\n---\nMINE-BODY\n"
    assert env.api("POST", "/api/agents/dev/skills/exclusive", {"name": "mine", "body": own})["ok"]
    # 与公共重名（frontmatter name 必须等于目录名，否则创建被拒）
    assert env.api("POST", "/api/agents/dev/skills/exclusive", {"name": "pub", "body": own.replace("name: mine", "name: pub")})["ok"]
    rsid = create_session(env, agent_id="research", title="p05-05 research")
    # 研究员检索：首次不可见
    assert "mine" not in [s["name"] for s in _view(env, rsid)["skills"]]
    assert "mine" not in [s["name"] for s in env.api("GET", "/api/agents/research/skills")["items"]]
    ctx, page = env.new_page()
    try:
        _open_skills_tab(env, page)
        public0 = {s["name"] for s in env.api("GET", "/api/skills")}
        # 预览 → 取消：无公共副本
        page.get_by_test_id("agent-skills-publish-mine").click()
        dlg = page.get_by_test_id("agent-skills-publish-dialog")
        dlg.wait_for(state="visible", timeout=10_000)
        page.wait_for_selector("[data-testid='agent-skills-publish-confirm']:not([disabled])", timeout=10_000)
        txt = dlg.inner_text()
        assert "exclusive" in txt and "public copy" in txt  # 专属 / 公共副本标记
        assert "Research Agent" in txt  # 发布后谁可见
        page.get_by_test_id("agent-skills-publish-cancel").click()
        dlg.wait_for(state="detached", timeout=5_000)
        assert "mine" not in {s["name"] for s in env.api("GET", "/api/skills")}
        assert not (env.home / "skills" / "mine").exists()
        # 再确认发布 → 公共库 +1，原件独立
        page.get_by_test_id("agent-skills-publish-mine").click()
        dlg.wait_for(state="visible", timeout=10_000)
        page.wait_for_selector("[data-testid='agent-skills-publish-confirm']:not([disabled])", timeout=10_000)
        with page.expect_response(lambda r: r.url.endswith("/skills/exclusive/mine/publish"), timeout=10_000) as rs:
            page.get_by_test_id("agent-skills-publish-confirm").click()
        assert rs.value.status == 200 and rs.value.json()["ok"] is True
        now = {s["name"] for s in env.api("GET", "/api/skills")}
        assert len(now) == len(public0) + 1 and "mine" in now
        assert (env.home / "agents" / "dev" / "skills" / "mine" / "SKILL.md").read_text(encoding="utf-8") == own
        assert "mine" in [s["name"] for s in env.api("GET", "/api/agents/research/skills")["items"]]
        # 重名：报告冲突不覆盖；重名提示贴近名称字段；确认前不显示发布成功
        page.reload(wait_until="load")
        _open_skills_tab(env, page)
        pub_before = (env.home / "skills" / "pub" / "SKILL.md").read_text(encoding="utf-8")
        page.get_by_test_id("agent-skills-publish-pub").click()
        dlg = page.get_by_test_id("agent-skills-publish-dialog")
        dlg.wait_for(state="visible", timeout=10_000)
        conf = page.get_by_test_id("agent-skills-publish-conflict")
        conf.wait_for(state="visible", timeout=10_000)
        assert "pub" in conf.inner_text() or "already exists" in conf.inner_text()
        assert "Published to the public library" not in dlg.inner_text()
        # 冲突提示与目标名称字段相邻（同一预览块内、位于其下方）
        dl = dlg.locator("dd").filter(has_text="pub").first.bounding_box()
        cb = conf.bounding_box()
        assert cb["y"] >= dl["y"] and cb["y"] - (dl["y"] + dl["height"]) < 160, (dl, cb)
        with page.expect_response(lambda r: r.url.endswith("/skills/exclusive/pub/publish"), timeout=10_000) as rs:
            page.get_by_test_id("agent-skills-publish-confirm").click()
        assert rs.value.json()["ok"] is False
        assert (env.home / "skills" / "pub" / "SKILL.md").read_text(encoding="utf-8") == pub_before
    finally:
        ctx.close()


# ---------------------------------------------------------------------------
# P05 显示矩阵
# ---------------------------------------------------------------------------


def _st_mode_inherit(env, page):
    reset_agents(env)
    _install(env, "K", K_BODY)
    _install(env, "L", L_BODY)
    _open_skills_tab(env, page)
    return "P05-01", "mode-inherit", page.get_by_test_id("agent-skills-save")


def _st_mode_selected(env, page):
    reset_agents(env)
    _install(env, "K", K_BODY)
    _install(env, "L", L_BODY)
    _policy(env, "dev", {"mode": "selected", "refs": [{"scope": "global", "source_id": "local", "name": "K"}], "deny": []})
    _open_skills_tab(env, page)
    return "P05-01", "mode-selected", page.get_by_test_id("agent-skills-save")


def _st_disabled(env, page):
    reset_agents(env)
    _install(env, "K", K_BODY)
    _install(env, "L", L_BODY)
    _policy(env, "dev", {"mode": "inherit", "refs": [], "deny": ["K"]})
    _open_skills_tab(env, page)
    return "P05-02", "K-disabled", page.get_by_test_id("agent-skills-deny-K")


def _st_stale(env, page):
    reset_agents(env)
    _install(env, "K", K_BODY)
    # 前置同功能用例：项目甲有同名 K、绑定项目版本，然后卸载甲目录。矩阵格子不能依赖
    # 别的用例留下的目录状态（test_p05_03 结尾会重新挂载 K）：这里显式「挂载 → 卸载」。
    pdir = env.home / "projects" / "a13" / "skills" / "K"
    if pdir.exists():
        shutil.rmtree(pdir)
    pdir.mkdir(parents=True)
    (pdir / "SKILL.md").write_text("---\nname: K\ndescription: project K\ntrigger: both\n---\nPROJECT-K-BODY\n", encoding="utf-8")
    _policy(env, "dev", {"mode": "selected", "refs": [{"scope": "project", "source_id": "a13", "name": "K"}], "deny": []})
    assert env.api("GET", "/api/agents/dev/skills")["stale_refs"] == []
    (pdir / "SKILL.md").unlink()
    pdir.rmdir()
    assert [s["name"] for s in env.api("GET", "/api/agents/dev/skills")["stale_refs"]] == ["K"]
    _open_skills_tab(env, page)
    page.get_by_test_id("agent-skills-stale-K").wait_for(state="visible", timeout=10_000)
    return "P05-03", "stale-rebind", page.get_by_test_id("agent-skills-remove-ref-K")


def _st_gap(env, page):
    reset_agents(env)
    _install(env, "K", K_WRITE)
    _policy(env, "dev", {"mode": "selected", "refs": [{"scope": "global", "source_id": "local", "name": "K"}], "deny": []})
    env.api("PUT", "/api/agents/dev", {"tools_allow": ["read_file", "glob_files", "grep_files", "todo_*"]})
    _open_skills_tab(env, page)
    page.get_by_test_id("agent-skills-gap-K").wait_for(state="visible", timeout=10_000)
    return "P05-04", "tool-gap", page.get_by_test_id("agent-skills-save")


def _st_publish(env, page):
    reset_agents(env)
    _install(env, "pub", "---\nname: pub\ndescription: public pub\ntrigger: both\n---\nPUB\n")
    env.api("POST", "/api/agents/dev/skills/exclusive", {"name": "pub", "body": "---\nname: pub\ndescription: d\n---\nPUB\n"})
    _open_skills_tab(env, page)
    page.get_by_test_id("agent-skills-publish-pub").click()
    dlg = page.get_by_test_id("agent-skills-publish-dialog")
    dlg.wait_for(state="visible", timeout=10_000)
    page.get_by_test_id("agent-skills-publish-conflict").wait_for(state="visible", timeout=10_000)
    return "P05-05", "publish-conflict", page.get_by_test_id("agent-skills-publish-cancel")


P05_DISPLAY_STATES = {
    "P05-01-inherit": _st_mode_inherit,
    "P05-01-selected": _st_mode_selected,
    "P05-02-disabled": _st_disabled,
    "P05-03-stale": _st_stale,
    "P05-04-gap": _st_gap,
    "P05-05-publish": _st_publish,
}


@pytest.mark.parametrize("state", list(P05_DISPLAY_STATES))
@pytest.mark.parametrize("cell,lang,theme", all_cells())
def test_p05_display_matrix(a13, cell, lang, theme, state):
    env = a13
    viewport, scale = cell.values
    ctx, page = env.new_page(viewport=viewport, lang=lang, theme=theme, scale=scale)
    try:
        base.set_lang(env, lang)
        case_id, state_name, reach = P05_DISPLAY_STATES[state](env, page)
        rep = base.audit_display(env, page, case_id, f"{state_name}-{cell.id}", reach=reach)
        base.assert_language(page, lang)
        assert rep["theme"] == theme
    finally:
        ctx.close()


@case("P05-01", "P05-02", "P05-03", "P05-04", "P05-05")
def test_p05_display_contrast_summary(a13):
    base.assert_no_contrast_issues(a13, "P05-01", "P05-02", "P05-03", "P05-04", "P05-05")
