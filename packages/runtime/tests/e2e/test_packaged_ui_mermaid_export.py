"""Mermaid exports use the original click for clipboard and the native desktop save UI."""

from xml.etree import ElementTree as ET

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from playwright.sync_api import expect
from test_packaged_ui_responses_images import IMAGE_SAVE_BRIDGE
from test_packaged_ui_transcript_event_rows import app as app
from test_packaged_ui_transcript_event_rows import open_session, save_messages

pytestmark = pytest.mark.e2e


def diagram(app, desktop=False):
    page, port, sid = app
    if desktop:
        page.add_init_script(IMAGE_SAVE_BRIDGE)
    save_messages(sid, [HumanMessage(content="Flow", id="diagram-turn"),
                        AIMessage(content="```mermaid\nflowchart LR\nA[申请] --> B[Review]\n```", id="diagram-result")])
    open_session(page, port, sid)
    button = page.get_by_role("button", name="Download SVG", exact=True)
    expect(button).to_be_visible(timeout=15000)
    return page, button


def check_svg(data):
    svg = ET.fromstring(data)
    assert svg.tag == "{http://www.w3.org/2000/svg}svg"
    assert "申请" in "".join(svg.itertext()) and "Review" in "".join(svg.itertext())
    assert float(svg.attrib["width"]) > 0 and float(svg.attrib["height"]) > 0


def test_desktop_save_mermaid_svg(app):
    page, button = diagram(app, desktop=True)
    button.click()
    dialog = page.get_by_role("dialog", name="Save image", exact=True)
    expect(dialog).to_be_visible()
    dialog.get_by_role("button", name="Save", exact=True).click()
    expect(dialog).to_have_count(0)
    write, = page.evaluate("window.imageSaveCalls.filter(c => c.cmd === 'image_save_write')")
    assert write["name"] == "diagram.svg"
    check_svg(bytes(write["bytes"]))


def test_browser_save_mermaid_svg(app):
    page, button = diagram(app)
    # Verify the real PNG with the browser's own isolated headless clipboard.
    page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    page.get_by_role("button", name="Copy as image", exact=True).click()
    page.wait_for_function("""async () => {
        const items = await navigator.clipboard.read();
        if (!items[0]?.types.includes('image/png')) return false;
        const png = await createImageBitmap(await items[0].getType('image/png'));
        const ok = png.width > 100 && png.height > 50;
        png.close();
        return ok;
    }""", timeout=5000)
    with page.expect_download() as download:
        button.click()
    assert download.value.suggested_filename == "diagram.svg"
    check_svg(download.value.path().read_bytes())


def test_mermaid_clipboard_gesture_and_png(app):
    page, _ = diagram(app, desktop=True)
    page.evaluate("""() => {
      window.ClipboardItem = class { constructor(items) { this.png = items['image/png']; } };
      Object.defineProperty(navigator, 'clipboard', { value: {write: async ([item]) => {
        window.inGesture = item.png instanceof Promise;
        const blob = await item.png;
        const png = await createImageBitmap(blob);
        window.png = [blob.type, png.width, png.height];
        png.close();
      }}});
    }""")
    button = page.get_by_role("button", name="Copy as image", exact=True)
    button.click()
    page.wait_for_function("window.png !== undefined", timeout=5000)
    assert page.evaluate("window.inGesture")
    kind, width, height = page.evaluate("window.png")
    assert kind == "image/png" and width > 100 and height > 50
    page.evaluate("() => { navigator.clipboard.write = async () => { throw new Error('denied'); }; }")
    downloads = []
    page.on("download", lambda _: downloads.append(True))
    button.click()
    expect(page.get_by_text("Could not copy the image", exact=False)).to_be_visible()
    assert not downloads
