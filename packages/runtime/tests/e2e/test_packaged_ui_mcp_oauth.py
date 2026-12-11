"""Remote MCP OAuth through the desktop web build: the server card's sign-in row."""

import json
import threading

import httpx
import pytest
import test_packaged_ui_tasks_overview as harness
import uvicorn
from playwright.sync_api import expect, sync_playwright
from test_mcp_oauth import FakeServer, _free_port

pytestmark = pytest.mark.e2e


def _fake_oauth_mcp() -> FakeServer:
    fake = FakeServer()
    fake.port = _free_port()
    config = uvicorn.Config(fake.app(), host="127.0.0.1", port=fake.port, log_level="error", lifespan="off")
    threading.Thread(target=uvicorn.Server(config).run, daemon=True).start()
    return fake


@pytest.mark.parametrize("width", [1440, 560])
def test_sign_in_from_the_server_card(tmp_path, monkeypatch, width):
    harness._require_runtime()
    fake = _fake_oauth_mcp()
    callback_port = _free_port()
    (tmp_path / "mcp").mkdir(exist_ok=True)
    (tmp_path / "mcp" / "mcp.json").write_text(json.dumps({"mcpServers": {"remote": {
        "transport": "streamable-http", "url": f"{fake.base}/mcp", "auth": "oauth"}}}))
    settings = harness._settings()
    monkeypatch.setattr(harness, "_settings", lambda: settings)
    port = harness._free_port()
    sidecar = harness._spawn_isolated(tmp_path, port=port, extra_env={"GINNO_MCP_OAUTH_PORT": str(callback_port)})
    try:
        harness._wait_health(port)
        with sync_playwright() as playwright:
            page = playwright.chromium.launch().new_page(viewport={"width": width, "height": 900})
            page.add_init_script("localStorage.setItem('ginno.language', 'en')")
            page.goto(f"http://127.0.0.1:{port}/settings/mcp")
            row = page.locator("[data-oauth-state]")
            expect(row).to_have_attribute("data-oauth-state", "required", timeout=20000)
            expect(row.get_by_text("Not signed in yet.")).to_be_visible()

            row.get_by_role("button", name="Authorize", exact=True).click()
            link = row.get_by_role("link", name="Open sign-in page")
            expect(link).to_be_visible(timeout=20000)
            assert link.get_attribute("href").startswith(fake.base + "/authorize")

            # The browser lands on the loopback callback that the runtime is listening on.
            location = httpx.get(link.get_attribute("href"), follow_redirects=False).headers["location"]
            assert location.startswith(f"http://localhost:{callback_port}/callback")
            assert httpx.get(location).status_code == 200

            expect(row).to_have_attribute("data-oauth-state", "authorized", timeout=20000)
            expect(row.get_by_text("Signed in")).to_be_visible()
            assert any(item["name"] == "remote" and item["connected"] and item["tools"] == 1
                       for item in harness._api(port, "GET", "/api/mcp")["status"])

            row.get_by_role("button", name="Sign out", exact=True).click()
            expect(row).to_have_attribute("data-oauth-state", "required", timeout=20000)
            assert not (tmp_path / "mcp" / "oauth" / "remote.json").exists()
    finally:
        sidecar.stop()
