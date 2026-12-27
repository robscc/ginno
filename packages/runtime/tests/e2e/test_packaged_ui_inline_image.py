"""Markdown images stay in the same paragraph flow on live and replay paths."""

from urllib.parse import unquote, urlsplit

import pytest
import test_packaged_ui_tasks_overview as harness
from langchain_core.messages import AIMessage, HumanMessage
from playwright.sync_api import expect
from test_packaged_ui_responses_images import IMAGE_SAVE_BRIDGE
from test_packaged_ui_transcript_event_rows import app as app
from test_packaged_ui_transcript_event_rows import (
    capture_socket,
    open_session,
    save_messages,
    send_frame,
    wait_for_session_socket,
)

from ginno_runtime import paths

pytestmark = pytest.mark.e2e

PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c6330a83ef41f0004b9026d8342be1f0000000049454e44ae426082"
)


def test_markdown_images_follow_prose_live_and_after_reload(app):
    page, port, sid = app
    folder = paths.session_files_dir("default", sid)
    first = folder / "图1 (治理流程).png"
    second = folder / "图2-作答判断与回退.png"
    relative = folder / "旧文件名.png"
    generated = folder / "末尾产物.png"
    for image in (first, second, relative, generated):
        image.write_bytes(PNG)
    entries = [harness._api(port, "POST", "/api/files/ensure-registered", {
        "session_id": sid, "path": str(image),
    })["file"] for image in (first, second, generated)]
    requests = []
    page.on("request", lambda req: requests.append(unquote(urlsplit(req.url).path)))
    page.add_init_script(IMAGE_SAVE_BRIDGE)
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)

    turn = "markdown-image-turn"
    send_frame(page, sid, "turn.start", turn_id=turn, agent_id="dev")
    for entry in entries:
        send_frame(page, sid, "image.emit", turn_id=turn, file_id=entry["id"], name=entry["name"])
    first_gallery_image = page.locator(f'img[src*="/{entries[0]["id"]}/inline"]')
    expect(first_gallery_image).to_have_js_property("naturalWidth", 1)

    prefix = f"Before the diagrams.\n\n![First diagram](<{first}"
    suffix = (
        f">)\n\nBetween the diagrams.\n\n![Second diagram](<{second}>)\n\n"
        "![Relative diagram](旧文件名.png)\n\n"
        f"![Missing diagram](<{folder / 'removed.png'}>)\n\nAfter the diagrams."
    )
    send_frame(page, sid, "token.delta", turn_id=turn, content=prefix)
    expect(page.get_by_text("Before the diagrams.", exact=True)).to_be_visible()
    assert "/api/files/resolve-image" not in requests
    send_frame(page, sid, "token.delta", turn_id=turn, content=suffix)

    def assert_diagrams():
        row = page.locator("[data-find-row]").filter(has_text="Before the diagrams.")
        for alt in ("First diagram", "Second diagram", "Relative diagram"):
            image = row.get_by_role("img", name=alt, exact=True)
            expect(image).to_be_visible()
            expect(image).to_have_js_property("naturalWidth", 1)
        # Three in Markdown, and the one automatic image that Markdown never cites.
        expect(row.locator('img[src*="/api/files/"]')).to_have_count(4)
        expect(row.get_by_text("Missing diagram", exact=True)).to_be_visible()
        expect(row.get_by_role("img", name="Missing diagram")).to_have_count(0)
        assert row.evaluate("""el => {
            const paragraphs = Array.from(el.querySelectorAll('p'));
            const index = text => paragraphs.findIndex(p => p.textContent === text);
            const image = alt => paragraphs.findIndex(p => p.querySelector(`img[alt="${alt}"]`));
            return index('Before the diagrams.') < image('First diagram') &&
              image('First diagram') < index('Between the diagrams.') &&
              index('Between the diagrams.') < image('Second diagram') &&
              image('Second diagram') < index('After the diagrams.');
        }""")
        return row

    row = assert_diagrams()
    first_image = row.get_by_role("img", name="First diagram")
    first_image.click()
    expect(page.get_by_role("dialog", name="Image preview")).to_be_visible()
    # Exercise paste with the headless browser's clipboard, without mocking write().
    preview = page.get_by_role("dialog", name="Image preview")
    preview.get_by_role("button", name="Zoom in").click()
    zoom = preview.get_by_role("button", name="Reset zoom")
    expect(zoom).to_have_text("125%")
    preview.locator("img").click(button="right")
    copy = page.get_by_role("menuitem", name="Copy Image", exact=True)
    page.context.grant_permissions(["clipboard-write"])
    copy.click()
    expect(page.get_by_text("Image copied", exact=True)).to_be_visible()
    expect(preview).to_be_visible()
    expect(zoom).to_have_text("125%")
    page.evaluate('''() => {
        const target = document.createElement('textarea');
        target.id = 'paste-target';
        document.body.append(target);
        target.addEventListener('paste', async e => {
            e.preventDefault();
            const file = e.clipboardData.files[0];
            if (!file) return;
            const bitmap = await createImageBitmap(file);
            const ctx = new OffscreenCanvas(1, 1).getContext("2d");
            ctx.drawImage(bitmap, 0, 0);
            window.pastedImage = [file.type, bitmap.width, bitmap.height, ...ctx.getImageData(0, 0, 1, 1).data];
            bitmap.close();
        }, {once: true});
        target.focus();
    }''')
    page.keyboard.press("ControlOrMeta+v")
    page.wait_for_function("window.pastedImage", timeout=5000)
    assert page.evaluate("window.pastedImage") == ["image/png", 1, 1, 48, 123, 194, 255]
    page.evaluate("document.getElementById('paste-target').remove()")
    preview.locator("img").focus()
    page.keyboard.press("Escape")
    expect(page.get_by_role("dialog", name="Image preview")).to_have_count(0)

    first_image.click(button="right")
    page.get_by_role("menuitem", name="Save Image To…").click()
    dialog = page.get_by_role("dialog", name="Save image", exact=True)
    expect(dialog.get_by_role("textbox", name="File name")).to_have_value(first.stem)
    dialog.get_by_role("button", name="Save", exact=True).click()
    expect(dialog).to_have_count(0)
    written, = page.evaluate("window.imageSaveCalls.filter(call => call.cmd === 'image_save_write')")
    assert written["name"] == first.name and bytes(written["bytes"]) == PNG

    send_frame(page, sid, "token.delta", turn_id=turn, content="\n\nStill streaming.")
    expect(row.get_by_text("Still streaming.", exact=True)).to_be_visible()
    assert requests.count("/api/files/resolve-image") == 4

    body = prefix + suffix
    save_messages(sid, [
        HumanMessage(content="Show the diagrams", id=turn),
        AIMessage(content=body, id="markdown-image-replay", additional_kwargs={
            "ginno_images": [str(image) for image in (first, second, generated)],
        }),
    ])
    history = harness._api(port, "GET", f"/api/sessions/{sid}/history")
    reply = next(message for message in history["messages"] if message["role"] == "assistant")
    assert prefix + suffix == next(block["text"] for block in reply["blocks"] if block["kind"] == "text")
    open_session(page, port, sid)
    assert_diagrams()
    assert all(not path.startswith(f"{folder}/") for path in requests)


