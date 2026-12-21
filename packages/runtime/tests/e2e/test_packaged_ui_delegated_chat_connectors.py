"""Drive the exported connectors UI with deterministic plugin API responses."""

from __future__ import annotations

from urllib.parse import urlsplit

import pytest
import test_packaged_ui_tasks_overview as harness

pytestmark = pytest.mark.e2e
PLUGINS = "/api/delegated-chat/plugins"
PLUGIN_URL = "https://git.example.org/team/" + "a" * 90 + ".git"
NAME = "Fixture chat"
SECRET = "fixture-only-credential"


class PluginAPI:
    def __init__(self):
        self.plugins = []
        self.install_requests = []
        self.update_requests = []
        self.test_requests = []
        self.authorize_requests = []
        self.require_login = False
        self.save_requests = []
        self.job_reads = []
        self.writes = []
        self.finish_install = False
        self.expose_installed = True
        self.interrupt_poll = True
        self.stale_once = True
        self.plugin = {
            "manifest": {"id": "fixture", "name": NAME, "auto_reply": True, "fields": [
                {"id": "peer", "label": "Direct message ID", "secret": False, "required": True},
                {"id": "token", "label": "Authorization token", "secret": True, "required": True},
            ]},
            "url": PLUGIN_URL, "commit": "2" * 40, "revision": 0, "mode": "review",
            "values": {}, "secret_fields_set": [], "status": "unconfigured", "instance_id": None,
        }

    @staticmethod
    def job(job_id, state, clone, manifest, protocol, *, plugin_id=None, error=None):
        return {"id": job_id, "url": PLUGIN_URL, "state": state, "plugin_id": plugin_id, "error": error,
                "stages": {"clone": clone, "manifest": manifest, "protocol": protocol}}

    def route(self, route):
        method = route.request.method
        path = urlsplit(route.request.url).path
        if method != "GET":
            self.writes.append((method, path))
        if path == PLUGINS and method == "GET":
            return route.fulfill(json={"plugins": self.plugins}) if self.plugins and self.expose_installed else route.continue_()
        if path == f"{PLUGINS}/installations" and method == "POST":
            self.install_requests.append(route.request.post_data_json)
            job = "first" if len(self.install_requests) == 1 else "retry"
            return route.fulfill(status=202, json=self.job(job, "running", "running", "waiting", "waiting"))
        if path == f"{PLUGINS}/fixture/updates" and method == "POST":
            self.update_requests.append(route.request.post_data_json)
            return route.fulfill(status=202, json=self.job("update", "running", "running", "waiting", "waiting"))
        if method == "GET" and path.startswith(f"{PLUGINS}/installations/"):
            job = path.rsplit("/", 1)[-1]
            self.job_reads.append(job)
            if job == "update":
                self.plugin = {**self.plugin, "revision": 1, "commit": "3" * 40,
                               "manifest": {**self.plugin["manifest"], "contact_discovery": True,
                                            "auto_reply": False, "fields": [
                    {"id": "profile", "label": "DWS profile", "secret": False, "required": False, "auto_fill": True},
                ]}}
                self.plugins = [self.plugin]
                return route.fulfill(json=self.job(job, "succeeded", "passed", "passed", "passed", plugin_id="fixture"))
            if job == "first":
                return route.fulfill(json=self.job(job, "failed", "passed", "failed", "waiting",
                                                   error="INVALID_MANIFEST_OR_ENTRY"))
            if self.interrupt_poll:
                self.interrupt_poll = False
                return route.fulfill(status=503, json={"code": "CONNECTOR_UNAVAILABLE"})
            if not self.finish_install:
                return route.fulfill(json=self.job(job, "running", "passed", "passed", "running"))
            self.plugins = [self.plugin]
            return route.fulfill(json=self.job(job, "succeeded", "passed", "passed", "passed", plugin_id="fixture"))
        if path == f"{PLUGINS}/fixture/test" and method == "POST":
            payload = route.request.post_data_json
            self.test_requests.append(payload)
            if self.require_login:
                return route.fulfill(json={"ok": False, "error": "LOCAL_LOGIN_REQUIRED",
                                           "stages": {"account_binding": "failed", "history_read": "waiting"}})
            ok = payload["values"].get("peer") != "unreadable"
            return route.fulfill(json={"ok": ok, "error": None if ok else "HISTORY_UNREADABLE",
                                       "stages": {"account_binding": "passed", "history_read": "passed" if ok else "failed"}})
        if path == f"{PLUGINS}/fixture/authorize" and method == "POST":
            self.authorize_requests.append(route.request.post_data_json)
            self.require_login = False
            return route.fulfill(json={"resolved_values": {"profile": "fixture-org:fixture-user"},
                                       "connection": {"ok": True, "error": None, "stages": {
                                           "account_binding": "passed", "history_read": "passed",
                                       }}})
        if path == f"{PLUGINS}/fixture/config" and method == "PUT":
            payload = route.request.post_data_json
            self.save_requests.append(payload)
            if self.stale_once:
                self.stale_once = False
                self.plugin = {**self.plugin, "revision": 1, "values": {"peer": "saved-elsewhere"},
                               "secret_fields_set": ["token"], "status": "offline"}
                self.plugins = [self.plugin]
                return route.fulfill(status=409, json={"code": "STALE_CONFIG"})
            values = payload["values"]
            if self.plugin["manifest"].get("contact_discovery") and not values.get("profile"):
                values = {**values, "profile": "fixture-org:fixture-user"}
            self.plugin = {**self.plugin, "revision": 2, "values": values, "mode": payload["mode"],
                           "secret_fields_set": ["token"], "status": "online", "instance_id": "local-fixture"}
            self.plugins = [self.plugin]
            return route.fulfill(json=self.plugin)
        return route.fulfill(status=404, json={"code": "UNEXPECTED_REQUEST"})


