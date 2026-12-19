"""Packaged-UI e2e（agent13 QA space）：任务来源标签——真实发起路径 + 完整显示矩阵（P13）。

it_20 的 test_packaged_ui_task_origin_tags.py 直接往 ``tasks/index.json`` 写记录来覆盖
标签/筛选/重启——**没有一条任务是真的由会话发起的**。这里补的是生产写路径：
假模型按针词路由调用 ``bg_run``，于是

* 个人会话（devo）里发起 → ``origin.kind == agent``、角色名快照、无团队；
* 团队成员会话（reso，经 @ 投递）里发起 → ``origin.kind == member``、成员名 + 团队名；
* 两处都按任务 ID（不是标题猜测）核验；UI 行与详情标签文案、分面筛选请求 URL
  （``agent_id=reso``）与结果数一致；侧栏全局运行数在筛选前后不变。

显示验收（用例文档「显示验收与留证」第 2 条对 P13 的完整要求）：1280×800 与 390×844、
中英文、浅深色、200% 缩放——横向溢出 ≤1px、标签不压状态列、关键文字对比度 ≥4.5:1
（复用 test_packaged_ui_task_origin_tags 的 WCAG 实算脚本）、清除入口与最后一项可达。

运行模式与防假绿同 test_packaged_ui_tasks_overview。
"""

from __future__ import annotations

import json

import pytest
from playwright.sync_api import expect, sync_playwright
import test_packaged_ui_a13_space_harness as H
import test_packaged_ui_task_origin_tags as P

pytestmark = pytest.mark.e2e

DEV_TITLE = "dev real build"
MEM_TITLE = "member real sweep"


def _spawn_with_bg(tmp_path, *, lang: str = "en"):
    P._seed_agents(tmp_path)
    sidecar, log = H.spawn(tmp_path, lang=lang, routed={
        "QA-BG-PER": {"content": "", "tool_calls": [
            {"name": "bg_run", "args": {"command": "sleep 120", "name": DEV_TITLE, "timeout": 300}}]},
        "QA-BG-MEM": {"content": "", "tool_calls": [
            {"name": "bg_run", "args": {"command": "sleep 121", "name": MEM_TITLE, "timeout": 300}}]},
    })
    port = sidecar.port
    team = H.create_team(port, "Research Team")
    member = H._api(port, "POST", f"/api/teams/{team['id']}/members",
                    {"agent_id": "reso", "display_name": "Researcher One"})["member"]
    return sidecar, log, team, member


def _real_spawn_both(port: int, tmp_path, team: dict, member: dict) -> dict[str, str]:
    """个人会话（WS）+ 成员会话（@ 投递）各真实发起一条后台任务；返回 {title: task_id}。"""
    from playwright.sync_api import sync_playwright

    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    with sync_playwright() as pw:
        browser, page = H.new_page(pw, width=1280, height=800, locale="en", theme="light")
        try:
            per = H.create_session(port, agent_id="devo", workspace=str(ws), title="dev real")
            events = H.chat_turn(page, port, per, "QA-BG-PER please run")
            assert "tool.start" in events and "message.end" in events, events
        finally:
            browser.close()
    r = H._api(port, "POST", f"/api/teams/{team['id']}/deliver",
               {"instance_id": member["instance_id"], "text": "QA-BG-MEM please run"})
    assert r["receipt"] == "delivered", r
    import time

    deadline = time.time() + 30
    ids: dict[str, str] = {}
    while time.time() < deadline:
        ids = {t["title"]: t["id"] for t in H._api(port, "GET", "/api/tasks?limit=50")["tasks"]}
        if DEV_TITLE in ids and MEM_TITLE in ids:
            return ids
        time.sleep(0.3)
    raise AssertionError(f"real-spawned tasks missing: {ids}")


def _stop_all(port: int, ids: dict[str, str]) -> None:
    for tid in ids.values():
        H._api(port, "POST", f"/api/tasks/{tid}/stop")


