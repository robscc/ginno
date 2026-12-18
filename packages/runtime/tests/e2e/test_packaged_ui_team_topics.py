"""Packaged-UI e2e: 团队空间 v1.3（docs/agent-product-review P08–P09 / P14-09）。

2026-11-12 起的规矩：前端交互改动必须配 packaged UI 用例——vitest/tsc 抓不到
渲染层断裂。本文件与 test_packaged_ui_team.py 同基建（隔离 sidecar + 真实
Chromium + 假模型配置，不触发真实外发）。

覆盖的都是 v1.3 新增的**用户可见行为**，断言取 DOM / 请求台账而非文案自述：

1. P08-02 同身份多实例：话题条是 tablist；新建话题后新话题被选中；@ 菜单
   按实例列出两个同名身份的成员，标签带短 ID 可区分。
2. P09-05 停止边界：点「停止讨论」后发送区被遮罩并给出续开；期间 runtime
   侧投递回执 failed/topic_stopped（零投递）；点「续开」后遮罩消失、generation
   递增、预算归零，且不重放（投递台账条数不变）。
3. P09-02 交流模式：模式下拉可见且初值为建队时的 mention；回执面板逐人
   三态、没有自动重发（只有 failed 行的显式重试）。
4. P09-05 停止 = Composer 硬禁用：Enter / 点击 / 程序派发键盘事件零 invoke 帧，
   查阅 / 切话题 / 续开照常；多形态证据（桌面 / 窄屏 × 中英 × 深浅 × 放大）
   截图落 GINNO_TEAM_EVIDENCE_DIR（缺省 packages/runtime/dist/team-p09-evidence）。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

import test_packaged_ui_tasks_overview as smoke

pytestmark = pytest.mark.e2e


@pytest.fixture
def topics_page(tmp_path):
    smoke._require_runtime()
    from playwright.sync_api import sync_playwright

    port = smoke._free_port()
    proc, log = smoke._spawn(tmp_path, port)
    try:
        smoke._wait_health(port)
        # 团队授权一个上下文目录（P08-03 话题目录授权矩阵的列来源）；文件用于证明
        # 「授予后成员会话可读、撤销后拒读」。
        (tmp_path / "docs").mkdir()
        (tmp_path / "docs" / "brief.txt").write_text("topic-mount-brief\n", encoding="utf-8")
        folder = smoke._api(port, "POST", "/api/folders",
                            {"path": str(tmp_path / "docs"), "name": "Docs"})["folder"]
        created = smoke._api(port, "POST", "/api/teams",
                             {"name": "E2E Topics", "project_slug": "default", "mode": "mention",
                              "context_folders": [folder["id"]]})
        assert created["ok"], created
        team = created["team"]
        assert team["mode"] == "mention" and team["topics"][0]["topic_id"] == "main"
        # 同一身份（agent=dev）两个实例，昵称相同——只能靠短 ID 区分（P08-02）。
        a = smoke._api(port, "POST", f"/api/teams/{team['id']}/members",
                       {"agent_id": "dev", "display_name": "Dev"})["member"]
        b = smoke._api(port, "POST", f"/api/teams/{team['id']}/members",
                       {"agent_id": "dev", "display_name": "Dev"})["member"]
        assert a["agent_id"] == b["agent_id"] == "dev" and a["instance_id"] != b["instance_id"]
        # 夹具里的 team 是建队时的快照（无成员）——重读一次，带成员行与标签。
        team = smoke._api(port, "GET", f"/api/teams/{team['id']}")["team"]
        assert [m["instance_id"] for m in team["members"]] == [a["instance_id"], b["instance_id"]]
        with sync_playwright() as pw:
            browser, page = smoke._new_page(pw)
            try:
                yield page, port, team, folder
            finally:
                browser.close()
    finally:
        smoke._stop(proc, log)


def _open_team_ready(page, timeout_s: float = 20.0) -> None:
    """团队页就绪 = 目标团队已是当前团队。以右栏顶栏团队名为准：2026-12-19 起
    <640px 视口的团队列表是收起的抽屉，列表行不可见，不能再等它 visible。"""
    import time as _t

    name = page.locator('[data-testid="team-name"]')
    deadline = _t.time() + timeout_s
    while _t.time() < deadline:
        if name.count() and (name.first.inner_text() or "").strip() == "E2E Topics":
            return
        page.wait_for_timeout(100)
    got = name.first.inner_text() if name.count() else None
    raise AssertionError(f"team not selected: {got!r}")


def _open_team(page, port):
    page.goto(f"http://127.0.0.1:{port}/team")
    _open_team_ready(page)


def _count_invokes(page) -> list:
    """记下页面发出的 invoke 帧（断言「零请求」看 WS 帧，不看 UI 自述）。"""
    frames: list = []

    def _on_ws(ws):
        ws.on("framesent", lambda f: frames.append(f) if '"invoke"' in str(f) else None)

    page.on("websocket", _on_ws)
    return frames


def _deliveries(port, team_id: str, topic_id: str) -> list:
    return smoke._api(port, "GET", f"/api/teams/{team_id}/topics/{topic_id}/deliveries")["deliveries"]


def test_p08_02_topic_tabs_and_instance_menu(topics_page):
    from playwright.sync_api import expect

    page, port, team, _folder = topics_page
    _open_team(page, port)
    bar = page.get_by_role("tablist", name="Topics")
    tabs = bar.get_by_role("tab")
    expect(tabs).to_have_count(1)  # 旧群 / 新群都只有隐式默认话题
    mode = page.locator('[data-testid="team-mode"] select').first
    expect(mode).to_have_value("mention")  # 建队时选的点名模式

    # 新建话题 → 两个 tab，新话题被选中（对话列切到它的公共流）。
    page.get_by_role("button", name="New topic").click()
    box = page.get_by_label("Topic title")
    box.fill("Q1")
    box.press("Enter")
    expect(tabs).to_have_count(2)
    expect(bar.locator('[role="tab"][aria-selected="true"]')).to_contain_text("Q1")
    topics = smoke._api(port, "GET", f"/api/teams/{team['id']}/topics")["topics"]
    q1 = next(tp for tp in topics if tp["title"] == "Q1")
    assert q1["state"] == "active" and q1["budget"]["used"] == 0

    # @ 菜单：两个同身份实例都在，标签带短 ID 且互不相同（不按 agent_id 猜首个）。
    ta = page.locator("textarea:visible").first
    ta.click()
    ta.fill("@")
    page.wait_for_timeout(800)
    opts = page.locator('[role="option"]')
    assert opts.count() >= 2, "@ menu must list both instances of the same agent"
    labels = [opts.nth(i).inner_text() for i in range(opts.count())]
    member_labels = [x for x in labels if "Dev" in x]
    assert len(member_labels) == 2 and member_labels[0] != member_labels[1], labels

    # 选中第二个实例（按短 ID 定位，不依赖菜单顺序）并发送 → 只向该实例投递
    # 一次（台账为证），且落在 Q1 话题；署名 = 昵称 ·短ID。
    second = team["members"][1]
    short = second["instance_id"][-4:]
    opt = page.locator('[role="option"]').filter(has_text=f"#{short}")
    assert opt.count() == 1, "detail line must carry the instance short id"
    opt.click()
    ta.click()
    ta.press_sequentially("please review", delay=5)
    ta.press("Enter")
    # 轮询等回执落账（成员会话按需创建 + turn 启动有耗时；CI 慢机器放大）。
    import time as _t

    deadline = _t.time() + 25
    rows = []
    while _t.time() < deadline:
        rows = _deliveries(port, team["id"], q1["topic_id"])
        if rows and rows[0]["state"] not in ("pending", "queued"):
            break
        page.wait_for_timeout(400)
    assert len(rows) == 1, rows
    assert rows[0]["target_instance"] == second["instance_id"]
    assert rows[0]["target_label"] == f"Dev ·{short}"
    # 回执三态：隔离 sidecar 的模型端点是死的，turn 可能没在 ack 窗口内登记 →
    # stalled（待核实，零自动重发）。「恰好一次 delivered」的确定性断言在
    # tests/api/test_team_topics.py（fake turn 记录投递次数）。
    assert rows[0]["state"] in ("delivered", "stalled")
    assert _deliveries(port, team["id"], "main") == []  # 默认话题无 Q1 的工作记录


def test_p09_05_stop_locks_composer_and_resume_without_replay(topics_page):
    from playwright.sync_api import expect

    page, port, team, _folder = topics_page
    tid = team["id"]
    q1 = smoke._api(port, "POST", f"/api/teams/{tid}/topics", {"title": "Q1"})["topic"]
    invokes = _count_invokes(page)  # 先挂监听再打开页面：WS 在页面加载时建立
    _open_team(page, port)
    page.get_by_role("tablist", name="Topics").get_by_role("tab", name="Q1").click()
    expect(page.get_by_role("tablist", name="Topics").locator('[role="tab"][aria-selected="true"]')).to_contain_text("Q1")
    expect(page.get_by_test_id("topic-locked")).to_have_count(0)

    # 停止前公共流里有一条用户消息（停止后仍可查阅）。
    ta = page.locator("textarea:visible").first
    ta.click()
    ta.press_sequentially("before stop", delay=5)
    ta.press("Enter")
    page.get_by_text("before stop").first.wait_for(state="visible")
    before = len(invokes)
    assert before == 1, invokes

    page.get_by_test_id("topic-stop").click()
    locked = page.get_by_test_id("topic-locked")
    expect(locked).to_be_visible()
    expect(locked).to_contain_text("Discussion stopped")
    # Composer 硬禁用（不是只盖遮罩）：输入框 readonly、发送按钮 disabled 且带原因；
    # 提示条不盖住发送区（两者同时在视口内可见）。
    box = page.get_by_test_id("composer-input-locked")
    expect(box).to_be_visible()
    expect(box).not_to_be_editable()
    expect(box).to_have_attribute("data-lock-reason", "Discussion stopped")
    send = page.get_by_test_id("composer-send-locked")
    expect(send).to_be_disabled()
    expect(send).to_have_attribute("title", "Discussion stopped")
    # Enter / 打字 / 程序派发键盘事件 / 程序 click：全部零 invoke 帧，输入框保持空。
    box.focus()
    page.keyboard.type("typed while locked")
    page.keyboard.press("Enter")
    box.evaluate("el => el.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', bubbles: true}))")
    send.evaluate("el => el.click()")
    page.wait_for_timeout(700)
    assert len(invokes) == before, "locked composer must not send any invoke frame"
    expect(box).to_have_value("")
    # 查阅：停止前的消息仍在；切换：锁只属于 Q1，Main 话题照常可输入；切回再锁。
    expect(page.get_by_text("before stop").first).to_be_visible()
    tabs = page.get_by_role("tablist", name="Topics")
    tabs.get_by_role("tab", name="Main").click()
    expect(page.get_by_test_id("topic-locked")).to_have_count(0)
    expect(page.get_by_test_id("composer-input-locked")).to_have_count(0)
    expect(page.locator("textarea:visible").first).to_be_editable()
    tabs.get_by_role("tab", name="Q1").click()
    expect(page.get_by_test_id("topic-locked")).to_be_visible()
    assert len(invokes) == before

    # runtime 侧同样零投递（硬禁用是可见的，不是唯一闸门）。
    r = smoke._api(port, "POST", f"/api/teams/{tid}/deliver",
                   {"instance_id": team["members"][0]["instance_id"], "text": "after stop",
                    "topic_id": q1["topic_id"]})
    assert r["receipt"] == "failed" and r["reason"] == "topic_stopped", r
    stopped = next(tp for tp in smoke._api(port, "GET", f"/api/teams/{tid}/topics")["topics"]
                   if tp["topic_id"] == q1["topic_id"])
    assert stopped["state"] == "stopped"

    page.get_by_test_id("topic-resume-inline").click()
    expect(page.get_by_test_id("topic-locked")).to_have_count(0)
    resumed = next(tp for tp in smoke._api(port, "GET", f"/api/teams/{tid}/topics")["topics"]
                   if tp["topic_id"] == q1["topic_id"])
    assert resumed["state"] == "active"
    assert resumed["generation"] == stopped["generation"] + 1
    assert resumed["budget"]["used"] == 0
    # 续开不重放：台账里没有新投递。
    page.wait_for_timeout(1200)
    assert _deliveries(port, tid, q1["topic_id"]) == []


def test_p09_04_receipts_panel_lists_states_without_resend(topics_page):
    from playwright.sync_api import expect

    page, port, team, _folder = topics_page
    tid = team["id"]
    first = team["members"][0]["instance_id"]
    # 一次真实投递（假模型下成员 turn 会失败，但回执仍落账）+ 一次同键重放。
    r = smoke._api(port, "POST", f"/api/teams/{tid}/deliver",
                   {"instance_id": first, "text": "one", "action_key": "k-ui"})
    replay = smoke._api(port, "POST", f"/api/teams/{tid}/deliver",
                        {"instance_id": first, "text": "one", "action_key": "k-ui"})
    assert replay.get("replay") is True
    rows = _deliveries(port, tid, "main")
    assert len(rows) == 1 and rows[0]["delivery_id"] == r["delivery_id"]

    _open_team(page, port)
    page.get_by_test_id("topic-receipts-toggle").click()
    panel = page.get_by_test_id("topic-deliveries")
    expect(panel).to_be_visible()
    expect(panel.locator("li")).to_have_count(1)
    # 逐人状态有文字（不只靠颜色）；面板里没有任何重发 / 投递按钮。
    assert panel.locator("li").first.get_attribute("data-receipt") in {
        "delivered", "blocked", "unconfirmed", "queued", "stopped", "failed", "pending",
    }
    assert panel.get_by_role("button").count() == 1  # 只有关闭（delivered / stalled 没有重试入口）
    assert panel.get_by_test_id("topic-retry").count() == 0
    assert r["receipt"] in ("delivered", "stalled")


# --------------------------------------------------------------------------- #
# P09 证据：桌面 / 窄屏 × 中英 × 深浅 × 放大
# --------------------------------------------------------------------------- #
_EVIDENCE_DIR = Path(os.environ.get("GINNO_TEAM_EVIDENCE_DIR")
                     or (smoke._REPO / "dist" / "team-p09-evidence"))
# 390（手机）/ 1280（小笔记本）/ 1440（桌面）：窄屏与放大叠加才暴露溢出。
_VIEWPORTS = {"desktop": {"width": 1440, "height": 900}, "narrow": {"width": 390, "height": 844},
              "laptop": {"width": 1280, "height": 720}}
_LANGS = {"zh": ("zh-CN", "讨论已停止"), "en": ("en", "Discussion stopped")}
_THEMES = ("light", "dark")
_ZOOMS = (1.0, 1.5)


def test_p09_evidence_lock_banner_and_disabled_composer(topics_page):
    """停止态在 2 视口 × 2 语言 × 2 主题 × 2 缩放下：提示条与被禁用的输入框 /
    发送键都在视口内可见、文字带原因；截图 + manifest 落证据目录。"""
    from playwright.sync_api import expect

    page0, port, team, _folder = topics_page
    tid = team["id"]
    q1 = smoke._api(port, "POST", f"/api/teams/{tid}/topics", {"title": "Q1"})["topic"]
    smoke._api(port, "POST", f"/api/teams/{tid}/topics/{q1['topic_id']}/stop")
    browser = page0.context.browser
    _EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    manifest = []
    for vp_name, vp in _VIEWPORTS.items():
        for lang, (locale, marker) in _LANGS.items():
            # 语言以 settings 为准（挂载后拉 settings 校正 localStorage 镜像）。
            smoke._api(port, "PATCH", "/api/settings", {"language": locale})
            for theme in _THEMES:
                for zoom in _ZOOMS:
                    # 放大 = 桌面浏览器缩放：CSS 视口 ÷ zoom、DPR × zoom（物理像素不变，
                    # 内容等比变大，vh 随之正确）。CSS `zoom` 不缩放 vh，不能用它模拟。
                    css_vp = {k: round(v / zoom) for k, v in vp.items()}
                    ctx = browser.new_context(viewport=css_vp, locale=locale,
                                              device_scale_factor=2 * zoom, color_scheme=theme)
                    ctx.add_init_script(
                        f"window.localStorage.setItem('ginno.language', {json.dumps(locale)});"
                        f"window.localStorage.setItem('ginno-theme', {json.dumps(theme)});"
                    )
                    page = ctx.new_page()
                    try:
                        page.goto(f"http://127.0.0.1:{port}/team")
                        _open_team_ready(page)
                        page.get_by_role("tablist").filter(has=page.get_by_role("tab", name="Q1")).get_by_role("tab", name="Q1").click()  # 名称随语言变
                        locked = page.get_by_test_id("topic-locked")
                        expect(locked).to_be_visible()
                        expect(locked).to_contain_text(marker)
                        box = page.get_by_test_id("composer-input-locked")
                        send = page.get_by_test_id("composer-send-locked")
                        expect(box).not_to_be_editable()
                        expect(send).to_be_disabled()
                        resume = page.get_by_test_id("topic-resume-inline")
                        # 用 bbox 判定在视口内（提示条 / 输入框 / 发送键 / 续开都不能被挤出屏幕）。
                        vw, vh = css_vp["width"], css_vp["height"]
                        overflow_x = page.evaluate(
                            "document.documentElement.scrollWidth > window.innerWidth + 1")
                        # 竖向：允许滚动后可达（窄屏布局比视口高）；横向溢出记进 manifest 供主审判断。
                        needed_scroll = []
                        for label, loc in (("banner", locked), ("input", box), ("send", send), ("resume", resume)):
                            bb = loc.bounding_box()
                            assert bb, f"{vp_name}/{lang}/{theme}/{zoom}: {label} has no box"
                            if not (bb["y"] >= 0 and bb["y"] + bb["height"] <= vh + 1):
                                loc.scroll_into_view_if_needed()
                                needed_scroll.append(label)
                                bb2 = loc.bounding_box()
                                assert bb2 and bb2["y"] >= 0 and bb2["y"] + bb2["height"] <= vh + 1, (
                                    f"{vp_name}/{lang}/{theme}/{zoom}: {label} unreachable by scroll", bb2)
                                loc.scroll_into_view_if_needed()  # 回到原位拍首屏
                        locked.scroll_into_view_if_needed()
                        name = f"p09-stopped-{vp_name}-{lang}-{theme}-zoom{zoom}.png"
                        page.screenshot(path=str(_EVIDENCE_DIR / name), full_page=False)
                        manifest.append({"file": name, "viewport": vp_name, "css_size": css_vp, "lang": lang,
                                         "theme": theme, "zoom": zoom, "marker": marker,
                                         "composer_readonly": True, "send_disabled": True,
                                         "overflow_x": overflow_x, "needs_scroll": needed_scroll})
                    finally:
                        ctx.close()
    assert len(manifest) == 24, len(manifest)
    (_EVIDENCE_DIR / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
    print(f"\n[P09 evidence] {len(manifest)} screenshots → {_EVIDENCE_DIR}")


# --------------------------------------------------------------------------- #
# P08-03 话题目录授权：按话题明确授予 / 撤销成员目录（团队页）
# --------------------------------------------------------------------------- #
def _topic(port, team_id: str, topic_id: str) -> dict:
    return next(tp for tp in smoke._api(port, "GET", f"/api/teams/{team_id}/topics")["topics"]
                if tp["topic_id"] == topic_id)


def _member_topic_sid(port, team_id: str, topic_id: str, instance_id: str) -> str:
    return str((_topic(port, team_id, topic_id).get("member_sessions") or {})
               .get(instance_id, {}).get("active_sid") or "")


def _session_context(port, sid: str) -> dict:
    return smoke._api(port, "GET", f"/api/sessions/{sid}/context")["session"]


def _tab_to_switch(page) -> None:
    """真实键盘焦点：从页面当前焦点起按 Tab，直到焦点落在目录开关上（顺序可达）。"""
    for _ in range(60):
        if page.evaluate(
            "(() => { const a = document.activeElement; "
            "return !!a && a.getAttribute && a.getAttribute('data-testid') === 'topic-mount-switch'; })()"
        ):
            return
        page.keyboard.press("Tab")
    raise AssertionError("topic mount switch not reachable by Tab")


def test_p08_03_mount_grant_revoke_tightens_member_session(topics_page):
    """团队页授予 → 成员在本话题的会话立即可读该目录；撤销 → 同一会话拒读；
    另一位成员的会话全程不变。授权状态以 runtime 的会话 context 为准，不看 UI 自述。"""
    from playwright.sync_api import expect

    page, port, team, folder = topics_page
    tid = team["id"]
    a, b = team["members"][0], team["members"][1]
    b_default_before = _session_context(port, b["session_id"])
    q1 = smoke._api(port, "POST", f"/api/teams/{tid}/topics", {"title": "Q1"})["topic"]
    _open_team(page, port)
    bar = page.get_by_role("tablist", name="Topics")
    toggle = page.get_by_test_id("topic-mounts-toggle")
    # 默认话题（旧群兼容）：沿用团队共享目录，开关禁用并说明原因。
    expect(toggle).to_be_disabled()
    bar.get_by_role("tab", name="Q1").click()
    expect(toggle).to_be_enabled()
    toggle.click()
    panel = page.get_by_test_id("topic-mounts")
    expect(panel).to_be_visible()
    sw = panel.locator(f'[data-testid="topic-mount-switch"][data-folder="{folder["id"]}"]')
    expect(sw).to_have_count(2)  # 两个成员各一格
    # 一开始都没授予。
    for i in range(2):
        expect(sw.nth(i)).to_have_attribute("aria-checked", "false")

    # 先让 a 在 Q1 有会话（API 投递一条按需创建；隔离 sidecar 的模型端点是死的，
    # 回执 stalled 但会话已建），再从 UI 授予——验证「已建会话」同步，不是只对
    # 新会话生效。@ 菜单的 UI 投递路径由 p08_02 覆盖。
    # deliver 要等成员 ack（死模型端点 → 等满 ack 窗口才回 stalled），会超过
    # smoke._api 的 10s 超时：后台线程发，前台轮询会话是否已建。
    import threading
    import time as _t

    threading.Thread(target=smoke._api, daemon=True, args=(port, "POST", f"/api/teams/{tid}/deliver"),
                     kwargs={"body": {"instance_id": a["instance_id"], "text": "hello",
                                      "topic_id": q1["topic_id"],
                                      "action_key": f"p08-mount-{a['instance_id']}"}}).start()

    sid_a = ""
    deadline = _t.time() + 25
    while _t.time() < deadline and not sid_a:
        sid_a = _member_topic_sid(port, tid, q1["topic_id"], a["instance_id"])
        if not sid_a:
            page.wait_for_timeout(400)
    assert sid_a, "member topic session must be created on delivery"
    assert _session_context(port, sid_a)["context_folders"] == []

    if not panel.is_visible():  # 发消息时面板被关掉就重新打开；已开着不重复点（再点是收起）
        toggle.click()
    panel.wait_for(state="visible")
    sw_a = panel.locator(
        f'[data-testid="topic-mount-switch"][data-folder="{folder["id"]}"][data-instance="{a["instance_id"]}"]')
    sw_a.click()
    expect(sw_a).to_have_attribute("aria-checked", "true")
    assert _topic(port, tid, q1["topic_id"])["mounts"] == [
        {"folder": folder["id"], "instance_ids": [a["instance_id"]]}]
    ctx = _session_context(port, sid_a)
    assert ctx["context_folders"] == [folder["id"]], ctx
    assert any(d.get("id") == folder["id"] and not d.get("missing") for d in
               smoke._api(port, "GET", f"/api/sessions/{sid_a}/context")["context_dirs"])

    # 撤销：同一会话（sid 不变）的 context 立即清空；目录库条目与团队授权不动。
    sw_a.click()
    expect(sw_a).to_have_attribute("aria-checked", "false")
    assert _topic(port, tid, q1["topic_id"])["mounts"] == []
    assert _session_context(port, sid_a)["context_folders"] == []
    assert _member_topic_sid(port, tid, q1["topic_id"], a["instance_id"]) == sid_a
    assert smoke._api(port, "GET", f"/api/folders/{folder['id']}").get("ok", True)
    # 刷新页面：开关状态来自 runtime（无本地乐观缓存残留）。
    page.reload()
    page.get_by_test_id("topic-mounts-toggle").click()
    expect(page.locator(f'[data-testid="topic-mount-switch"][data-instance="{a["instance_id"]}"]')
           .first).to_have_attribute("aria-checked", "false")
    # 另一位成员：Q1 没有会话、也没有授权；其默认会话的 context 全程不变
    # （授予 / 撤销 a 不碰 b，也不碰默认话题）。
    assert _member_topic_sid(port, tid, q1["topic_id"], b["instance_id"]) == ""
    assert _session_context(port, b["session_id"]) == b_default_before


def test_p08_03_mount_panel_and_stopped_state_reachable(topics_page):
    """390（100% / 150%）/ 1280（100% / 200%）放大 = CSS 视口 ÷ zoom、DPR × zoom，
    与 p09 证据同法）：目录授权面板与停止态提示在视口内可达、文档无横向溢出、
    表格在面板内滚动、开关靠真实 Tab 焦点可达且 focus-visible 有可见轮廓、键盘
    Space 能切换；停止态下仍可撤销目录（收紧权限不受讨论锁影响）。
    2026-12-19 布局修复后 390 @200% = 195 CSS px 一并覆盖（左栏改抽屉，见
    test_packaged_ui_a13_space_layout.py）。"""
    from playwright.sync_api import expect

    page0, port, team, folder = topics_page
    tid = team["id"]
    a = team["members"][0]
    q1 = smoke._api(port, "POST", f"/api/teams/{tid}/topics", {"title": "Q1"})["topic"]
    browser = page0.context.browser
    _EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    manifest = []
    # 2026-12-19：团队左栏 <640px 改为抽屉后，390@200%（195 CSS px）不再把对话列挤出，
    # 纳入本用例（此前作为已知限制排除）。
    for vp_name, zoom in (("narrow", 1.0), ("narrow", 1.5), ("narrow", 2.0), ("laptop", 1.0), ("laptop", 2.0)):
        vp = _VIEWPORTS[vp_name]
        if True:
            css_vp = {k: round(v / zoom) for k, v in vp.items()}
            ctx = browser.new_context(viewport=css_vp, locale="en",
                                      device_scale_factor=2 * zoom, color_scheme="light")
            ctx.add_init_script("window.localStorage.setItem('ginno.language', 'en');"
                                "window.localStorage.setItem('ginno-theme', 'light');")
            page = ctx.new_page()
            tag = f"{vp_name}-zoom{zoom}"
            try:
                smoke._api(port, "POST", f"/api/teams/{tid}/topics/{q1['topic_id']}/resume")
                page.goto(f"http://127.0.0.1:{port}/team")
                _open_team_ready(page)
                page.get_by_role("tablist").filter(has=page.get_by_role("tab", name="Q1")).get_by_role("tab", name="Q1").click()
                vw, vh = css_vp["width"], css_vp["height"]
                toggle = page.get_by_test_id("topic-mounts-toggle")
                toggle.scroll_into_view_if_needed()
                bb = toggle.bounding_box()
                assert bb and bb["x"] >= 0 and bb["x"] + bb["width"] <= vw + 1, (tag, bb)
                expect(toggle).to_be_enabled()
                # 真实键盘：聚焦开关按钮 → Enter 打开面板 → Tab 顺序走到第一个目录开关。
                toggle.focus()
                assert page.evaluate("document.activeElement?.getAttribute('data-testid')") == "topic-mounts-toggle"
                page.keyboard.press("Enter")
                panel = page.get_by_test_id("topic-mounts")
                expect(panel).to_be_visible()
                _tab_to_switch(page)
                focused = page.evaluate(
                    "(() => { const a = document.activeElement; const cs = getComputedStyle(a);"
                    " return {tid: a.getAttribute('data-testid'), checked: a.getAttribute('aria-checked'),"
                    " outline: cs.outlineStyle, width: cs.outlineWidth}; })()")
                assert focused["tid"] == "topic-mount-switch", focused
                assert focused["checked"] == "false", focused
                assert focused["outline"] != "none" and focused["width"] not in ("0", "0px"), focused
                page.keyboard.press("Space")  # 键盘授予
                first = panel.locator('[data-testid="topic-mount-switch"]').first
                expect(first).to_have_attribute("aria-checked", "true")
                page.wait_for_timeout(500)
                mounts = _topic(port, tid, q1["topic_id"])["mounts"]
                assert len(mounts) == 1 and mounts[0]["folder"] == folder["id"], mounts
                # 每个开关：在视口内（可滚动到达），文档不横向溢出。
                switches = panel.locator('[data-testid="topic-mount-switch"]')
                for i in range(switches.count()):
                    loc = switches.nth(i)
                    loc.scroll_into_view_if_needed()
                    bb = loc.bounding_box()
                    assert bb and bb["x"] >= 0 and bb["x"] + bb["width"] <= vw + 1, (tag, i, bb)
                    assert bb["y"] >= 0 and bb["y"] + bb["height"] <= vh + 1, (tag, i, bb)
                overflow_x = page.evaluate("document.documentElement.scrollWidth > window.innerWidth + 1")
                assert not overflow_x, f"{tag}: document overflows horizontally"
                page.screenshot(path=str(_EVIDENCE_DIR / f"p08-mounts-{tag}.png"))

                # 停止态：提示条 + 硬禁用输入框 + 续开在视口内；目录开关仍可用并能撤销。
                smoke._api(port, "POST", f"/api/teams/{tid}/topics/{q1['topic_id']}/stop")
                locked = page.get_by_test_id("topic-locked")
                expect(locked).to_be_visible()
                expect(page.get_by_test_id("composer-input-locked")).not_to_be_editable()
                for label, loc in (("banner", locked), ("resume", page.get_by_test_id("topic-resume-inline"))):
                    loc.scroll_into_view_if_needed()
                    bb = loc.bounding_box()
                    assert bb and bb["y"] >= 0 and bb["y"] + bb["height"] <= vh + 1, (tag, label, bb)
                expect(toggle).to_be_enabled()
                first.click()  # 撤销
                expect(first).to_have_attribute("aria-checked", "false")
                page.wait_for_timeout(500)
                assert _topic(port, tid, q1["topic_id"])["mounts"] == []
                assert not page.evaluate("document.documentElement.scrollWidth > window.innerWidth + 1"), tag
                page.screenshot(path=str(_EVIDENCE_DIR / f"p08-mounts-stopped-{tag}.png"))
                manifest.append({"tag": tag, "css_size": css_vp, "zoom": zoom, "overflow_x": False,
                                 "focus_visible_outline": focused})
            finally:
                ctx.close()
    assert len(manifest) == 5, manifest
    (_EVIDENCE_DIR / "p08-mounts-manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
    print(f"\n[P08 evidence] {len(manifest)} contexts → {_EVIDENCE_DIR}")
