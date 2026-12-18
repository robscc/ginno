"""Packaged-UI e2e: 公共后台任务与发起智能体标签（agent-product-review P13）。

真实 sidecar + 真实 Chromium、无 mock。断言打在三层：UI 实际发出的请求
URL（query）、DOM 可访问状态（aria-pressed / 文案 / 计数）、服务端终态
（HTTP 复核）。

覆盖 P13-01～06 的可自动化部分：
* P13-01 三类来源（个人/团队成员/系统）+ 历史缺失任务同列可见，行与详情带
  正确发起人文案；
* P13-02 点研究员分面 → 再加「运行中」→ 清角色筛选 → 清状态：结果数依次
  2 / 1 / 3 / 5，**侧栏全局运行数始终为 3**；筛选与状态条件同时可见；
* P13-03 成员名 + 团队名分列、系统/未知智能体独立文案，无一误标为默认人；
* P13-04 改名后按 ID 仍指向同一角色（标签显示最新名）；重启后标签保留；
* P13-05 列表/详情响应不携带日志内容（日志只经既有 /logs 端点）；
* P13-06 重连（sidecar 重启）后按任务 ID 去重、无重复行、全部恢复。

显示验收：1280×800 en 浅色主路径；390×844 zh 深色 + 640×400（≈200% 缩放）
各测一次横向溢出 ≤1 CSS px、标签与状态列不重叠、清除入口与最后一项可达。

运行模式与防假绿同 test_packaged_ui_tasks_overview（GINNO_E2E_RUNTIME /
GINNO_E2E_STRICT）。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
import test_packaged_ui_tasks_overview as harness
from test_packaged_ui_tasks_overview import (
    _api,
    _require_runtime,
    _spawn_isolated,
    _stop,
)

pytestmark = pytest.mark.e2e

SLUG = "task-origin-smoke"
NOW = time.time()
_BASE_SETTINGS = dict(harness._settings())


def _seed_agents(tmp_path: Path, *, dev_name: str = "Dev Helper") -> None:
    """直接落 agents/*.json（与 agent_registry._write 同形；同一 GINNO_HOME）。"""
    agents = tmp_path / "agents"
    agents.mkdir(parents=True, exist_ok=True)
    for aid, name in (("devo", dev_name), ("reso", "Researcher")):
        (agents / f"{aid}.json").write_text(json.dumps({
            "id": aid, "name": name, "icon": "terminal", "color": "blue", "system_prompt": "",
            "provider": "custom", "provider_explicit": False, "model": "", "subagent_models": {},
            "thinking_effort": "", "tools_allow": ["*"], "connectors_deny": [], "memory_scope": "agent",
            "status": "idle",
        }), encoding="utf-8")


def _seed_team(tmp_path: Path, member_sid: str) -> str:
    """团队编制：主会话 + 一个成员实例（与 team_store 写路径同形，同一 GINNO_HOME）。"""
    teams = tmp_path / "teams"
    teams.mkdir(parents=True, exist_ok=True)
    team = {"id": "t_e2eteam", "name": "Research Team", "project_slug": SLUG,
            "main_session_id": "s-main-e2e", "leader_instance_id": "", "members": [{
                "instance_id": "ai_e2e0001", "agent_id": "reso", "session_id": member_sid,
                "session_ids": [member_sid], "display_name": "Researcher One", "role": "member",
                "status": "idle", "seen": {}, "last_completed": 0.0, "machine": "local",
                "created": NOW, "last_active": NOW}], "created": NOW, "updated": NOW}
    (teams / "t_e2eteam.json").write_text(json.dumps(team), encoding="utf-8")
    return team["id"]


def _seed_tasks(tmp_path: Path, *, dev_sid: str, member_sid: str, team_id: str) -> dict[str, str]:
    """index.json 落 5 条任务（3 running + 2 finished），覆盖四类来源。

    running 记录只在 index（无进程）：registry.list() 以 index 为真源照常
    返回，running_total 计入；测试不对其做 stop。
    """
    base = {"pid": None, "exit_code": None, "ended_at": None, "detached": False, "mode": "run",
            "timeout_s": None, "created_at": NOW, "started_at": NOW, "cwd": "/tmp", "notify": False}
    records = {
        "t_dev0001": {**base, "id": "t_dev0001", "title": "dev build", "command": "make build",
                      "status": "running", "origin_session": dev_sid,
                      "origin_kind": "agent", "origin_agent_id": "devo",
                      "origin_agent_name_snapshot": "Dev Helper", "origin_team_id": None,
                      "origin_team_name_snapshot": None, "origin_member_id": None},
        "t_mem0001": {**base, "id": "t_mem0001", "title": "research sweep", "command": "pytest -q",
                      "status": "running", "origin_session": member_sid,
                      "origin_kind": "member", "origin_agent_id": "reso",
                      "origin_agent_name_snapshot": "Researcher One", "origin_team_id": team_id,
                      "origin_team_name_snapshot": "Research Team", "origin_member_id": "ai_e2e0001"},
        "t_res0001": {**base, "id": "t_res0001", "title": "research done", "command": "echo done",
                      "status": "finished", "exit_code": 0, "ended_at": NOW + 1, "origin_session": member_sid,
                      "origin_kind": "agent", "origin_agent_id": "reso",
                      "origin_agent_name_snapshot": "Researcher", "origin_team_id": None,
                      "origin_team_name_snapshot": None, "origin_member_id": None},
        "t_sys0001": {**base, "id": "t_sys0001", "title": "system job", "command": "true",
                      "status": "running", "origin_session": None,
                      "origin_kind": "system", "origin_agent_id": None,
                      "origin_agent_name_snapshot": None, "origin_team_id": None,
                      "origin_team_name_snapshot": None, "origin_member_id": None},
        # 历史记录：没有 origin_* 字段，来源会话早已删除 → 服务端补全为 unknown
        "t_leg0001": {**base, "id": "t_leg0001", "title": "legacy job", "command": "echo legacy",
                      "status": "finished", "exit_code": 0, "ended_at": NOW - 100, "started_at": NOW - 110,
                      "origin_session": "s-deleted-long-ago"},
    }
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir(parents=True, exist_ok=True)
    (tasks_dir / "index.json").write_text(json.dumps(records, indent=2), encoding="utf-8")
    return {k: v["id"] for k, v in records.items()}


def _new_page(pw, *, width: int, height: int, locale: str = "en", theme: str = "light"):
    browser = pw.chromium.launch()
    page = browser.new_page(viewport={"width": width, "height": height})
    page.add_init_script(
        f"window.localStorage.setItem('ginno.language', {json.dumps(locale)});"
        f"window.localStorage.setItem('ginno-theme', {json.dumps(theme)});"
    )
    return browser, page


def _open_tasks(page, port: int):
    page.goto(f"http://127.0.0.1:{port}/tasks", wait_until="load")
    page.locator('[data-testid="task-center"]').wait_for(state="visible", timeout=20_000)


def _rows(page):
    return page.locator('[data-testid="task-row"]')


def _tag(page, task_id: str):
    """行头发起人标签（详情面板会再渲染一个同 testid 的标签，取首个）。"""
    return page.locator(f'[data-task-id="{task_id}"] [data-testid="task-origin-tag"]').first


def _wait_rows(page, n: int, timeout: float = 10_000):
    page.wait_for_function(
        '(n) => document.querySelectorAll(\'[data-testid="task-row"]\').length === n',
        arg=n, timeout=timeout,
    )


def _is_filtered_list(r) -> bool:
    return r.method == "GET" and "/api/tasks?" in r.url


def _assert_no_overflow(page, label: str):
    overflow = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
    assert overflow <= 1, f"{label}: 横向溢出 {overflow}px"


def _assert_tag_not_overlapping(page, task_id: str):
    """发起人标签不得压住状态文字（几何边界断言，不靠肉眼）。"""
    row = page.locator(f'[data-testid="task-row"][data-task-id="{task_id}"]')
    tag = row.locator('[data-testid="task-origin-tag"]').first
    status = row.locator("div.text-right > div").nth(1)
    tag_box, status_box = tag.bounding_box(), status.bounding_box()
    assert tag_box and status_box, (task_id, tag_box, status_box)
    overlap_x = min(tag_box["x"] + tag_box["width"], status_box["x"] + status_box["width"]) - max(tag_box["x"], status_box["x"])
    overlap_y = min(tag_box["y"] + tag_box["height"], status_box["y"] + status_box["height"]) - max(tag_box["y"], status_box["y"])
    assert not (overlap_x > 0 and overlap_y > 0), f"{task_id}: 标签与状态列重叠 {overlap_x}×{overlap_y}"


def test_packaged_ui_task_origin_tags_filter_counts_and_restart(tmp_path):
    """P13-01/02/03/04/06：标签可见 → 筛选 → 计数不变 → 清除 → 改名 → 重启保留。"""
    _require_runtime()
    _seed_agents(tmp_path)
    sidecar = _spawn_isolated(tmp_path)
    port = sidecar.port
    try:
        sidecar.wait_health()
        dev = _api(port, "POST", "/api/sessions", {
            "project_slug": SLUG, "workspace": str(tmp_path / "ws"), "agent_id": "devo", "title": "dev session",
        }).get("id")
        member = _api(port, "POST", "/api/sessions", {
            "project_slug": SLUG, "workspace": str(tmp_path / "ws"), "agent_id": "reso",
            "title": "member session",
        }).get("id")
        team_id = _seed_team(tmp_path, member)
        ids = _seed_tasks(tmp_path, dev_sid=dev, member_sid=member, team_id=team_id)

        # 服务端终态先复核（独立于浏览器）：历史缺失 → unknown，绝不当成默认人
        page0 = _api(port, "GET", "/api/tasks?limit=50")
        by_id = {t["id"]: t for t in page0["tasks"]}
        assert by_id[ids["t_leg0001"]]["origin"]["kind"] == "unknown"
        assert by_id[ids["t_mem0001"]]["origin"]["kind"] == "member"
        assert by_id[ids["t_mem0001"]]["origin"]["team_name"] == "Research Team"
        assert page0["running_total"] == 3 and page0["all_total"] == 5

        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser, page = _new_page(pw, width=1280, height=800)
            try:
                _open_tasks(page, port)
                _wait_rows(page, 5)

                # P13-01/03：行与详情带正确发起人；无一误标为默认人
                dev_tag = _tag(page, ids["t_dev0001"])
                assert dev_tag.inner_text().strip() == "Dev Helper"
                mem_row = page.locator(f'[data-task-id="{ids["t_mem0001"]}"]')
                assert _tag(page, ids["t_mem0001"]).inner_text().strip() == "Researcher One"
                assert mem_row.locator('[data-testid="task-origin-team"]').inner_text().strip() == "Research Team"
                assert _tag(page, ids["t_sys0001"]).inner_text().strip() == "System"
                assert _tag(page, ids["t_leg0001"]).inner_text().strip() == "Unknown agent"
                # 详情同样带发起人
                dev_row = page.locator(f'[data-task-id="{ids["t_dev0001"]}"]')
                dev_row.locator("button[aria-expanded]").first.click()
                dev_row.locator('[data-testid="task-origin"]').nth(1).wait_for(state="visible", timeout=5_000)
                assert "Started by" in dev_row.inner_text()
                _assert_no_overflow(page, "1280 en")
                _assert_tag_not_overlapping(page, ids["t_dev0001"])
                _assert_tag_not_overlapping(page, ids["t_mem0001"])

                sidebar_badge = page.locator('[title="3 background task(s) running"]')
                sidebar_badge.wait_for(state="visible", timeout=10_000)
                global_badge = page.locator('[data-testid="task-global-running"]')
                assert global_badge.inner_text().strip() == "3 running globally"

                # P13-02：点研究员分面 → 请求带 agent_id=reso → 2 行；全局运行数不变
                facet = page.locator('[data-testid="task-origin-facet"]', has_text="Researcher One")
                facet.wait_for(state="visible", timeout=5_000)
                with page.expect_request(lambda r: _is_filtered_list(r) and "agent_id=reso" in r.url, timeout=10_000):
                    facet.click()
                _wait_rows(page, 2)
                assert facet.get_attribute("aria-pressed") == "true"
                assert "Showing 2 / 5" in page.locator('[data-testid="task-result-count"]').inner_text()
                assert global_badge.inner_text().strip() == "3 running globally"
                assert sidebar_badge.is_visible(), "筛选不得改变侧栏全局运行数"
                clear = page.locator('[data-testid="task-origin-clear"]')
                assert clear.is_visible(), "清除入口必须可达"

                # 加「运行中」条件 → 1 行；两个条件同时可见；全局仍 3
                page.locator('[data-testid="task-status-running"]').click()
                _wait_rows(page, 1)
                assert page.locator('[data-testid="task-status-running"]').get_attribute("aria-pressed") == "true"
                assert facet.get_attribute("aria-pressed") == "true"
                assert global_badge.inner_text().strip() == "3 running globally"

                # 清除角色筛选（再点分面）→ 留状态条件 → 3 行；再清状态 → 5 行
                facet.click()
                _wait_rows(page, 3)
                assert facet.get_attribute("aria-pressed") == "false"
                page.locator('[data-testid="task-status-running"]').click()
                _wait_rows(page, 5)
                assert clear.count() == 0 or not clear.is_visible()

                # 行内标签筛选 → 仅 devo 任务；显式清除恢复全部
                with page.expect_request(lambda r: _is_filtered_list(r) and "agent_id=devo" in r.url, timeout=10_000):
                    dev_tag.click()
                _wait_rows(page, 1)
                assert global_badge.inner_text().strip() == "3 running globally"
                page.locator('[data-testid="task-origin-clear"]').click()
                _wait_rows(page, 5)

                # P13-04：改名 → 同 ID 标签显示最新名，筛选仍按 ID
                _seed_agents(tmp_path, dev_name="Dev Helper Renamed")
                page.wait_for_function(
                    '() => [...document.querySelectorAll(\'[data-testid="task-origin-tag"]\')].some(e => e.textContent.includes("Renamed"))',
                    timeout=10_000,
                )
                assert _api(port, "GET", "/api/tasks?agent_id=devo")["total"] == 1
            finally:
                browser.close()

        # P13-06/04：重启 sidecar → 标签保留、无重复行、全部恢复
        _stop(sidecar)
        sidecar = _spawn_isolated(tmp_path)
        sidecar.wait_health()
        port = sidecar.port
        after = _api(port, "GET", "/api/tasks?limit=50")
        assert len({t["id"] for t in after["tasks"]}) == 5
        kinds = {t["id"]: t["origin"]["kind"] for t in after["tasks"]}
        assert kinds[ids["t_dev0001"]] == "agent" and kinds[ids["t_mem0001"]] == "member"
        assert kinds[ids["t_leg0001"]] == "unknown"
        assert {t["id"] for t in after["tasks"] if t["origin"]["kind"] == "unknown"} == {ids["t_leg0001"]}

        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser, page = _new_page(pw, width=1280, height=800)
            try:
                _open_tasks(page, port)
                _wait_rows(page, 5)
                assert _tag(page, ids["t_dev0001"]).inner_text().strip() == "Dev Helper Renamed"
                assert _tag(page, ids["t_leg0001"]).inner_text().strip() == "Unknown agent"
            finally:
                browser.close()
    finally:
        _stop(sidecar)


def test_packaged_ui_task_origin_tags_narrow_zh_dark_zoom(tmp_path, monkeypatch):
    """显示验收：390×844 zh 深色 + 640×400（≈200% 缩放）——不溢出、不重叠、清除可达。"""
    _require_runtime()
    _seed_agents(tmp_path)
    # settings.language 优先于 localStorage 镜像：隔离 sidecar 直接以 zh-CN 启动
    monkeypatch.setattr(harness, "_settings", lambda: {**_BASE_SETTINGS, "language": "zh-CN"})
    sidecar = _spawn_isolated(tmp_path)
    port = sidecar.port
    try:
        sidecar.wait_health()
        _seed_team(tmp_path, "s-member-e2e")
        _seed_tasks(tmp_path, dev_sid="s-dev-e2e", member_sid="s-member-e2e", team_id="t_e2eteam")
        long_name = "研" * 40  # 40 字角色名：必须截断可查全文，不得挤掉状态/操作
        _seed_agents(tmp_path, dev_name=long_name)

        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            for width, height, label in ((390, 844, "390 zh dark"), (640, 400, "200% zoom")):
                browser, page = _new_page(pw, width=width, height=height, locale="zh-CN", theme="dark")
                try:
                    _open_tasks(page, port)
                    _wait_rows(page, 5)
                    _assert_no_overflow(page, label)
                    _assert_tag_not_overlapping(page, "t_mem0001")
                    tag = _tag(page, "t_dev0001")
                    # 截断后全文仍在可访问名称/title 里
                    assert long_name in (tag.get_attribute("title") or "")
                    assert page.locator('[data-testid="task-global-running"]').inner_text().strip() == "全局运行 3"
                    # 窄屏：筛选条换行、清除入口滚到可见并可点，最后一项可达
                    facet = page.locator('[data-testid="task-origin-facet"]', has_text="Researcher One")
                    facet.scroll_into_view_if_needed()
                    facet.click()
                    _wait_rows(page, 2)
                    clear = page.locator('[data-testid="task-origin-clear"]')
                    clear.scroll_into_view_if_needed()
                    assert clear.is_visible()
                    assert page.locator('[data-testid="task-global-running"]').inner_text().strip() == "全局运行 3"
                    clear.click()
                    _wait_rows(page, 5)
                    last = _rows(page).last
                    last.scroll_into_view_if_needed()
                    assert last.is_visible()
                    _assert_no_overflow(page, f"{label} after filter")
                    # 详情展开后：归档/来源快照与发起人不挤掉停止/删除菜单
                    row = page.locator('[data-task-id="t_dev0001"]')
                    row.locator("button[aria-expanded]").first.click()
                    stop_btn = row.get_by_role("button", name="停止")
                    stop_btn.wait_for(state="visible", timeout=5_000)
                    assert stop_btn.is_visible()
                    _assert_no_overflow(page, f"{label} detail")
                finally:
                    browser.close()
    finally:
        _stop(sidecar)


def test_packaged_ui_task_origin_list_leaks_no_logs(tmp_path):
    """P13-05：公共列表/详情可见，但日志内容只经既有 /logs 端点返回。"""
    _require_runtime()
    _seed_agents(tmp_path)
    sidecar = _spawn_isolated(tmp_path)
    port = sidecar.port
    try:
        sidecar.wait_health()
        _seed_team(tmp_path, "s-member-e2e")
        _seed_tasks(tmp_path, dev_sid="s-dev-e2e", member_sid="s-member-e2e", team_id="t_e2eteam")
        log_dir = tmp_path / "tasks" / "t_dev0001"
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / "output.log").write_text("SECRET-LOG-LINE build ok\n", encoding="utf-8")

        listed = _api(port, "GET", "/api/tasks?agent_id=devo")
        assert "SECRET-LOG-LINE" not in json.dumps(listed)
        detail = _api(port, "GET", "/api/tasks/t_dev0001")
        assert detail["origin"]["agent_id"] == "devo" and "lines" not in detail
        assert "SECRET-LOG-LINE" not in json.dumps(detail)
        logs = _api(port, "GET", "/api/tasks/t_dev0001/logs")
        assert logs["lines"] == ["SECRET-LOG-LINE build ok"], "既有日志端点行为不变"
    finally:
        _stop(sidecar)
