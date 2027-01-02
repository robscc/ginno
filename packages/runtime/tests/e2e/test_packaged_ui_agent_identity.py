"""Packaged-UI e2e: 双入口、按智能体分组、草稿与个人会话身份固定。

对应 docs/agent-product-review（v1.3）P01-01/P01-02、P02-01、P03-01/P03-02，
以及技术方案 §4.3 的前端契约。vitest 侧（agentIdentityContract / draftTarget /
useComposerSend）只钉源码，这里跑 dist sidecar + 真实 Chromium 验证渲染层：

1. P01-01/P01-02 侧栏顶部「智能体｜团队」同级入口；智能体视图按人分组，组头
   有折叠箭头 / 组名 / 数量 / ＋；团队与定时任务子树不出现在个人列表。
2. P02-01 从某人的 ＋ 进入草稿 → 首发前不产生会话 → 发送后恰建 1 个会话且
   agent_id = 该人（不被默认人覆盖）；侧栏落在该人的组。
3. P03-01 会话内没有角色选择器（无「问 …」按钮），顶栏展示绑定身份；输入
   「@Research Agent 请核对」仍由绑定身份回答，会话 agent_id 不变。
4. P03-02 旧客户端 PATCH 换绑 → 409 SESSION_AGENT_LOCKED；页面标题/分组不变。

基建同 test_packaged_ui_remote_session.py：GINNO_HOME 隔离到 tmp_path、
bind(0) 随机口、GINNO_FAKE_LLM=1（模型替身，不触发真实发送）、语言钉 zh-CN。
dist 未构建或无 playwright 时跳过。
"""

from __future__ import annotations

import json
import os
from typing import NamedTuple
import re
import socket
import time
import urllib.error
import urllib.request
from pathlib import Path

import _sidecar as sc
import pytest

pytestmark = pytest.mark.e2e

_RUNTIME_DIST = Path(__file__).resolve().parents[2] / "dist" / "ginno-runtime"
RUNTIME_BIN = _RUNTIME_DIST / "ginno-runtime" if _RUNTIME_DIST.is_dir() else _RUNTIME_DIST

# 内置角色的 zh-CN 展示名（registry 的本地化种子）：UI 断言以 API 真源取名。


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _launch_chromium(pw):
    try:
        return pw.chromium.launch()
    except Exception:
        import subprocess
        import sys

        subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"], check=False)
        return pw.chromium.launch()


def _wait_health(port: int, timeout: float = 60) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=2) as r:
                if r.status == 200:
                    return
        except Exception:
            time.sleep(0.5)
    raise RuntimeError(f"sidecar on :{port} did not become healthy")


def _settings() -> dict:
    return {
        "default_provider": "custom",
        "bypass_permissions": True,
        "language": "zh-CN",
        "providers": {
            "custom": {"enabled": True, "protocol": "openai-compatible", "name": "t",
                       "api_key": "k", "base_url": "http://127.0.0.1:1", "model": "m",
                       "max_tokens": 100, "temperature": 0.7, "timeout_s": 5},
        },
        "permissions": {"allow": [], "deny": [], "ask": []},
        "hooks": {},
        "knowledge": {"enabled": False},
    }


def _api(port: int, path: str):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=10) as r:
        return json.loads(r.read().decode())


def _sessions(port: int) -> list:
    return _api(port, "/api/sessions?project_slug=default")


