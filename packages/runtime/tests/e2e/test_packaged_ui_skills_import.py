"""隔离设置页目录导入。拦截 POST，仅检验请求与展示，不安装任何技能。"""

from pathlib import Path

import pytest
import test_packaged_ui_tasks_overview as harness

pytestmark = pytest.mark.e2e


def test_skills_import_destination(tmp_path: Path):
    harness._require_runtime()
    from playwright.sync_api import expect, sync_playwright

    sidecar = harness._spawn_isolated(tmp_path)
    try:
        sidecar.wait_health()
        url = f"http://127.0.0.1:{sidecar.port}/settings/agents/skills"
        requests = []

        def capture(route):
            requests.append(route.request.post_data_json)
            route.fulfill(json={
                "ok": True, "scanned": 3, "imported": [{"name": "new"}],
                "skipped": [{"name": "same", "reason": "exists"}],
                "errors": [{"name": "broken", "error": "invalid manifest"}],
            })

        with sync_playwright() as pw:
            browser, page = harness._new_page(pw)
            try:
                page.route("**/api/skills/import-dir", capture)
                page.goto(url)
                submit = page.get_by_role("button", name="Import", exact=True)
                path = page.get_by_placeholder("/path/to/.molly/skills")
                path.fill(" /example/skills ")
                expect(submit).to_be_disabled()
                global_target = page.get_by_role("radio", name="Global", exact=True)
                agent_target = page.get_by_role("radio", name="Current agent")
                overwrite = page.get_by_role("checkbox", name="Overwrite an existing skill")
                global_target.check()
                overwrite.check()
                agent_target.check()
                expect(overwrite).to_have_count(0)
                expect(submit).to_be_disabled()
                picker = page.get_by_label("Select a target agent", exact=True)
                picker.select_option("research")
                submit.click()
                status = page.get_by_role("status").filter(has_text="Exclusive to")
                expect(status).to_contain_text("(research)")
                expect(status).to_contain_text("Exclusive skills")
                expect(status).to_contain_text("Skipped same")
                expect(status).to_contain_text("already exists")
                expect(status).to_contain_text("broken · invalid manifest")
                assert requests == [{"path": "/example/skills", "target": "agent", "agent_id": "research", "overwrite": False}]
                global_target.check()
                expect(overwrite).not_to_be_checked()
                overwrite.check()
                with page.expect_response("**/api/skills/import-dir"):
                    submit.click()
                assert requests[1:] == [{"path": "/example/skills", "overwrite": True}]

                session = harness._api(sidecar.port, "POST", "/api/sessions", {
                    "agent_id": "dev", "project_slug": "default", "workspace": str(tmp_path), "title": "Import test",
                })
                sid = session.get("session_id") or session["id"]
                page.evaluate("sid => localStorage.setItem('ginno-last-session', sid)", sid)
                page.reload()
                expect(agent_target.locator("..")).to_contain_text("(dev)", timeout=15000)
                agent_target.check()
                expect(picker).to_have_count(0)
                path.fill("/example/skills")
                submit.click()
                expect(status).to_contain_text("(dev)")
                assert requests[2:] == [{"path": "/example/skills", "target": "agent", "agent_id": "dev", "overwrite": False}]
            finally:
                browser.close()
    finally:
        sidecar.stop()


def test_private_import_confirmation_stays_in_agent(tmp_path: Path):
    harness._require_runtime()
    from playwright.sync_api import expect, sync_playwright

    src = tmp_path / "demo"
    src.mkdir()
    (src / "SKILL.md").write_text("---\nname: demo\ndescription: example\n---\nbash install.sh\n")
    (src / "install.sh").write_text("echo demo")
    home = tmp_path / "isolated"
    home.mkdir()
    sidecar = harness._spawn_isolated(home)
    try:
        sidecar.wait_health()
        base = f"http://127.0.0.1:{sidecar.port}/settings/agents"
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page()
            page.set_default_timeout(9000)
            page.goto(base + "/skills")
            page.get_by_role("radio", name="Current agent").check()
            page.get_by_label("Select a target agent", exact=True).select_option("dev")
            page.get_by_placeholder("/path/to/.molly/skills").fill(str(src))
            with page.expect_response("**/api/skills/import-dir") as response:
                page.get_by_role("button", name="Import", exact=True).click()
            assert response.value.json()["imported"][0]["requires_confirmation"]
            page.goto(base)
            page.locator("li[data-agent-id='dev'] [role='option']").click()
            page.locator("[data-agent-detail='dev'] [role='tab']", has_text="Skills").click()
            card = page.get_by_test_id("skill-confirm-demo")
            expect(card).to_be_visible()
            expect(card.get_by_role("checkbox").first).not_to_be_checked()
            with page.expect_response("**/api/skills/demo/confirm") as confirmed:
                card.get_by_role("button").last.click()
            assert confirmed.value.json()["ok"]
            expect(card).to_have_count(0)
            assert (home / "agents/dev/skills/demo/install.sh").is_file()
            assert not (home / "agents/research/skills/demo").exists()
            assert not (home / "skills/demo").exists()
            browser.close()
    finally:
        sidecar.stop()
