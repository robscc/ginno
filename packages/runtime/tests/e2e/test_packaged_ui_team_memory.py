"""Packaged-UI e2e: 团队记忆审核弹窗（P06 候选审核 × P08 私有条目授权）。

覆盖的是本批接入的真实用户流程（此前 api/team_memory.py 有接口、无入口）：
1. 候选预览 → 接受为**该实例**笔记（默认去向）→ notes.md 多一行；拒绝的候选消失。
2. 主会话候选 → 共享到团队必须**二次确认**（React 自绘确认步，不是原生对话框）：
   第一步只出现确认框、TEAM.md 不动；确认后才写入。
3. 私有条目授权：每群每实例明确勾选条目 → 保存 → 服务端 granted 精确等于勾选集；
   总开关关闭时界面说明「授权不生效」；撤销（全量清空）后 granted == []。
4. 桌面与窄屏：关键控件完整在视口内，并留截图证据。
5. 切换团队不串回包：A 团队弹窗关闭后打开 B 团队，候选列表是 B 的。

隔离 sidecar（临时 GINNO_HOME + GINNO_FAKE_LLM=1，零外部请求）；断言打在服务端
状态与请求数上，不做视觉判断。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest
import test_packaged_ui_tasks_overview as harness
from playwright.sync_api import expect, sync_playwright

pytestmark = pytest.mark.e2e

SHOTS = Path(os.environ.get("GINNO_E2E_SHOTS", "/tmp/ginno-e2e-shots")) / "team-memory"


@pytest.fixture
def team_app(tmp_path, monkeypatch):
    harness._require_runtime()
    settings = harness._settings()
    monkeypatch.setattr(harness, "_settings", lambda: {**settings, "language": "zh-CN"})

    port = harness._free_port()
    proc, log = harness._spawn(tmp_path, port)
    try:
        harness._wait_health(port)
        created = harness._api(port, "POST", "/api/teams", {"name": "记忆审核团队", "project_slug": "default"})
        team = created["team"]
        member = harness._api(port, "POST", f"/api/teams/{team['id']}/members", {"agent_id": "writer"})["member"]
        other = harness._api(port, "POST", "/api/teams", {"name": "另一个团队", "project_slug": "default"})["team"]
        with sync_playwright() as pw:
            browser, page = harness._new_page(pw)
            page.add_init_script("window.localStorage.setItem('ginno.language', 'zh-CN')")  # 后注册者覆盖 en
            page.set_viewport_size({"width": 1280, "height": 800})
            try:
                yield page, port, team, member, other
            finally:
                browser.close()
    finally:
        harness._stop(proc, log)


def _candidates_file(tmp_path: Path, team_id: str, instance_id: str = "") -> Path:
    base = tmp_path / "teams" / team_id
    return (base / "members" / instance_id if instance_id else base) / "memory-candidates.jsonl"


def _seed(tmp_path: Path, team_id: str, instance_id: str, n: int, text: str) -> list[str]:
    path = _candidates_file(tmp_path, team_id, instance_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    ids = []
    with open(path, "a", encoding="utf-8") as fh:
        for i in range(n):
            cid = f"cand-{team_id[:6]}-{instance_id[:6]}-{text[:4]}-{i}"
            ids.append(cid)
            fh.write(json.dumps({"id": cid, "session_id": "s", "agent_id": "writer", "instance_id": instance_id,
                                 "team_id": team_id, "team_role": "member" if instance_id else "main",
                                 "timestamp": time.time() + i, "content": f"{text} {i}", "cited": False,
                                 "scope": "team"}, ensure_ascii=False) + "\n")
    return ids


def _open(page, port, name):
    page.goto(f"http://127.0.0.1:{port}/team", wait_until="load")
    _switch_team(page, name)


def _switch_team(page, name):
    """侧栏团队列表里点到目标团队（缺省选中的是最近建的，不一定是它）。"""
    page.locator('[role="button"]').filter(has_text=name).first.wait_for(timeout=20_000)
    current = page.locator('[aria-current="true"][role="button"]')
    if current.count() == 0 or name not in (current.first.text_content() or ""):
        page.locator('[role="button"]').filter(has_text=name).first.click()
    current.filter(has_text=name).wait_for(timeout=20_000)


def _modal(page):
    page.get_by_test_id("team-memory-review-open").click()
    modal = page.get_by_test_id("team-memory-modal")
    expect(modal).to_be_visible()
    return modal


def test_team_memory_review_candidates_and_grants(team_app, tmp_path):
    page, port, team, member, _other = team_app
    tid, iid = team["id"], member["instance_id"]
    _seed(tmp_path, tid, iid, 2, "成员候选")
    _seed(tmp_path, tid, "", 1, "主会话候选")
    expect_ids = harness._api(port, "GET", f"/api/teams/{tid}/memory-candidates")["candidates"]
    assert len(expect_ids) == 3

    _open(page, port, "记忆审核团队")
    modal = _modal(page)
    modal.get_by_test_id("tmm-tab-candidates").click()
    rows = modal.get_by_test_id("tmm-candidate")
    expect(rows).to_have_count(3)

    # 1. 预览：来源与去向在行上可见（成员 → 实例笔记；主会话 → TEAM.md 全员可见）
    row_m = rows.filter(has_text="成员候选 0")
    expect(row_m).to_contain_text("该实例笔记")
    row_main = rows.filter(has_text="主会话候选 0")
    expect(row_main).to_contain_text("全员可见")

    # 2. 接受成员候选 → 默认进该实例 notes.md；TEAM.md 不存在；候选 -1
    with page.expect_response(lambda r: r.url.endswith(f"/api/teams/{tid}/memory-candidates/review")) as resp:
        row_m.get_by_test_id("tmm-accept-notes").click()
    body = resp.value.request.post_data_json
    assert body["action"] == "accept" and body["target"] == "notes" and body["confirm"] is True, body
    expect(modal.get_by_test_id("tmm-notice")).to_contain_text("已接受 1 条")
    notes = (tmp_path / "teams" / tid / "members" / iid / "notes.md").read_text(encoding="utf-8")
    assert notes == "- 成员候选 0\n", notes
    assert not (tmp_path / "teams" / tid / "TEAM.md").exists()
    expect(rows).to_have_count(2)

    # 3. 拒绝另一条成员候选 → 候选 -1，notes 不变
    rows.filter(has_text="成员候选 1").get_by_test_id("tmm-reject").click()
    expect(rows).to_have_count(1)
    assert (tmp_path / "teams" / tid / "members" / iid / "notes.md").read_text(encoding="utf-8") == "- 成员候选 0\n"

    # 4. 主会话候选共享到团队：二次确认。第一步只出确认框、不发请求、TEAM.md 仍不存在
    row_main = modal.get_by_test_id("tmm-candidate").filter(has_text="主会话候选 0")
    review_calls = []
    page.on("request", lambda r: review_calls.append(r) if r.url.endswith("/memory-candidates/review") else None)
    row_main.get_by_test_id("tmm-accept-team").click()
    confirm = modal.get_by_test_id("tmm-team-confirm")
    expect(confirm).to_contain_text("对全团队公开")
    assert len(review_calls) == 0, "第一步不得发出审核请求"
    assert not (tmp_path / "teams" / tid / "TEAM.md").exists()
    page.screenshot(path=str(SHOTS / "desktop-team-confirm.png"))
    confirm.get_by_test_id("tmm-team-confirm-yes").click()
    expect(modal.get_by_test_id("tmm-notice")).to_contain_text("已共享 1 条到 TEAM.md")
    assert len(review_calls) == 1 and review_calls[0].post_data_json["target"] == "team"
    assert (tmp_path / "teams" / tid / "TEAM.md").read_text(encoding="utf-8") == "- 主会话候选 0\n"
    expect(modal.get_by_test_id("tmm-empty")).to_be_visible()
    page.screenshot(path=str(SHOTS / "desktop-candidates.png"))

    # 5. 私有条目授权：给 writer 建两条私有条目，只勾第一条
    base = f"/api/agents/writer/memories"
    keep = harness._api(port, "POST", base, {"text": "SENTINEL 授权给本群的条目"})["entry"]["id"]
    hide = harness._api(port, "POST", base, {"text": "SENTINEL 不授权的条目"})["entry"]["id"]
    modal.get_by_test_id("tmm-tab-grants").click()
    grant = modal.locator(f'[data-testid="tmm-grant"][data-scope="member:{iid}"]')
    expect(grant.get_by_test_id("tmm-entry")).to_have_count(2)  # 切到授权页时重读条目（打开弹窗后才建的条目也在）
    # 主会话未绑定智能体：没有可授权对象，界面明说而不是留一张空表
    expect(modal.locator('[data-testid="tmm-grant"][data-scope="main"]').get_by_test_id("tmm-grant-no-agent")).to_be_visible()
    # 默认先审 / 团队隔离：总开关关着 → 界面明确说明「授权也不生效」
    expect(grant.get_by_test_id("tmm-team-private")).not_to_be_checked()
    expect(grant.get_by_test_id("tmm-switch-state")).to_contain_text("读不到任何私有条目")
    expect(modal.get_by_test_id("tmm-grant-risk")).to_contain_text("公开")
    expect(grant.get_by_test_id("tmm-grant-save")).to_be_disabled()  # 未改动不可提交
    grant.locator(f'[data-entry-id="{keep}"]').get_by_test_id("tmm-entry-check").check()
    grant.get_by_test_id("tmm-grant-save").click()
    expect(modal.get_by_test_id("tmm-notice")).to_contain_text("授权已保存")
    url = f"/api/teams/{tid}/private-memory"
    views = {g["scope"]: g for g in harness._api(port, "GET", url)["grants"]}
    assert views[f"member:{iid}"]["entries"] == [keep] and hide not in views[f"member:{iid}"]["entries"]
    assert views["main"]["entries"] == []  # 别的范围不受影响

    # 6. 打开总开关 → 服务端 memory_policy.team_private=true，提示切换为「仅所选条目可读」
    grant.get_by_test_id("tmm-team-private").check()
    expect(grant.get_by_test_id("tmm-switch-state")).to_contain_text("仅下面勾选的条目")
    policy = harness._api(port, "GET", "/api/agents/writer")["memory_policy"]
    assert policy["team_private"] is True and policy["write_target"] == "review"  # 默认先审未被改动
    page.screenshot(path=str(SHOTS / "desktop-grants.png"))

    # 7. 撤销：全量清空 → granted == []（授权保留在 team 记录里但为空）
    grant.get_by_test_id("tmm-grant-revoke").click()
    expect(modal.get_by_test_id("tmm-notice")).to_contain_text("授权已撤销")
    views = {g["scope"]: g for g in harness._api(port, "GET", url)["grants"]}
    assert views[f"member:{iid}"]["entries"] == []

    # 8. 窄屏：候选页 / 授权页的关键控件完整在视口内
    page.set_viewport_size({"width": 390, "height": 780})
    _seed(tmp_path, tid, iid, 1, "窄屏候选")
    modal.get_by_test_id("tmm-tab-candidates").click()
    row = modal.get_by_test_id("tmm-candidate").filter(has_text="窄屏候选 0")
    expect(row).to_be_visible()
    box = row.bounding_box()
    assert box and box["x"] >= 0 and box["x"] + box["width"] <= 390, box
    expect(row.get_by_test_id("tmm-accept-notes")).to_be_in_viewport(ratio=1)
    page.screenshot(path=str(SHOTS / "narrow-candidates.png"))
    modal.get_by_test_id("tmm-tab-grants").click()
    g = modal.locator(f'[data-testid="tmm-grant"][data-scope="member:{iid}"]')
    g.get_by_test_id("tmm-grant-save").scroll_into_view_if_needed()
    # 0.95：按钮贴着滚动容器底缘时 Chromium 报 0.996（亚像素裁切），仍完整可点
    expect(g.get_by_test_id("tmm-grant-save")).to_be_in_viewport(ratio=0.95)
    m = modal.bounding_box()
    assert m and m["width"] <= 390, m
    page.screenshot(path=str(SHOTS / "narrow-grants.png"))


def test_switching_team_does_not_leak_candidates(team_app, tmp_path):
    page, port, team, _member, other = team_app
    _seed(tmp_path, team["id"], "", 1, "甲团队私有候选")
    _seed(tmp_path, other["id"], "", 1, "乙团队私有候选")
    _open(page, port, "记忆审核团队")
    modal = _modal(page)
    expect(modal.get_by_test_id("tmm-candidate")).to_have_count(1)
    expect(modal.get_by_test_id("tmm-candidate")).to_contain_text("甲团队私有候选")
    modal.get_by_role("button", name="关闭").click()
    expect(modal).to_have_count(0)

    _switch_team(page, "另一个团队")
    modal = _modal(page)
    expect(modal.get_by_test_id("tmm-candidate")).to_have_count(1)
    body = modal.inner_text()
    assert "乙团队私有候选" in body and "甲团队私有候选" not in body, body