def test_p13_real_spawn_origin_tags_filter_and_counts(tmp_path):
    H._require_runtime()
    sidecar, log, team, member = _spawn_with_bg(tmp_path)
    port = sidecar.port
    try:
        ids = _real_spawn_both(port, tmp_path, team, member)

        listed = H._api(port, "GET", "/api/tasks?limit=50")
        by_title = {t["title"]: t for t in listed["tasks"]}
        dev, mem = by_title[DEV_TITLE], by_title[MEM_TITLE]
        assert dev["status"] == mem["status"] == "running"
        assert listed["running_total"] == 2 and listed["all_total"] == 2
        # 个人发起：agent + 角色名快照，无团队；成员发起：member + 成员名 + 团队名。
        assert dev["origin"]["kind"] == "agent" and dev["origin"]["agent_id"] == "devo"
        assert dev["origin"]["agent_name"] == "Dev Helper" and dev["origin"]["team_id"] is None
        assert mem["origin"]["kind"] == "member" and mem["origin"]["agent_id"] == "reso"
        assert mem["origin"]["agent_name"] == "Researcher One"
        assert mem["origin"]["team_id"] == team["id"] and mem["origin"]["team_name"] == "Research Team"
        assert mem["origin"]["member_id"] == member["instance_id"]
        assert P._api(port, "GET", f"/api/tasks/{ids[MEM_TITLE]}")["origin"]["team_name"] == "Research Team"
        assert H._api(port, "GET", f"/api/tasks?agent_id=reso")["total"] == 1
        assert H._api(port, "GET", f"/api/tasks?team_id={team['id']}")["total"] == 1

        with sync_playwright() as pw:
            browser, page = P._new_page(pw, width=1280, height=800)
            try:
                P._open_tasks(page, port)
                P._wait_rows(page, 2)
                assert P._tag(page, ids[DEV_TITLE]).inner_text().strip() == "Dev Helper"
                mem_row = page.locator(f'[data-task-id="{ids[MEM_TITLE]}"]')
                assert P._tag(page, ids[MEM_TITLE]).inner_text().strip() == "Researcher One"
                assert mem_row.locator('[data-testid="task-origin-team"]').inner_text().strip() == "Research Team"
                assert page.locator(f'[data-task-id="{ids[DEV_TITLE]}"] [data-testid="task-origin-team"]').count() == 0
                page.locator(f'[title="2 background task(s) running"]').wait_for(state="visible", timeout=10_000)
                global_badge = page.locator('[data-testid="task-global-running"]')
                assert global_badge.inner_text().strip() == "2 running globally"

                # 点成员分面：请求带 agent_id=reso，只剩成员那条；全局运行数不变。
                facet = page.locator('[data-testid="task-origin-facet"]', has_text="Researcher One")
                with page.expect_request(lambda r: P._is_filtered_list(r) and "agent_id=reso" in r.url, timeout=10_000):
                    facet.click()
                P._wait_rows(page, 1)
                assert page.locator(f'[data-testid="task-row"][data-task-id="{ids[MEM_TITLE]}"]').count() == 1
                assert global_badge.inner_text().strip() == "2 running globally"
                page.locator('[data-testid="task-origin-clear"]').click()
                P._wait_rows(page, 2)
            finally:
                browser.close()
        H.save_evidence("P13", "real-spawn-origins.json", {
            "build": H.build_fingerprint(port), "tasks": {t["id"]: t["origin"] for t in listed["tasks"]},
            "running_total": listed["running_total"],
        })
        _stop_all(port, ids)
    finally:
        sidecar.stop()


_P13_MATRIX = [
    # (宽, 高, zoom, 语言, 主题, 期望角色标签, 团队名, 系统/未知不在本用例)
    (1280, 800, 1.0, "en", "light", "Researcher One", "Research Team"),
    (1280, 800, 1.0, "zh-CN", "light", "Researcher One", "Research Team"),
    (1280, 800, 1.0, "en", "dark", "Researcher One", "Research Team"),
    (1280, 800, 1.0, "zh-CN", "dark", "Researcher One", "Research Team"),
    (1280, 800, 2.0, "en", "light", "Researcher One", "Research Team"),
    (1280, 800, 2.0, "zh-CN", "dark", "Researcher One", "Research Team"),
    (390, 844, 1.0, "en", "dark", "Researcher One", "Research Team"),
    (390, 844, 1.0, "zh-CN", "light", "Researcher One", "Research Team"),
]