@pytest.fixture
def connector_app(tmp_path, monkeypatch, request):
    harness._require_runtime()
    from playwright.sync_api import sync_playwright

    language = getattr(request, "param", "en")
    settings = {**harness._settings(), "language": language}
    monkeypatch.setattr(harness, "_settings", lambda: settings)
    sidecar = harness._spawn_isolated(tmp_path)
    try:
        sidecar.wait_health()
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            try:
                page = browser.new_page(viewport={"width": 390, "height": 820}, locale=language)
                page.add_init_script(f"localStorage.setItem('ginno.language', '{language}')")
                api = PluginAPI()
                # Block delegated writes outside the management API. No request can reach a channel.
                page.route("**/api/delegated-chat/**", api.route)
                page.goto(f"http://127.0.0.1:{sidecar.port}/connectors", wait_until="load")
                yield page, api
            finally:
                browser.close()
    finally:
        sidecar.stop()


def test_delegated_connector_install_retry_and_configure(connector_app):
    from playwright.sync_api import expect

    page, api = connector_app
    expect(page.get_by_text("No delegated chat plugins installed.")).to_be_visible()
    manage = page.get_by_role("button", name="Manage Delegated Chat")
    expect(manage).to_have_count(1)
    manage.press("Enter")
    drawer = page.locator("#delegated-drawer-title").locator("xpath=ancestor::dialog")
    expect(drawer.get_by_role("heading", name="Installed plugins")).to_be_focused()
    expect(drawer.get_by_text("0 plugins")).to_be_visible()
    install = drawer.get_by_role("button", name="Install from Git")
    install.press("Enter")
    dialog = page.get_by_role("dialog", name="Install from Git")
    url = dialog.get_by_label("HTTPS Git repository URL")
    expect(url).to_be_focused()
    for _ in range(5):
        page.keyboard.press("Tab")
        assert not manage.evaluate("el => el === document.activeElement")
        assert not install.evaluate("el => el === document.activeElement")
    page.keyboard.press("Escape")
    expect(install).to_be_focused()
    expect(drawer).to_be_visible()
    assert not api.install_requests

    install.press("Enter")
    url.fill("http://git.example.org/team/repo")
    dialog.get_by_role("button", name="Install", exact=True).click()
    expect(url).to_be_focused()
    expect(url).to_have_attribute("aria-invalid", "true")
    expect(dialog.get_by_role("alert")).to_have_text("Enter a complete HTTPS Git repository URL.")
    assert not api.install_requests

    url.fill(PLUGIN_URL)
    url.press("Enter")
    manifest = dialog.get_by_role("listitem").filter(has_text="Check plugin manifest and entry point")
    expect(manifest).to_contain_text("Failed")
    expect(dialog.get_by_role("listitem").filter(has_text="Start plugin")).to_contain_text("Waiting")
    expect(dialog.get_by_role("button", name="Retry installation")).to_be_focused()
    page.keyboard.press("Enter")
    resume = dialog.get_by_role("button", name="Check installation again")
    expect(resume).to_be_focused()
    resume.press("Enter")
    expect(dialog.get_by_role("listitem").filter(has_text="Start plugin")).to_contain_text("In progress")
    assert api.install_requests == [{"url": PLUGIN_URL}, {"url": PLUGIN_URL}]
    assert api.job_reads[:3] == ["first", "retry", "retry"]
    api.expose_installed = False
    api.finish_install = True
    done = dialog.get_by_role("button", name="Done")
    expect(done).to_be_focused()
    expect(dialog.get_by_role("listitem").filter(has_text="Start plugin")).to_contain_text("Passed")
    settings = drawer.get_by_role("button", name=f"Settings for {NAME}")
    done.press("Enter")
    expect(drawer.get_by_role("heading", name="Installed plugins")).to_be_focused()
    api.expose_installed = True
    expect(settings).to_be_focused(timeout=10_000)
    assert drawer.evaluate("el => el.scrollWidth === el.clientWidth")

    settings.press("Enter")
    expect(drawer.get_by_role("heading", name=NAME)).to_be_focused()
    test = drawer.get_by_role("button", name="Test connection")
    peer = drawer.get_by_label("Direct message ID")
    token = drawer.get_by_label("Authorization token")
    test.click()
    expect(peer).to_be_focused()
    expect(peer).to_have_attribute("aria-invalid", "true")
    assert not api.test_requests

    peer.fill("unreadable")
    token.fill(SECRET)
    expect(token).to_have_attribute("type", "password")
    test.click()
    expect(drawer.get_by_role("listitem").filter(has_text="Read direct message history")).to_contain_text("Failed")
    expect(drawer.get_by_role("alert")).to_contain_text("Could not read direct message history")
    peer.fill("local-dm")
    test.click()
    expect(drawer.get_by_text("Read-only connection test passed.")).to_be_visible()
    assert [item["values"] for item in api.test_requests] == [{"peer": "unreadable"}, {"peer": "local-dm"}]
    assert not api.save_requests

    save = drawer.get_by_role("button", name="Save settings")
    save.click()
    expect(drawer.get_by_role("alert")).to_contain_text("These settings changed elsewhere")
    expect(save).to_have_attribute("aria-disabled", "true")
    drawer.get_by_role("button", name="Discard edits and reload saved settings").click()
    expect(peer).to_have_value("saved-elsewhere")
    expect(token).to_have_value("")
    expect(drawer.get_by_text("Credential saved. Leave blank to keep it.")).to_be_visible()
    peer.fill("local-dm")
    drawer.get_by_role("radio", name="Confirm the first message, then reply automatically").check()
    save.click()
    expect(drawer.get_by_text("Settings saved.", exact=True)).to_be_visible()
    assert api.save_requests == [
        {"revision": 0, "mode": "review", "values": {"peer": "local-dm"}, "secrets": {"token": SECRET}},
        {"revision": 1, "mode": "auto", "values": {"peer": "local-dm"}, "secrets": {}},
    ]
    drawer.get_by_role("button", name="Activity", exact=True).click()
    expect(drawer.get_by_text("Read-only connection test passed.")).to_be_visible()
    expect(drawer.get_by_text("Connection test failed.", exact=False)).to_be_visible()
    expect(drawer.get_by_text("Settings saved · Confirm the first message, then reply automatically")).to_be_visible()
    drawer.get_by_role("button", name="Back to plugins").press("Enter")
    expect(settings).to_be_focused()
    page.keyboard.press("Escape")
    expect(manage).to_be_focused()
    expect(page.get_by_text("1 plugin installed · 1 connected")).to_be_visible()
    expect(page.get_by_text(NAME, exact=True)).to_have_count(0)
    assert api.writes == [
        ("POST", f"{PLUGINS}/installations"), ("POST", f"{PLUGINS}/installations"),
        ("POST", f"{PLUGINS}/fixture/test"), ("POST", f"{PLUGINS}/fixture/test"),
        ("PUT", f"{PLUGINS}/fixture/config"), ("PUT", f"{PLUGINS}/fixture/config"),
    ]


