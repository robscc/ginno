"""Packaged-UI e2e: 后台任务中心的「来源会话」chip（2026-12-26）。

真实 sidecar + Chromium（source / packaged 由 GINNO_E2E_RUNTIME 决定）。
断言三层：
* 列表行/详情展示来源会话标题（来自 /api/tasks 的 source_session 视图）；
* 点击 chip → `ginno:open-session` → AppShell 回工作区 "/" 并打开该会话；
* 已删除会话灰显不可点（非 button + aria-disabled，点击不跳转）；
  无来源会话的行不渲染 chip，详情显示「无来源会话」。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from test_packaged_ui_tasks_overview import (
    _api,
    _require_runtime,
    _spawn_isolated,
    _stop,
)

pytestmark = pytest.mark.e2e

SLUG = "default"
NOW = time.time()


def _new_page(pw, *, width: int = 1280, height: int = 800, locale: str = "en"):
    browser = pw.chromium.launch()
    page = browser.new_page(viewport={"width": width, "height": height})
    page.add_init_script(
        f"window.localStorage.setItem('ginno.language', {json.dumps(locale)});"
        "window.localStorage.setItem('ginno-theme', 'light');"
    )
    return browser, page


def _open_tasks(page, port: int):
    page.goto(f"http://127.0.0.1:{port}/tasks", wait_until="load")
    page.locator('[data-testid="task-center"]').wait_for(state="visible", timeout=20_000)


def _wait_rows(page, n: int, timeout: float = 10_000):
    page.wait_for_function(
        '(n) => document.querySelectorAll(\'[data-testid="task-row"]\').length === n',
        arg=n, timeout=timeout,
    )


def _seed_tasks(tmp_path: Path, *, dev_sid: str) -> dict[str, str]:
    base = {"pid": None, "exit_code": None, "ended_at": None, "detached": False, "mode": "run",
            "timeout_s": None, "created_at": NOW, "started_at": NOW, "cwd": "/tmp", "notify": False}
    records = {
        "t_src0001": {**base, "id": "t_src0001", "title": "dev build", "command": "make build",
                      "status": "finished", "exit_code": 0, "ended_at": NOW + 1,
                      "origin_session": dev_sid,
                      "origin_kind": "agent", "origin_agent_id": "devo",
                      "origin_agent_name_snapshot": "Dev Helper", "origin_team_id": None,
                      "origin_team_name_snapshot": None, "origin_member_id": None},
        "t_src0002": {**base, "id": "t_src0002", "title": "orphan job", "command": "echo orphan",
                      "status": "finished", "exit_code": 0, "ended_at": NOW - 10, "started_at": NOW - 20,
                      "origin_session": "s-deleted-long-ago",
                      "origin_kind": "unknown", "origin_agent_id": None,
                      "origin_agent_name_snapshot": None, "origin_team_id": None,
                      "origin_team_name_snapshot": None, "origin_member_id": None},
        "t_src0003": {**base, "id": "t_src0003", "title": "system job", "command": "true",
                      "status": "finished", "exit_code": 0, "ended_at": NOW - 30, "started_at": NOW - 40,
                      "origin_session": None,
                      "origin_kind": "system", "origin_agent_id": None,
                      "origin_agent_name_snapshot": None, "origin_team_id": None,
                      "origin_team_name_snapshot": None, "origin_member_id": None},
    }
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir(parents=True, exist_ok=True)
    (tasks_dir / "index.json").write_text(json.dumps(records, indent=2), encoding="utf-8")
    return {k: v["id"] for k, v in records.items()}


def test_packaged_ui_task_source_session_chip_and_navigation(tmp_path):
    _require_runtime()
    agents = tmp_path / "agents"
    agents.mkdir(parents=True, exist_ok=True)
    (agents / "devo.json").write_text(json.dumps({
        "id": "devo", "name": "Dev Helper", "icon": "terminal", "color": "blue",
        "system_prompt": "", "provider": "custom", "provider_explicit": False, "model": "",
        "subagent_models": {}, "thinking_effort": "", "tools_allow": ["*"], "connectors_deny": [],
        "memory_scope": "agent", "status": "idle",
    }), encoding="utf-8")
    sidecar = _spawn_isolated(tmp_path)
    port = sidecar.port
    try:
        sidecar.wait_health()
        title = "开发助手 · 来源会话测试"
        dev = _api(port, "POST", "/api/sessions", {
            "project_slug": SLUG, "workspace": str(tmp_path / "ws"), "agent_id": "devo", "title": title,
        }).get("id")
        ids = _seed_tasks(tmp_path, dev_sid=dev)

        # 服务端先复核：source_session 视图已按会话 meta 解析
        page0 = _api(port, "GET", "/api/tasks?limit=50")
        by_id = {t["id"]: t for t in page0["tasks"]}
        assert by_id[ids["t_src0001"]]["source_session"] == {
            "id": dev, "title": title, "available": True, "archived": False,
        }
        assert by_id[ids["t_src0002"]]["source_session"]["available"] is False
        assert by_id[ids["t_src0003"]]["source_session"] is None

        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser, page = _new_page(pw)
            try:
                _open_tasks(page, port)
                _wait_rows(page, 3)

                row = page.locator(f'[data-testid="task-row"][data-task-id="{ids["t_src0001"]}"]')
                chip = row.locator('[data-testid="task-source-session"]')
                chip.wait_for(state="visible", timeout=5_000)
                assert chip.evaluate("el => el.tagName") == "BUTTON"
                assert chip.inner_text().strip() == title
                # 位于右侧发起人标签旁（同一 flex 容器内）
                origin = row.locator('[data-testid="task-origin"]').first
                assert chip.evaluate("(el, other) => el.parentElement === other.parentElement", origin.element_handle())

                # 已删除会话：灰显不可点（span + aria-disabled），点击不跳转
                miss_row = page.locator(f'[data-testid="task-row"][data-task-id="{ids["t_src0002"]}"]')
                miss_chip = miss_row.locator('[data-testid="task-source-session"]')
                assert miss_chip.evaluate("el => el.tagName") == "SPAN"
                assert miss_chip.get_attribute("aria-disabled") == "true"
                assert miss_chip.inner_text().strip() == "Session deleted"
                miss_chip.click(force=True)
                page.wait_for_timeout(300)
                assert page.evaluate("location.pathname") == "/tasks"

                # 系统任务（无来源会话）：行内不渲染 chip，详情显示「无来源会话」
                sys_row = page.locator(f'[data-testid="task-row"][data-task-id="{ids["t_src0003"]}"]')
                assert sys_row.locator('[data-testid="task-source-session"]').count() == 0
                sys_row.locator("button[aria-expanded]").first.click()
                detail_chip = sys_row.locator('[data-testid="task-source-session"]')
                detail_chip.wait_for(state="visible", timeout=5_000)
                assert detail_chip.get_attribute("data-session-state") == "none"
                assert detail_chip.inner_text().strip() == "No source session"
                assert "Source session" in sys_row.inner_text()

                # 点击来源会话 chip → 跳回工作区并打开该会话
                row.locator('[data-testid="task-source-session"]').click()
                page.wait_for_function("() => location.pathname === '/'", timeout=10_000)
                page.get_by_text(title).first.wait_for(state="visible", timeout=10_000)
            finally:
                browser.close()
    finally:
        _stop(sidecar)
