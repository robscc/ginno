"""Packaged-UI e2e: session 行右键菜单 + 手动「标为未读」（2026-11-16）。

链路验收：右键 session 行 → SessionContextMenu（动作与扇形菜单同源
useRowActions）→ 点「Mark as unread」→ POST /unread（forced_unread）→
侧栏行紫点（unread 装饰）出现。
"""

import os
import socket
import time
from pathlib import Path

import _sidecar as sc
import pytest

from ginno_runtime import jsonx as json

pytestmark = pytest.mark.e2e

_RUNTIME_DIST = Path(__file__).resolve().parents[2] / "dist" / "ginno-runtime"
RUNTIME_BIN = _RUNTIME_DIST / "ginno-runtime" if _RUNTIME_DIST.is_dir() else _RUNTIME_DIST
PORT = 8898


def _port_open(port: int) -> bool:
    s = socket.socket()
    s.settimeout(0.3)
    try:
        s.connect(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _wait_health(port: int, timeout: float = 40) -> None:
    import urllib.request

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
        "language": "en",
        "providers": {
            "anthropic": {"enabled": False, "protocol": "anthropic", "api_key": "", "default_model": "x", "base_url": "", "max_tokens": 1, "temperature": 0.7, "timeout_s": 5},
            "openai": {"enabled": False, "protocol": "openai", "api_key": "", "default_model": "x", "base_url": "", "org_id": "", "max_tokens": 1},
            "custom": {"enabled": True, "protocol": "openai-compatible", "name": "t", "api_key": "k", "base_url": "http://127.0.0.1:1", "model": "m", "max_tokens": 100, "temperature": 0.7, "timeout_s": 5},
        },
        "permissions": {"allow": [], "deny": [], "ask": []},
        "hooks": {},
        "knowledge": {"enabled": False},
    }


def test_packaged_ui_session_context_menu_mark_unread(tmp_path):
    if not RUNTIME_BIN.exists():
        pytest.skip("packaged sidecar not built (run `make runtime`)")
    try:
        from playwright.sync_api import expect, sync_playwright
    except Exception:
        pytest.skip("playwright not installed")
    if _port_open(PORT):
        pytest.skip(f"port {PORT} already in use")

    home = tmp_path / "home"
    home.mkdir()
    (home / "settings.json").write_text(json.dumps(_settings()))

    env = dict(os.environ, GINNO_HOME=str(home), GINNO_FAKE_LLM="1", GINNO_RUNTIME_PORT=str(PORT))
    proc = sc.spawn_sidecar(str(RUNTIME_BIN), env)
    try:
        _wait_health(PORT)
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page()
            page.goto(f"http://127.0.0.1:{PORT}/", wait_until="load")

            # 一轮 fake 对话 → 侧栏出现一条会话行
            ta = page.locator("textarea").first
            ta.click()
            ta.fill("unread check")
            with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/seen")) as initial:
                ta.press("Enter")
            assert initial.value.ok

            # 新建（回 home 落点）让会话行失去选中态——紫点渲染条件含 !sel
            page.get_by_title("Back to the landing", exact=False).first.click()
            row = page.locator(".nav-item.group", has_text="unread check").first
            expect(row).to_be_visible()

            # 右键 → 上下文菜单出现，动作与扇形菜单同源（含 fork/pin/…）
            row.click(button="right")
            menu = page.locator('[role="menu"]')
            assert menu.count() >= 1, "context menu should open on right-click"
            assert page.locator('[role="menuitem"]', has_text="Mark as unread").count() == 1

            # 点「Mark as unread」→ 行内紫点（服务端 unread 装饰）出现
            with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/unread")) as marked:
                page.get_by_role("menuitem", name="Mark as unread", exact=True).click()
            assert marked.value.ok
            # Both the title and preview can contain the word "unread".
            dot = row.get_by_title("New unread replies — open to read", exact=True)
            expect(dot).to_be_visible()

            # 右键再次打开 → 现在是「Mark as read」（双态）
            row.click(button="right")
            assert page.locator('[role="menuitem"]', has_text="Mark as read").count() == 1
            with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/seen")) as seen:
                page.get_by_role("menuitem", name="Mark as read", exact=True).click()
            assert seen.value.ok
            expect(dot).to_have_count(0)
            browser.close()
    finally:
        sc.stop_sidecar(proc)


def test_packaged_ui_opening_session_clears_manual_unread(tmp_path):
    """阅读末尾后同时清除服务端未读、行内紫点和右键菜单的未读状态。"""
    if not RUNTIME_BIN.exists():
        pytest.skip("packaged sidecar not built (run `make runtime`)")
    try:
        from playwright.sync_api import expect, sync_playwright
    except Exception:
        pytest.skip("playwright not installed")
    if _port_open(PORT):
        pytest.skip(f"port {PORT} already in use")

    home = tmp_path / "home"
    home.mkdir()
    (home / "settings.json").write_text(json.dumps(_settings()))

    env = dict(os.environ, GINNO_HOME=str(home), GINNO_FAKE_LLM="1", GINNO_RUNTIME_PORT=str(PORT))
    proc = sc.spawn_sidecar(str(RUNTIME_BIN), env)
    try:
        _wait_health(PORT)
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page()
            page.goto(f"http://127.0.0.1:{PORT}/", wait_until="load")

            ta = page.locator("textarea").first
            ta.click()
            ta.fill("open clears unread")
            with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/seen")) as initial:
                ta.press("Enter")
            assert initial.value.ok

            # 回 home 让行失去选中态（紫点条件含 !sel）
            page.get_by_title("Back to the landing", exact=False).first.click()
            row = page.locator(".nav-item.group", has_text="open clears unread").first
            expect(row).to_be_visible()

            # 标为未读 → 紫点出现
            row.click(button="right")
            with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/unread")) as marked:
                page.get_by_role("menuitem", name="Mark as unread", exact=True).click()
            assert marked.value.ok
            # Both the title and preview can contain the word "unread".
            dot = row.get_by_title("New unread replies — open to read", exact=True)
            expect(dot).to_be_visible()
            with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/seen")) as seen:
                row.click()
                expect(page.locator("[data-chat-scroll] [data-msg-id]").last).to_be_in_viewport()
            assert seen.value.ok
            # The selected row hides its indicator. Check again after leaving.
            page.get_by_title("Back to the landing", exact=False).first.click()
            expect(row).to_be_visible()
            expect(dot).to_have_count(0)

            # 菜单也应回到「Mark as unread」双态（证明 unreadNow 已 false）
            row = page.locator(".nav-item.group", has_text="open clears unread").first
            row.click(button="right")
            assert page.locator('[role="menuitem"]', has_text="Mark as unread").count() == 1, (
                "打开会话后菜单应回到「标为未读」，说明已读态生效"
            )
            browser.close()
    finally:
        sc.stop_sidecar(proc)
