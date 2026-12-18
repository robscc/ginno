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
   三态、没有重发按钮。
"""

from __future__ import annotations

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
        created = smoke._api(port, "POST", "/api/teams",
                             {"name": "E2E Topics", "project_slug": "default", "mode": "mention"})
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
                yield page, port, team
            finally:
                browser.close()
    finally:
        smoke._stop(proc, log)


def _open_team(page, port):
    page.goto(f"http://127.0.0.1:{port}/team")
    page.locator('[aria-current="true"][role="button"]').filter(has_text="E2E Topics").wait_for()


def _deliveries(port, team_id: str, topic_id: str) -> list:
    return smoke._api(port, "GET", f"/api/teams/{team_id}/topics/{topic_id}/deliveries")["deliveries"]


def test_p08_02_topic_tabs_and_instance_menu(topics_page):
    from playwright.sync_api import expect

    page, port, team = topics_page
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

    page, port, team = topics_page
    tid = team["id"]
    q1 = smoke._api(port, "POST", f"/api/teams/{tid}/topics", {"title": "Q1"})["topic"]
    _open_team(page, port)
    page.get_by_role("tablist", name="Topics").get_by_role("tab", name="Q1").click()
    expect(page.get_by_role("tablist", name="Topics").locator('[role="tab"][aria-selected="true"]')).to_contain_text("Q1")
    expect(page.get_by_test_id("topic-locked")).to_have_count(0)

    page.get_by_test_id("topic-stop").click()
    locked = page.get_by_test_id("topic-locked")
    expect(locked).to_be_visible()
    expect(locked).to_contain_text("Discussion stopped")

    # runtime 侧同样零投递（遮罩是可见禁用，不是唯一闸门）。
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

    page, port, team = topics_page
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
    assert panel.get_by_role("button").count() == 1  # 只有关闭
    assert r["receipt"] in ("delivered", "stalled")