@pytest.mark.parametrize("width,height,zoom,locale,theme,agent_label,team_label", _P13_MATRIX)
def test_p13_origin_tags_display_matrix(tmp_path, monkeypatch, width, height, zoom, locale, theme,
                                        agent_label, team_label):
    """P13 显示矩阵：桌面/窄屏 × 中英 × 浅深 × 200%——对比度、溢出、标签不压状态列、
    筛选条件与清除入口可达、最后一项可达；中文文案（发起人/清除筛选/全局运行）正确。"""
    H._require_runtime()
    monkeypatch.setattr(H, "settings", lambda lang="en": {**H._BASE_SETTINGS, "language": locale})
    sidecar, log, team, member = _spawn_with_bg(tmp_path, lang=locale)
    port = sidecar.port
    try:
        ids = _real_spawn_both(port, tmp_path, team, member)
        with sync_playwright() as pw:
            browser, page = H.new_page(pw, width=width, height=height, locale=locale, theme=theme, zoom=zoom)
            try:
                label = f"{width}x{height}@{zoom} {locale} {theme}"
                P._open_tasks(page, port)
                P._wait_rows(page, 2)
                assert page.locator("html").get_attribute("lang") == locale
                page.evaluate("document.fonts.ready")
                P._assert_no_overflow(page, label)
                for tid in ids.values():
                    P._assert_tag_not_overlapping(page, tid)
                assert P._tag(page, ids[MEM_TITLE]).inner_text().strip() == agent_label
                team_cell = page.locator(f'[data-task-id="{ids[MEM_TITLE]}"] [data-testid="task-origin-team"]')
                assert team_cell.inner_text().strip() == team_label
                # 英文原文 "Started by"，样式为 uppercase（computed text-transform）
                bar_title = page.locator('[data-testid="task-filter-bar"] > span').first
                assert bar_title.inner_text().strip() == ("发起人" if locale == "zh-CN" else "STARTED BY")
                if locale != "zh-CN":
                    assert bar_title.evaluate("el => getComputedStyle(el).textTransform") == "uppercase"
                running = page.locator('[data-testid="task-global-running"]').inner_text().strip()
                assert running == ("全局运行 2" if locale == "zh-CN" else "2 running globally")
                contrast = P._assert_contrast(page, label)

                facet = page.locator('[data-testid="task-origin-facet"]', has_text=agent_label)
                H.in_viewport(facet, f"{label} facet")
                facet.click()
                P._wait_rows(page, 1)
                assert facet.get_attribute("aria-pressed") == "true"
                clear = page.locator('[data-testid="task-origin-clear"]')
                H.in_viewport(clear, f"{label} clear")
                assert clear.inner_text().strip().lower() == ("清除筛选" if locale == "zh-CN" else "clear filters")
                page.evaluate("document.fonts.ready")
                contrast += [r for r in P._assert_contrast(page, f"{label} filtered")
                             if r not in contrast]
                assert page.locator('[data-testid="task-global-running"]').inner_text().strip() == running
                P._assert_no_overflow(page, f"{label} filtered")
                out = H.evidence_dir("P13")
                page.screenshot(path=str(out / f"tasks-{width}x{height}-zoom{zoom}-{locale}-{theme}.png"))
                clear.click()
                P._wait_rows(page, 2)
                last = P._rows(page).last
                last.scroll_into_view_if_needed()
                H.in_viewport(last, f"{label} last row")
                H.save_evidence("P13", f"display-{width}x{height}-zoom{zoom}-{locale}-{theme}.json", {
                    "build": H.build_fingerprint(port), "css_viewport": page.evaluate("[window.innerWidth, window.innerHeight]"),
                    "running_badge": running, "contrast_min": min(r["ratio"] for r in contrast),
                    "contrast_rows": len(contrast),
                })
            finally:
                browser.close()
        _stop_all(port, ids)
    finally:
        sidecar.stop()