def test_lightbox_zoom_pan_navigation_and_reset(app):
    import base64

    page, port, sid = app
    page.set_viewport_size({"width": 1100, "height": 740})
    page.add_init_script(IMAGE_SAVE_BRIDGE)
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    # A large image exercises fitting and panning. The gallery's second image is tiny.
    large = page.evaluate("""() => {
        const canvas = document.createElement('canvas');
        canvas.width = 1800;
        canvas.height = 1200;
        canvas.getContext('2d').fillRect(0, 0, 900, 600);
        return canvas.toDataURL().split(',')[1];
    }""")
    turn = "zoom-test"
    send_frame(page, sid, "turn.start", turn_id=turn, agent_id="dev")
    for name, data in [("large.png", base64.b64decode(large)), ("tiny.png", PNG)]:
        path = paths.session_files_dir("default", sid) / name
        path.write_bytes(data)
        entry = harness._api(port, "POST", "/api/files/ensure-registered", {
            "session_id": sid, "path": str(path),
        })["file"]
        send_frame(page, sid, "image.emit", turn_id=turn, file_id=entry["id"], name=name)

    thumb = page.get_by_role("button", name="Open preview large.png")
    thumb.click()
    preview = page.get_by_role("dialog", name="Image preview")
    image = preview.locator("img")
    plus = preview.get_by_role("button", name="Zoom in", exact=True)
    minus = preview.get_by_role("button", name="Zoom out", exact=True)
    reset = preview.get_by_role("button", name="Reset zoom", exact=True)
    expect(reset).to_have_text("100%")
    expect(image).to_have_js_property("naturalWidth", 1800)
    preview.evaluate("el => Promise.all(el.getAnimations({subtree: true}).map(a => a.finished))")
    fit = image.bounding_box()
    assert fit["width"] <= 1100 and fit["height"] <= 740
    plus.click()
    expect(reset).to_have_text("125%")
    enlarged = image.bounding_box()
    assert enlarged["width"] == pytest.approx(fit["width"] * 1.25, abs=1)
    page.mouse.move(550, 370)
    page.mouse.down()
    page.mouse.move(530, 350, steps=4)
    page.wait_for_function(
        "([img, x]) => Math.abs(img.getBoundingClientRect().x - x) < 1",
        arg=[image.element_handle(), enlarged["x"] - 20],
    )
    page.mouse.move(250, 330, steps=4)
    page.mouse.up()
    # Panning stops at the edge. No blank space opens on the right.
    page.wait_for_function(
        "img => Math.abs(img.getBoundingClientRect().right - innerWidth) < 1",
        arg=image.element_handle(),
    )
    minus.click()
    expect(reset).to_have_text("100%")
    assert image.bounding_box() == pytest.approx(fit, abs=1)
    page.keyboard.press("-")
    expect(reset).to_have_text("80%")
    assert image.bounding_box()["width"] < fit["width"]
    reset.click()
    page.mouse.move(550, 370)
    page.mouse.wheel(0, -100)
    expect(reset).not_to_have_text("100%")
    assert image.bounding_box()["width"] > fit["width"]
    page.keyboard.press("0")
    expect(reset).to_have_text("100%")
    image.dblclick()
    expect(reset).to_have_text("200%")
    page.keyboard.press("ArrowRight")
    expect(image).to_have_attribute("alt", "tiny.png")
    expect(reset).to_have_text("100%")
    preview.get_by_role("button", name="Previous image").click()
    expect(image).to_have_attribute("alt", "large.png")
    expect(image).to_have_js_property("naturalWidth", 1800)
    for key, limit, button in [("=", "800%", plus), ("-", "25%", minus)]:
        for _ in range(12):
            page.keyboard.press(key)
        expect(reset).to_have_text(limit)
        expect(button).to_be_disabled()
        page.keyboard.press("0")
        expect(button).to_be_enabled()
    cdp = page.context.new_cdp_session(page)
    cdp.send("Emulation.setTouchEmulationEnabled", {"enabled": True, "maxTouchPoints": 2})
    page.wait_for_function("matchMedia('(pointer: coarse)').matches")
    for width, height in [(195, 422), (390, 844)]:
        page.set_viewport_size({"width": width, "height": height})
        for button in preview.get_by_role("button").all():
            bounds = button.bounding_box()
            assert bounds["width"] >= 44 and bounds["height"] >= 44, (button.get_attribute("aria-label"), bounds)
            assert 0 <= bounds["x"] <= width - bounds["width"]
            assert 0 <= bounds["y"] <= height - bounds["height"]
            assert button.evaluate("""el => {
                const r = el.getBoundingClientRect();
                return el.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2));
            }""")
    for kind, span in [("touchStart", 40), ("touchMove", 80), ("touchEnd", 0)]:
        points = [{"x": 195 + dx, "y": 420, "id": i} for i, dx in enumerate((-span, span))] if span else []
        cdp.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": points})
    expect(reset).to_have_text("200%")
    reset.click()
    expect(reset).to_have_text("100%")
    page.keyboard.press("=")
    expect(reset).to_have_text("125%")
    plus.focus()
    page.keyboard.press("Tab")
    expect(preview.get_by_role("button", name="Save Image To…")).to_be_focused()
    page.keyboard.press("Escape")
    expect(preview).to_have_count(0)
    expect(thumb).to_be_focused()
    thumb.click()
    expect(reset).to_have_text("100%")
    preview.click(position={"x": 8, "y": 8})
    expect(preview).to_have_count(0)
