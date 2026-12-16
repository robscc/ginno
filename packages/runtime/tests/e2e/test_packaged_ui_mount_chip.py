"""Home mount trigger shares composer picker geometry and keeps pending folders local."""

import pytest
import test_packaged_ui_tasks_overview as smoke

pytestmark = pytest.mark.e2e


def _metrics(button):
    return button.evaluate("""el => {
        const box = el.getBoundingClientRect(), style = getComputedStyle(el);
        return [box.height, style.fontSize, style.borderRadius, style.borderWidth, style.borderStyle,
                el.querySelector('svg').getBoundingClientRect().width];
    }""")


@pytest.mark.parametrize("locale,theme", [("zh-CN", "light"), ("en", "dark")])
def test_home_mount_picker(tmp_path, monkeypatch, locale, theme):
    smoke._require_runtime()
    from playwright.sync_api import expect, sync_playwright

    settings = {**smoke._settings(), "language": locale}
    monkeypatch.setattr(smoke, "_settings", lambda: settings)
    zh = locale == "zh-CN"
    label = "挂载" if zh else "Mount"
    title = "本会话挂载的上下文文件夹" if zh else "Context folders mounted for this session"
    folder = tmp_path / "sample-project"
    folder.mkdir()
    home = tmp_path / "runtime"
    home.mkdir()
    with smoke._spawn_isolated(home.resolve()) as sidecar, sync_playwright() as pw:
        sidecar.wait_health()
        smoke._api(sidecar.port, "POST", "/api/folders", {"path": str(folder.resolve())})
        browser = pw.chromium.launch()
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 960})
            page.add_init_script(
                f"localStorage.setItem('ginno.language', '{locale}');"
                f"localStorage.setItem('ginno-theme', '{theme}')"
            )
            page.goto(sidecar.base)
            mount = page.get_by_title(title, exact=True)
            model = page.get_by_test_id("model-button")
            thinking = page.get_by_test_id("thinking-button")
            expect(mount).to_have_text(label)
            expect(thinking).to_be_visible()
            assert page.locator("html").evaluate("e => e.classList.contains('light')") == zh
            assert _metrics(mount) == _metrics(model) == _metrics(thinking)
            assert mount.evaluate("""el => {
                const top = el.getBoundingClientRect().top;
                return ['model-button', 'thinking-button'].every(id =>
                    document.querySelector(`[data-testid="${id}"]`).getBoundingClientRect().top === top);
            }""")
            page.set_viewport_size({"width": 900, "height": 600})
            for button in (mount, model, thinking):
                expect(button).to_be_in_viewport(ratio=1)
            model.focus()
            page.keyboard.press("Shift+Tab")
            expect(mount).to_be_focused()
            mount.click()
            add = page.get_by_title("挂载此目录" if zh else "Mount this folder", exact=True)
            expect(add).to_be_visible()
            add.click()
            expect(mount).to_have_text("1")
            remove = page.get_by_title("从本会话卸载" if zh else "Unmount from this session")
            expect(remove).to_be_visible()
            page.mouse.click(1, 1)
            expect(mount).to_have_attribute("aria-expanded", "false")
            page.set_viewport_size({"width": 480, "height": 900})
            for button in (mount, model, thinking):
                expect(button).to_be_in_viewport(ratio=1)
            mount.press("Enter")
            heading = page.get_by_text(
                "本会话的上下文文件夹" if zh else "This session's context folders", exact=True
            )
            expect(heading.locator("..")).to_be_in_viewport(ratio=1)
            remove.click()
            expect(mount).to_have_text(label)
            expect(heading.locator("..")).to_be_in_viewport(ratio=1)
        finally:
            browser.close()