def _wait_session(port: int, pred, timeout: float = 20) -> dict:
    """轮询等满足条件的会话出现（落盘/列表刷新有竞态，不裸查一次）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        for s in _sessions(port):
            if pred(s):
                return s
        time.sleep(0.3)
    raise AssertionError("等待的会话未出现")


VIEWPORTS = [(1280, 800, "desktop"), (390, 844, "mobile390")]


class _App(NamedTuple):
    page: object
    port: int
    home: Path


# P01-04 用：全部条目按消息路由（fake_model：plain 条目先于 routed 被 FIFO 消费，
# 所以这里不放 plain）——含「确认」的消息停在 ask_user、回答后收尾；含「后台」的
# 消息直接得到一个已完成的结果。
_ASK_HEADER = "选择安装位置"
_ASK_OPTION = "Ginno 全局 ~/.ginno/skills"
_ASK_DONE = "好，按你选的位置装好了。"
_RESULT_DONE = "结果已完成。"
_ASK_SCRIPTS = [
    {"when": "确认", "content": "", "tool_calls": [
        {"name": "ask_user", "args": {"question": "装到哪个目录？", "options": [_ASK_OPTION, "本仓库 .claude/skills"],
                                      "header": _ASK_HEADER}}]},
    {"when": "确认", "content": _ASK_DONE},
    {"when": "后台", "content": _RESULT_DONE},
]


def _boot(tmp_path, scripts: list | None = None):
    if not RUNTIME_BIN.exists():
        pytest.skip("packaged sidecar not built (run `make runtime`)")
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        pytest.skip("playwright not installed (uv sync --group test && playwright install chromium)")
    port = _free_port()
    home = tmp_path / "home"
    home.mkdir()
    (home / "settings.json").write_text(json.dumps(_settings()), encoding="utf-8")
    env = dict(os.environ, GINNO_HOME=str(home), GINNO_FAKE_LLM="1",
               GINNO_RUNTIME_PORT=str(port))
    if scripts is not None:
        env["GINNO_FAKE_LLM_SCRIPTS"] = json.dumps(scripts, ensure_ascii=False)
    proc = sc.spawn_sidecar(str(RUNTIME_BIN), env)
    try:
        _wait_health(port)
        with sync_playwright() as pw:
            browser = _launch_chromium(pw)
            page = browser.new_page(locale="zh-CN")
            page.add_init_script("localStorage.setItem('ginno.language', 'zh-CN')")
            page.goto(f"http://127.0.0.1:{port}/", wait_until="load")
            yield _App(page, port, home)
            browser.close()
    finally:
        sc.stop_sidecar(proc)


@pytest.fixture
def app_env(tmp_path):
    """Boot packaged sidecar + Chromium，yield (page, port, home)。隔离 GINNO_HOME。"""
    yield from _boot(tmp_path)


@pytest.fixture
def question_env(tmp_path):
    """同 app_env，但模型脚本按消息路由（见 _ASK_SCRIPTS）。"""
    yield from _boot(tmp_path, scripts=_ASK_SCRIPTS)


@pytest.fixture
def app(app_env):
    page, port = app_env.page, app_env.port
    return page, port


def _no_horizontal_overflow(page) -> int:
    """页面横向溢出的 CSS 像素数（显示验收：不超过 1）。"""
    return page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")


def _show_pane(page, width: int, pane: str) -> None:
    """窄屏（<640）应用壳顶部有「会话 / 聊天 / 详情」面板切换；宽屏 no-op。"""
    if width >= 640:
        return
    page.get_by_role("navigation", name="工作区面板").get_by_role("button", name=pane, exact=True).click()


def _tabs(page):
    return page.get_by_role("tablist").filter(has_text="智能体").get_by_role("tab")


def _agent_name(port: int, agent_id: str) -> str:
    """以 API 真源取展示名（UI 断言不以 UI 自证）。"""
    return next(a for a in _api(port, "/api/agents") if a["id"] == agent_id)["name"]


def _send(page, text: str) -> None:
    ta = page.locator("textarea").first
    ta.wait_for(state="visible", timeout=30_000)
    ta.click()
    ta.fill(text)
    ta.press("Enter")


def _agent_chip_buttons(page):
    """首页的「问 X」选择器按钮（会话内必须为 0 个）。"""
    return page.locator("button").filter(has_text=re.compile(r"^问 "))


# ---- P01-01 / P01-02 双入口与分组 ---------------------------------------------


def test_dual_entry_and_agent_groups(app):
    from playwright.sync_api import expect

    page, port = app
    tabs = page.get_by_role("tablist").filter(has_text="智能体")
    expect(tabs).to_be_visible(timeout=30_000)
    agents_tab, team_tab = tabs.get_by_role("tab").all()
    # 同级、等高（显示验收：两入口等高同级，仅当前项选中）
    assert "智能体" in agents_tab.inner_text() and "团队" in team_tab.inner_text()
    assert agents_tab.get_attribute("aria-selected") == "true"
    assert team_tab.get_attribute("aria-selected") == "false"
    assert abs(agents_tab.bounding_box()["height"] - team_tab.bounding_box()["height"]) <= 1
    # 团队入口指向原 /team 路由（保留原页面）
    assert (team_tab.get_attribute("href") or "").endswith("/team")

    # 首装默认智能体视图：三个内置角色各一组（空组也是入口），组头带 ＋
    for aid in ("dev", "research", "writer"):
        name = _agent_name(port, aid)
        grp = page.locator(f"[data-agent-group='{aid}']")
        expect(grp).to_be_visible()
        assert name in grp.inner_text()
        plus = grp.get_by_role("button", name=f"+ {name}")
        assert plus.count() == 1
        assert plus.bounding_box()["height"] >= 28
        # 折叠箭头的展开状态与实际一致
        arrow = grp.get_by_role("button").first
        assert arrow.get_attribute("aria-expanded") in ("true", "false")

    # 个人列表不含团队：API 读面确认没有任何会话（团队另由他人实现）
    assert _sessions(port) == [] or all(s.get("type") not in ("team", "team-member") for s in _sessions(port))


# ---- P02-01 从某人的 ＋ 开始：首发前无会话，首发后绑定该人 ----------------------


def test_group_plus_creates_session_bound_to_that_agent(app):
    from playwright.sync_api import expect

    page, port = app
    # 把 dev 设为默认：从 research 名下新建不得被默认人覆盖
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/agents/dev/default", method="POST")
    with urllib.request.urlopen(req, timeout=10) as r:
        assert json.loads(r.read())["ok"] is True

    research_name = _agent_name(port, "research")
    dev_name = _agent_name(port, "dev")
    plus = page.locator("[data-agent-group='research']").get_by_role("button", name=f"+ {research_name}")
    plus.wait_for(state="visible", timeout=30_000)
    plus.click()
    ta = page.locator("textarea").first
    ta.wait_for(state="visible", timeout=15_000)
    # 首次发送前不产生空会话
    ta.fill("竞品评审")
    assert _sessions(port) == []
    # 首页草稿目标预选 = research（选中态：内联 agent 色描边），dev 未选中
    research_chip = page.get_by_role("button", name=f"问 {research_name}", exact=True)
    dev_chip = page.get_by_role("button", name=f"问 {dev_name}", exact=True)
    assert "border-color" in (research_chip.get_attribute("style") or "")
    assert "border-color" not in (dev_chip.get_attribute("style") or "")
    ta.press("Enter")

    s = _wait_session(port, lambda x: x.get("title") == "竞品评审")
    assert s["agent_id"] == "research", s
    assert len(_sessions(port)) == 1, "双击/重复点击只创建一次"
    # 侧栏：会话落在 research 组，不在 dev 组
    page.wait_for_timeout(800)
    assert page.locator("[data-agent-group='research']").get_by_text("竞品评审").count() == 1
    assert page.locator("[data-agent-group='dev']").get_by_text("竞品评审").count() == 0


# ---- P03-01 会话内身份固定：无选择器，@名称 只是文本 ---------------------------


def test_personal_session_has_no_agent_switcher(app):
    from playwright.sync_api import expect

    page, port = app
    _send(page, "固定身份的首条消息")
    s = _wait_session(port, lambda x: True)
    bound = s["agent_id"]
    assert bound

    # 顶栏身份图标可见，且没有任何「问 X」换人按钮
    badge = page.get_by_test_id("session-agent-icon")
    expect(badge).to_be_visible(timeout=15_000)
    expect(badge).to_have_accessible_name(_agent_name(port, bound))
    expect(page.get_by_test_id("composer-bound-agent")).to_have_count(0)
    page.wait_for_timeout(500)
    assert _agent_chip_buttons(page).count() == 0, "个人会话内不得出现角色选择器"

    # 输入 @名称 仍由绑定身份回答：会话 agent_id 不变、无换绑
    research_name = _agent_name(port, "research")
    _send(page, f"@{research_name} 请核对")
    # 等这一回合的用户消息真正进入历史（落盘有竞态），不以固定睡眠代替
    deadline = time.time() + 30
    msgs = []
    while time.time() < deadline:
        msgs = _api(port, f"/api/sessions/{s['id']}/history").get("messages") or []
        if sum(1 for m in msgs if m.get("role") == "user") >= 2:
            break
        time.sleep(0.3)
    assert sum(1 for m in msgs if m.get("role") == "user") == 2, "两轮用户消息恰好两条"
    s2 = next(x for x in _sessions(port) if x["id"] == s["id"])
    assert s2["agent_id"] == bound

    # 改默认人为 writer 不影响已有绑定
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/agents/writer/default", method="POST")
    with urllib.request.urlopen(req, timeout=10) as r:
        assert json.loads(r.read())["ok"] is True
    s3 = next(x for x in _sessions(port) if x["id"] == s["id"])
    assert s3["agent_id"] == bound
    expect(page.get_by_test_id("session-agent-icon")).to_have_accessible_name(_agent_name(port, bound))


# ---- P03-02 旧客户端换绑被拒，页面保持原值 ------------------------------------


def test_legacy_rebind_rejected_ui_unchanged(app):
    from playwright.sync_api import expect

    page, port = app
    _send(page, "旧客户端换绑测试")
    # 等自动标题落定（首条用户消息 → 标题，有落盘竞态）再取基线
    s = _wait_session(port, lambda x: x.get("title") == "旧客户端换绑测试")
    before = s

    body = json.dumps({"agent_id": "writer", "title": "被劫持的标题"}).encode()
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/sessions/{s['id']}", data=body, method="PATCH",
        headers={"Content-Type": "application/json"},
    )
    try:
        urllib.request.urlopen(req, timeout=10)
        raise AssertionError("换绑应被 409 拒绝")
    except urllib.error.HTTPError as e:
        assert e.code == 409
        assert json.loads(e.read())["code"] == "SESSION_AGENT_LOCKED"

    after = next(x for x in _sessions(port) if x["id"] == s["id"])
    assert after["agent_id"] == before["agent_id"] and after["title"] == before["title"]
    # 页面重读：仍是原身份，标题未被劫持，无成功提示
    page.reload(wait_until="load")
    expect(page.get_by_test_id("session-agent-icon")).to_be_visible(timeout=30_000)
    assert "被劫持的标题" not in page.content()
    # 回传原值是幂等写入：标题可改、身份不变
    body = json.dumps({"agent_id": before["agent_id"], "title": "改名"}).encode()
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/sessions/{s['id']}", data=body, method="PATCH",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        assert r.status == 200
    final = next(x for x in _sessions(port) if x["id"] == s["id"])
    assert final["title"] == "改名" and final["agent_id"] == before["agent_id"]


# ---- P01-01 双入口与草稿：桌面 1280×800 与 390×844 --------------------------------


@pytest.mark.parametrize("width,height,name", VIEWPORTS)
def test_dual_entry_roundtrip_keeps_draft_and_selection(app, width, height, name):
    """两入口同级；个人 ↔ 团队往返两次，草稿与选中态都在，无发送、无会话创建；
    两个视口都无横向溢出。"""
    from playwright.sync_api import expect

    page, port = app
    page.set_viewport_size({"width": width, "height": height})
    _show_pane(page, width, "会话")
    research_name = _agent_name(port, "research")
    agents_tab, team_tab = _tabs(page).all()
    expect(agents_tab).to_be_visible(timeout=30_000)
    assert abs(agents_tab.bounding_box()["height"] - team_tab.bounding_box()["height"]) <= 1
    assert _no_horizontal_overflow(page) <= 1, f"{name}: 智能体入口横向溢出"

    _show_pane(page, width, "会话")
    page.locator("[data-agent-group='research']").get_by_role("button", name=f"+ {research_name}").click()
    _show_pane(page, width, "聊天")
    ta = page.locator("textarea").first
    ta.wait_for(state="visible", timeout=15_000)
    ta.fill("往返也不丢的草稿")
    assert _sessions(port) == [], "首发前不产生会话"

    for round_no in (1, 2):
        _show_pane(page, width, "会话")
        _tabs(page).all()[1].click()          # 团队入口（原 /team 路由）
        page.wait_for_url("**/team", timeout=15_000)
        assert _sessions(port) == []
        _show_pane(page, width, "会话")
        agents_tab, team_now = _tabs(page).all()
        # 在团队空间：只有「团队」被选中（仅当前项选中）
        expect(team_now).to_have_attribute("aria-selected", "true", timeout=15_000)
        expect(agents_tab).to_have_attribute("aria-selected", "false")
        assert abs(agents_tab.bounding_box()["height"] - team_now.bounding_box()["height"]) <= 1
        assert _no_horizontal_overflow(page) <= 1, f"{name}: 团队空间横向溢出"
        agents_tab.click()                     # 返回个人（窄屏团队页同样有侧栏可达）
        page.wait_for_url(lambda u: str(u).rstrip("/").endswith(f":{port}"), timeout=15_000)
        assert _no_horizontal_overflow(page) <= 1, f"{name}: 返回个人后横向溢出"
        _show_pane(page, width, "会话")
        expect(_tabs(page).all()[0]).to_have_attribute("aria-selected", "true", timeout=15_000)
        _show_pane(page, width, "聊天")
        expect(ta).to_be_visible(timeout=15_000)
        assert ta.input_value() == "往返也不丢的草稿", f"第 {round_no} 次返回后草稿丢失"
        # 草稿目标（选中态）仍是 research：首页 chip 高亮
        chip = page.get_by_role("button", name=f"问 {research_name}", exact=True)
        # 等角色列表与草稿人解析落定（事件等待，不裸查一次）
        page.wait_for_function(
            "([n]) => [...document.querySelectorAll('button')].some((b) => b.textContent.trim() === `问 ${n}` && (b.getAttribute('style') || '').includes('border-color'))",
            arg=[research_name], timeout=15_000,
        )
        assert "border-color" in (chip.get_attribute("style") or ""), f"第 {round_no} 次返回后草稿人丢失"
        assert _no_horizontal_overflow(page) <= 1, f"{name}: 第 {round_no} 次返回后聊天页横向溢出"
    assert _sessions(port) == []


# ---- P03 升级前没有身份的旧会话：只读，桌面与 390px -----------------------------


def _write_legacy_unbound_row(home: Path) -> str:
    """往磁盘索引直接写一条「升级前」的会话：没有 agent_id、没有消息。
    sidecar 尚未访问过它，内存条目会在首次连接时按磁盘重建（与真实升级一致）。"""
    sid = "legacy0123456789abcdef0123"
    idx = home / "projects" / "default" / "sessions" / "_index.json"
    rows = json.loads(idx.read_text()) if idx.exists() else []
    now = time.time()
    ws = home / "legacy-ws"
    ws.mkdir(exist_ok=True)
    rows.append({
        "id": sid, "title": "升级前的旧对话", "title_auto": False, "type": "main",
        "provider": "custom", "model": "m", "workspace": str(ws),
        "reasoning_mode": "standard", "created": now, "updated": now,
    })
    idx.parent.mkdir(parents=True, exist_ok=True)
    idx.write_text(json.dumps(rows, ensure_ascii=False))
    return sid


@pytest.mark.parametrize("width,height,name", VIEWPORTS)
def test_legacy_unbound_session_is_read_only_in_ui(app_env, width, height, name):
    from playwright.sync_api import expect

    page, port, home = app_env.page, app_env.port, app_env.home
    page.set_viewport_size({"width": width, "height": height})
    sid = _write_legacy_unbound_row(home)
    # HTTP 读面：没有身份、带只读原因（与回合守卫同一判定）
    got = _api(port, f"/api/sessions/{sid}")
    assert not got.get("agent_id") and got["agent_readonly"] == "SESSION_AGENT_UNBOUND", got
    page.reload(wait_until="load")
    _show_pane(page, width, "会话")
    row = page.get_by_text("升级前的旧对话", exact=True).first
    expect(row).to_be_visible(timeout=30_000)
    row.click()
    _show_pane(page, width, "聊天")
    hint = page.get_by_test_id("composer-agent-readonly-hint")
    expect(hint).to_be_visible(timeout=15_000)
    expect(hint).to_contain_text("只读")
    badge = page.get_by_test_id("composer-agent-readonly-badge")
    expect(badge).to_be_visible()
    expect(badge).to_contain_text("未绑定")
    # 没有角色选择器；发送按钮不可用
    assert _agent_chip_buttons(page).count() == 0
    assert page.get_by_role("button", name="发送").first.is_disabled()
    assert _no_horizontal_overflow(page) <= 1, f"{name}: 只读会话页横向溢出"
    # 真实 WS invoke：零写入
    page.evaluate(
        """([sid]) => new Promise((resolve) => {
            const ws = new WebSocket(`ws://${location.host}/api/ws/sessions/${sid}`);
            const out = [];
            ws.onopen = () => ws.send(JSON.stringify({type: "invoke", message: "旧会话续聊", agent_id: "research"}));
            ws.onmessage = (m) => { out.push(JSON.parse(m.data)); if (out.some((e) => e.event === "message.end")) { ws.close(); resolve(out); } };
            ws.onerror = () => resolve(out);
            setTimeout(() => { ws.close(); resolve(out); }, 8000);
        })""",
        [sid],
    )
    page.wait_for_timeout(500)
    msgs = _api(port, f"/api/sessions/{sid}/history").get("messages") or []
    assert [m for m in msgs if m.get("role") == "user"] == [], "只读会话不得落任何用户消息"
    assert not _api(port, f"/api/sessions/{sid}").get("agent_id"), "不得被 research 或默认人接管"


# ---- P02-02 双击与首条重试：创建 1 次、复用同一 sid ----------------------------


def test_double_click_and_retry_create_once(app_env):
    """服务端已建但首个创建响应丢失 → 草稿/附件/目录保留 + 失败提示与重试相邻；重试
    带同一创建幂等键并**原样重放**同一份创建载荷（挂载）→ 仍只有 1 个会话；附件
    随重试进入该会话；最终用户消息 1 条、模型执行 1 次。"""
    from playwright.sync_api import expect

    page, port = app_env.page, app_env.port
    posts: list[str] = []

    def handler(route, request):
        if request.method != "POST":
            return route.continue_()
        posts.append(request.post_data)
        if len(posts) == 1:
            route.fetch()      # 服务端真的建了会话
            route.abort()      # …但响应没回到客户端
            return
        route.continue_()

    page.route("**/api/sessions", handler)
    # 首页草稿先挂一个目录 + 一个附件（P02-02 显示验收：失败时附件、目录标签和草稿保持可见）
    (app_env.home.parent / "mounted").mkdir()
    ta = page.locator("textarea").first
    ta.wait_for(state="visible", timeout=30_000)
    mount_chip = page.locator("button[title='本会话挂载的上下文文件夹']").first
    mount_chip.click()
    page.locator("input[placeholder^='输入要挂载的文件夹路径']").fill(str(app_env.home.parent / "mounted"))
    page.locator("button[title^='注册进文件夹库并挂载']").click()
    expect(mount_chip).to_have_text("1", timeout=15_000)
    page.locator("div.fixed.inset-0.z-40").first.click()   # 收起挂载面板（点遮罩）
    expect(mount_chip).to_have_attribute("aria-expanded", "false", timeout=15_000)
    page.locator('input[type="file"]').first.set_input_files({
        "name": "幂等附件.txt", "mimeType": "text/plain", "buffer": b"keep me",
    })
    file_chip = page.locator("span[title='幂等附件.txt']").first
    expect(file_chip).to_be_visible(timeout=15_000)
    ta.fill("幂等创建的首条消息")
    ta.press("Enter")
    ta.press("Enter")          # 双击：第二次必须被挡住
    failed = page.get_by_test_id("composer-create-failed")
    expect(failed).to_be_visible(timeout=30_000)
    assert ta.input_value() == "幂等创建的首条消息", "创建失败后草稿必须保留"
    # 附件与目录标签都还在草稿里
    expect(page.locator("span[title='幂等附件.txt']").first).to_be_visible()
    expect(page.locator("button[title='本会话挂载的上下文文件夹']").first).to_have_text("1")
    assert not list((app_env.home / "projects" / "default" / "sessions").glob("*/uploads/*")), "首发失败：附件不得上传"
    retry = page.get_by_test_id("composer-create-retry")
    expect(retry).to_be_visible()
    assert failed.bounding_box()["y"] < ta.bounding_box()["y"] + 200, "失败提示与重试按钮应与输入区相邻"
    # 第一个请求已到服务端：恰 1 个会话；双击没有触发第 2 个创建请求
    assert len(posts) == 1, posts
    assert len(_sessions(port)) == 1
    retry.click()
    deadline = time.time() + 30
    while time.time() < deadline and len(posts) < 2:
        time.sleep(0.2)
    assert len(posts) == 2
    keys = [json.loads(b).get("create_key") for b in posts]
    assert keys[0] and keys[0] == keys[1], f"重试必须复用同一创建幂等键：{keys}"
    # 重试重放的是同一份创建载荷：挂载目录随请求原样重发，并落到这个会话上
    bodies = [json.loads(b) for b in posts]
    assert len(bodies[0]["context_folders"]) == 1 and bodies[0]["context_folders"] == bodies[1]["context_folders"], bodies
    assert bodies[0].get("primary_folder") == bodies[1].get("primary_folder") == bodies[0]["context_folders"][0]
    assert bodies[0].get("agent_id") == bodies[1].get("agent_id")
    mount_id = bodies[0]["context_folders"][0]
    s = _wait_session(port, lambda x: x.get("title") == "幂等创建的首条消息")
    while time.time() < deadline and len(_sessions(port)) != 1:
        time.sleep(0.2)
    assert len(_sessions(port)) == 1, "重试后仍只有一个会话（复用同一 sid）"
    assert s["context_folders"] == [mount_id] and s["primary_folder"] == mount_id, s
    # 附件随重试上传并进入这一条用户消息（只上传 1 次：会话 uploads 目录恰 1 个文件）
    sid = s["id"]
    while time.time() < deadline:
        msgs = _api(port, f"/api/sessions/{sid}/history").get("messages") or []
        users = [m for m in msgs if m.get("role") == "user"]
        if users and any(b.get("kind") == "file" and b.get("name") == "幂等附件.txt" for b in users[0].get("blocks", [])):
            break
        time.sleep(0.3)
    blocks = [b for m in msgs for b in m.get("blocks", []) if b.get("kind") == "file"]
    assert len(users) == 1 and [b["name"] for b in blocks] == ["幂等附件.txt"], (users, blocks)
    uploaded = list((app_env.home / "projects" / "default" / "sessions" / sid / "uploads").iterdir())
    assert [f.name.split("-", 1)[-1] for f in uploaded] == ["幂等附件.txt"], uploaded
    # 发送后草稿区不再残留附件芯片
    expect(page.locator("span[title='幂等附件.txt']")).to_have_count(0, timeout=15_000)
    msgs: list = []
    while time.time() < deadline:
        msgs = _api(port, f"/api/sessions/{s['id']}/history").get("messages") or []
        if sum(1 for m in msgs if m.get("role") == "assistant") >= 1:
            break
        time.sleep(0.3)
    assert sum(1 for m in msgs if m.get("role") == "user") == 1, msgs
    assert sum(1 for m in msgs if m.get("role") == "assistant") == 1, "模型只执行一次"
    expect(page.get_by_test_id("composer-create-failed")).to_have_count(0)




# ---- P01-01 侧栏滚动位置与草稿手选身份 ----------------------------------------

_SCROLLER = "aside#workspace-sessions .overflow-y-auto"


def _create_via_api(port: int, **body) -> dict:
    base = {"project_slug": "default", "workspace": "/tmp/gw", "agent_id": "dev"}
    base.update(body)
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/sessions", data=json.dumps(base).encode(), method="POST",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def _chip_is_selected(page, label: str) -> bool:
    return "border-color" in (page.get_by_role("button", name=label, exact=True).get_attribute("style") or "")


@pytest.mark.parametrize("width,height,name", VIEWPORTS)
def test_sidebar_scroll_and_handpicked_target_survive_roundtrip(app_env, width, height, name):
    """P01-01：个人 ↔ 团队往返后侧栏滚动位置不跳到顶端；首页手选的身份 chip 随草稿
    保留——往返团队、或点开别的会话再回「新建会话」都还在；全程不发送、不新建会话。"""
    from playwright.sync_api import expect

    page, port, _home = app_env
    page.set_viewport_size({"width": width, "height": height})
    for i in range(30):
        _create_via_api(port, title=f"滚动会话 {i:02d}")
    before = {x["id"] for x in _sessions(port)}
    page.reload(wait_until="load")
    research = f"问 {_agent_name(port, 'research')}"
    dev = f"问 {_agent_name(port, 'dev')}"

    # 1) 侧栏滚到中部
    _show_pane(page, width, "会话")
    page.wait_for_function(
        "(sel) => { const el = document.querySelector(sel); return !!el && el.scrollHeight > el.clientHeight + 200; }",
        arg=_SCROLLER, timeout=30_000,
    )
    top = page.evaluate(
        "(sel) => { const el = document.querySelector(sel); el.scrollTop = Math.round((el.scrollHeight - el.clientHeight) / 2); return el.scrollTop; }",
        _SCROLLER,
    )
    assert top > 0
    page.wait_for_timeout(300)  # 让 scroll 事件落到记忆里

    # 2) 首页手选身份 + 草稿
    _show_pane(page, width, "聊天")
    page.get_by_role("button", name=research, exact=True).click()
    page.wait_for_function(
        "(label) => [...document.querySelectorAll('button')].some((b) => b.textContent.trim() === label && (b.getAttribute('style') || '').includes('border-color'))",
        arg=research, timeout=15_000,
    )
    assert _chip_is_selected(page, research) and not _chip_is_selected(page, dev)
    ta = page.locator("textarea").first
    ta.fill("手选身份的草稿")

    def back_to_agents(round_no: int) -> None:
        _show_pane(page, width, "会话")
        page.get_by_role("tablist").filter(has_text="智能体").get_by_role("tab").all()[1].click()
        page.wait_for_url("**/team", timeout=15_000)
        _show_pane(page, width, "会话")
        page.get_by_role("tablist").filter(has_text="智能体").get_by_role("tab").all()[0].click()
        page.wait_for_url(lambda u: str(u).rstrip("/").endswith(f":{port}"), timeout=15_000)
        _show_pane(page, width, "会话")
        now = page.evaluate("(sel) => document.querySelector(sel).scrollTop", _SCROLLER)
        assert abs(now - top) <= 2, f"{name} 第 {round_no} 次返回后侧栏滚动位置丢失：{top} → {now}"

    # 3) 团队往返两次：滚动位置、草稿、手选身份都在
    for round_no in (1, 2):
        back_to_agents(round_no)
        _show_pane(page, width, "聊天")
        expect(ta).to_have_value("手选身份的草稿", timeout=15_000)
        assert _chip_is_selected(page, research), f"第 {round_no} 次返回后手选身份丢失"
        assert not _chip_is_selected(page, dev)

    # 4) 点开别的会话再回「新建会话」：手选身份随草稿恢复，不是默认人
    _show_pane(page, width, "会话")
    page.get_by_text(re.compile(r"^滚动会话 \d\d$")).first.click()
    _show_pane(page, width, "聊天")
    expect(page.get_by_test_id("session-agent-icon")).to_be_visible(timeout=15_000)
    _show_pane(page, width, "会话")
    page.get_by_role("button", name=re.compile(r"^新建会话")).first.click()
    _show_pane(page, width, "聊天")
    expect(ta).to_have_value("手选身份的草稿", timeout=15_000)
    assert _chip_is_selected(page, research), "回到首页后手选身份丢失"
    assert not _chip_is_selected(page, dev)
    assert _no_horizontal_overflow(page) <= 1, f"{name}: 手选身份草稿页横向溢出"
    assert {x["id"] for x in _sessions(port)} == before, "全程不得新建会话"


# ---- P01-03 跨空间搜索 UI 证据 --------------------------------------------------


def test_cross_space_search_groups_same_title_by_source(app_env):
    """同名个人 / 远端 / 团队会话各 1 条：默认「个人」范围与侧栏同一可见性（团队
    不可见、不分来源）；切「跨空间」后按 个人 / 远端 / 团队 分组，逐行带空间标签与
    短 ID；打开个人结果再返回，关键词、范围与焦点行都恢复。"""
    from playwright.sync_api import expect

    page, port, home = app_env
    idx = home / "projects" / "default" / "sessions" / "_index.json"
    rows = json.loads(idx.read_text()) if idx.exists() else []
    now = time.time()
    ws = home / "cross-ws"
    ws.mkdir(exist_ok=True)
    rows.append({
        "id": "remote0123456789abcdef0123", "title": "同名会话", "title_auto": False, "type": "main",
        "provider": "custom", "model": "m", "workspace": str(ws), "remote_peer": "vps-node",
        "reasoning_mode": "standard", "created": now, "updated": now,
    })
    rows.append({
        "id": "team0123456789abcdef012345", "title": "同名会话", "title_auto": False, "type": "team",
        "provider": "custom", "model": "m", "workspace": str(ws),
        "reasoning_mode": "standard", "created": now, "updated": now,
    })
    idx.parent.mkdir(parents=True, exist_ok=True)
    idx.write_text(json.dumps(rows, ensure_ascii=False))
    personal = _create_via_api(port, title="同名会话", agent_id="research")
    remote_id, team_id = "remote0123456789abcdef0123", "team0123456789abcdef012345"
    page.reload(wait_until="load")
    page.keyboard.press("ControlOrMeta+k")
    dialog = page.get_by_role("dialog", name="搜索会话")
    expect(dialog).to_be_visible(timeout=30_000)
    box = dialog.get_by_role("textbox")
    box.fill("同名会话")
    # 默认「个人」范围：与侧栏同一可见性——团队结果不可见，也不分来源、不带空间标签
    page.wait_for_function(
        "() => document.querySelectorAll('[role=dialog] [data-session-id]').length > 0", timeout=20_000)
    expect(dialog.locator("[data-session-id]")).to_have_count(2, timeout=20_000)
    assert dialog.locator(f"[data-session-id='{team_id}']").count() == 0
    assert dialog.locator("[data-search-scope='personal']").get_attribute("aria-checked") == "true"
    expect(dialog.locator("[data-search-space]")).to_have_count(0)

    # 显式切「跨空间」：三行，按 个人 → 远端 → 团队，逐行带空间标签
    dialog.locator("[data-search-scope='all']").click()
    expect(dialog.locator("[data-session-id]")).to_have_count(3, timeout=20_000)
    ids = [el.get_attribute("data-session-id") for el in dialog.locator("[data-session-id]").all()]
    assert ids == [personal["id"], remote_id, team_id], ids
    spaces = [el.inner_text() for el in dialog.locator("[data-search-space]").all()]
    assert spaces == ["个人", "远端", "团队"], spaces
    assert "vps-node" in dialog.locator(f"[data-session-id='{remote_id}']").inner_text()
    assert personal["id"][:8] in dialog.locator(f"[data-session-id='{personal['id']}']").inner_text()
    # 远端结果不显示本地角色控制：行内没有「问 X」
    assert dialog.get_by_role("button", name=re.compile(r"^问 ")).count() == 0

    # 打开个人结果 → 再打开搜索：关键词、范围与焦点行恢复
    dialog.locator(f"[data-session-id='{personal['id']}']").click()
    expect(page.get_by_test_id("session-agent-icon")).to_be_visible(timeout=20_000)
    page.keyboard.press("ControlOrMeta+k")
    dialog = page.get_by_role("dialog", name="搜索会话")
    expect(dialog.get_by_role("textbox")).to_have_value("同名会话", timeout=20_000)
    expect(dialog.locator("[data-search-scope='all']")).to_have_attribute("aria-checked", "true")
    page.wait_for_function(
        "(sid) => document.querySelector('[role=dialog] [data-search-hit=\"true\"]')?.getAttribute('data-session-id') === sid",
        arg=personal["id"], timeout=20_000,
    )
    assert dialog.locator("[data-session-id]").count() == 3


# ---- P01-04 通知去重 UI 证据 ----------------------------------------------------


def _bell(page):
    return page.locator("button[aria-label^='通知收件箱']")


def _wait_bell(page, n: int, timeout: float = 20.0) -> None:
    from playwright.sync_api import expect

    expect(_bell(page)).to_have_attribute("aria-label", f"通知收件箱（{n} 条未读）", timeout=int(timeout * 1000))


def test_notice_bell_counts_pending_question_once(question_env):
    """1 个待确认问题 + 1 个未读结果：铃铛是 2 而不是 3（待确认会话的未读与它的待办
    通知不重复计数）；徽标含数字与可访问名称。打开会话（已读）只消未读、待办还在；
    回答后待办才清，徽标归零并消失。"""
    from playwright.sync_api import expect

    page, port, _home = question_env
    new_session_btn = page.get_by_role("button", name=re.compile(r"^新建会话")).first
    _send(page, "请确认一个问题")
    page.locator(f"text={_ASK_HEADER}").first.wait_for(timeout=20_000)
    question_sid = _wait_session(port, lambda x: True)["id"]
    # 用户离开该会话后把它标为未读（会话未读 + 待办通知同时成立 = 去重前提）
    new_session_btn.click()
    page.request.post(f"http://127.0.0.1:{port}/api/sessions/{question_sid}/unread")
    _send(page, "后台跑一个任务")
    result_sid = _wait_session(port, lambda x: x["id"] != question_sid)["id"]
    page.locator(f"text={_RESULT_DONE}").first.wait_for(timeout=20_000)
    new_session_btn.click()
    page.request.post(f"http://127.0.0.1:{port}/api/sessions/{result_sid}/unread")
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    _wait_bell(page, 2)
    assert _bell(page).locator("span").inner_text() == "2", "徽标显示实际数字"
    unread = {x["id"] for x in _sessions(port) if x.get("unread")}
    assert unread == {question_sid, result_sid}, unread

    # 已读只消除未读：打开待确认会话 → 会话未读清零，待办通知仍在 → 铃铛 1（另一个结果）
    page.get_by_text("请确认一个问题", exact=True).first.click()
    expect(page.get_by_test_id("session-agent-icon")).to_be_visible(timeout=15_000)
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    _wait_bell(page, 1)

    # 处理后才清待办：回答问题 → 待办清，徽标清零并消失（只剩未读结果 1 → 归零前先断 1）
    page.get_by_role("button", name=_ASK_OPTION).first.click()
    page.locator(f"text={_ASK_DONE}").first.wait_for(timeout=20_000)
    page.wait_for_timeout(500)
    _wait_bell(page, 1)   # 待办已清，只剩「未读结果」那 1 条——不是 0，也不是 2
    page.get_by_text("后台跑一个任务", exact=True).first.click()
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    _wait_bell(page, 0)
    expect(_bell(page).locator("span")).to_have_count(0)