@pytest.mark.parametrize("connector_app", ["zh-CN"], indirect=True)
def test_delegated_connector_uses_manifest_capabilities_in_chinese(connector_app):
    from playwright.sync_api import expect

    page, api = connector_app
    api.plugin["manifest"]["auto_reply"] = False
    api.plugins = [api.plugin]
    manage = page.get_by_role("button", name="管理代聊")
    expect(manage).to_be_visible()
    expect(page.get_by_text("已安装 1 个插件 · 0 个已连接")).to_be_visible(timeout=10_000)
    manage.press("Enter")
    page.get_by_role("button", name=f"设置 {NAME}").press("Enter")
    drawer = page.get_by_role("dialog", name=NAME)
    expect(drawer.get_by_role("heading", name="账号授权与单聊绑定")).to_be_visible()
    expect(drawer.get_by_role("radio", name="逐条确认")).to_be_checked()
    expect(drawer.get_by_role("radio")).to_have_count(1)
    assert not api.writes


@pytest.mark.parametrize("width", [390, 1280])
def test_delegated_connector_matches_action_density_and_reports_old_runtime(connector_app, width):
    from playwright.sync_api import expect

    page, _ = connector_app
    page.set_viewport_size({"width": width, "height": 820})
    page.route("**/api/delegated-chat/plugins", lambda route: route.fulfill(status=422, json={
        "detail": [
            {"type": "missing", "loc": ["query", "project_slug"]},
            {"type": "missing", "loc": ["query", "session_id"]},
        ],
    }))
    page.reload()
    manage = page.get_by_role("button", name="Manage Delegated Chat")
    # 2026-12-22 字号阶梯：`text-xs` 并入 meta 档 11px，与下方抽屉里的操作按钮
    # （Install from Git，11px）真正同密度——之前 12 对 11 其实是两档。
    expect(manage).to_have_css("font-size", "11px")
    assert manage.bounding_box()["height"] < 40
    manage.press("Enter")
    drawer = page.locator("#delegated-drawer-title").locator("xpath=ancestor::dialog")
    heading = drawer.get_by_role("heading", name="Installed plugins")
    expect(heading).to_be_focused()
    expect(heading).to_have_css("outline-style", "none")
    expect(heading).to_have_css("font-size", "11px")
    expect(drawer.get_by_role("alert")).to_contain_text("Update Ginno and restart")
    install = drawer.get_by_role("button", name="Install from Git")
    expect(install).to_be_disabled()
    expect(install).to_have_css("font-size", "11px")
    assert install.bounding_box()["height"] < 36
    page.keyboard.press("Escape")
    expect(manage).to_be_focused()


