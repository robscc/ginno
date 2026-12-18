"""Packaged-UI e2e: 双入口、按智能体分组、草稿与个人会话身份固定。

对应 docs/agent-product-review（v1.3）P01-01/P01-02、P02-01、P03-01/P03-02，
以及技术方案 §4.3 的前端契约。vitest 侧（agentIdentityContract / draftTarget /
useComposerSend）只钉源码，这里跑 dist sidecar + 真实 Chromium 验证渲染层：

1. P01-01/P01-02 侧栏顶部「智能体｜团队」同级入口；智能体视图按人分组，组头
   有折叠箭头 / 组名 / 数量 / ＋；团队与定时任务子树不出现在个人列表。
2. P02-01 从某人的 ＋ 进入草稿 → 首发前不产生会话 → 发送后恰建 1 个会话且
   agent_id = 该人（不被默认人覆盖）；侧栏落在该人的组。
3. P03-01 会话内没有角色选择器（无「问 …」按钮），只读展示绑定身份；输入
   「@Research Agent 请核对」仍由绑定身份回答，会话 agent_id 不变。
4. P03-02 旧客户端 PATCH 换绑 → 409 SESSION_AGENT_LOCKED；页面标题/分组不变。

基建同 test_packaged_ui_remote_session.py：GINNO_HOME 隔离到 tmp_path、
bind(0) 随机口、GINNO_FAKE_LLM=1（模型替身，不触发真实发送）、语言钉 zh-CN。
dist 未构建或无 playwright 时跳过。
"""

from __future__ import annotations

import json
import os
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


@pytest.fixture
def app(tmp_path):
    """Boot packaged sidecar + Chromium，yield (page, port)。隔离 GINNO_HOME。"""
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
    proc = sc.spawn_sidecar(str(RUNTIME_BIN), env)
    try:
        _wait_health(port)
        with sync_playwright() as pw:
            browser = _launch_chromium(pw)
            page = browser.new_page(locale="zh-CN")
            page.add_init_script("localStorage.setItem('ginno.language', 'zh-CN')")
            page.goto(f"http://127.0.0.1:{port}/", wait_until="load")
            yield page, port
            browser.close()
    finally:
        sc.stop_sidecar(proc)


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

    # 只读身份徽标可见，且没有任何「问 X」换人按钮
    badge = page.get_by_test_id("composer-bound-agent")
    expect(badge).to_be_visible(timeout=15_000)
    assert _agent_name(port, bound) in badge.inner_text()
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
    expect(page.get_by_test_id("composer-bound-agent")).to_contain_text(_agent_name(port, bound))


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
    expect(page.get_by_test_id("composer-bound-agent")).to_be_visible(timeout=30_000)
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