def test_update_replaces_fixed_recipient_fields_with_account_form(connector_app):
    from playwright.sync_api import expect

    page, api = connector_app
    api.plugins = [api.plugin]
    api.stale_once = False
    page.reload()
    page.get_by_role("button", name="Manage Delegated Chat").click()
    settings = page.get_by_role("button", name=f"Settings for {NAME}")
    page.get_by_role("button", name=f"Update {NAME} from Git").click()
    drawer = page.get_by_role("dialog", name=NAME)
    update = page.get_by_role("dialog", name="Update from Git")
    expect(update.get_by_label("HTTPS Git repository URL")).to_have_value(PLUGIN_URL)
    assert not api.update_requests
    update.get_by_role("button", name="Update", exact=True).click()
    update.get_by_role("button", name="Done").click()
    expect(settings).to_be_focused()
    expect(page.get_by_text("Plugin updated. Open settings to review the account.")).to_be_visible()
    settings.click()
    expect(drawer.get_by_label("Direct message ID")).to_have_count(0)
    expect(drawer.get_by_role("heading", name="Account authorization", exact=True)).to_be_visible()
    profile = drawer.get_by_label("DWS profile")
    expect(profile).to_have_value("")
    expect(drawer.get_by_text("Leave blank to use the account logged in on this computer.")).to_be_visible()
    drawer.get_by_role("button", name="Test connection").click()
    expect(drawer.get_by_text("Check access to recent chats")).to_be_visible()
    drawer.get_by_role("button", name="Save settings").click()
    expect(drawer.get_by_text("Settings saved.")).to_be_visible()
    expect(profile).to_have_value("fixture-org:fixture-user")
    account = {"revision": 1, "mode": "review", "values": {"profile": ""}, "secrets": {}}
    assert api.update_requests == [{"revision": 0}]
    assert api.test_requests == api.save_requests == [account]


def test_connection_test_signs_in_only_when_required_then_keeps_the_verified_account(connector_app):
    from playwright.sync_api import expect

    page, api = connector_app
    api.plugin["manifest"] = {**api.plugin["manifest"], "contact_discovery": True, "auto_reply": False, "fields": [
        {"id": "profile", "label": "DWS profile", "secret": False, "required": False, "auto_fill": True},
    ]}
    api.plugins = [api.plugin]
    page.reload()
    page.get_by_role("button", name="Manage Delegated Chat").click()
    page.get_by_role("button", name=f"Settings for {NAME}").click()
    drawer = page.get_by_role("dialog", name=NAME)
    profile = drawer.get_by_label("DWS profile")
    test = drawer.get_by_role("button", name="Test connection")
    test.click()
    expect(drawer.get_by_text("Read-only connection test passed.")).to_be_visible()
    assert not api.authorize_requests
    api.require_login = True
    test.click()
    expect(profile).to_have_value("fixture-org:fixture-user")
    expect(drawer.get_by_text("Read-only connection test passed.")).to_be_visible()
    assert len(api.test_requests) == 2 and api.authorize_requests == api.test_requests[1:]
    assert not api.save_requests
