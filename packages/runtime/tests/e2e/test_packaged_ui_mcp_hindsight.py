"""Switch memory independently from all other tool settings."""

import pytest
from playwright.sync_api import expect
from test_packaged_ui_transcript_event_rows import app, open_session  # noqa: F401

pytestmark = pytest.mark.e2e


def test_switch_memory(app):  # noqa: F811
    page, port, sid = app
    open_session(page, port, sid)
    url = f"http://127.0.0.1:{port}/api/sessions/{sid}"
    # The popover loads the context ledger and skills before enabling memory controls.
    with (
        page.expect_response(f"{url}/context_breakdown") as ledger,
        page.expect_response(f"http://127.0.0.1:{port}/api/skills") as skills,
    ):
        page.get_by_title("Context Manager", exact=True).click(timeout=20000)
    assert ledger.value.ok and skills.value.ok
    select = page.get_by_role("combobox", name="Session memory")
    expect(select).to_be_enabled()
    expect(select).to_have_value("native")
    patches = []
    for mode in ("hindsight", "off", "native"):
        with page.expect_response(lambda r: r.request.method == "PATCH" and r.url == url) as event:
            select.select_option(mode)
        assert event.value.ok
        patches.append(event.value.request.post_data_json)
        expect(select).to_be_enabled()
        expect(select).to_have_value(mode)
        assert page.request.get(url).json()["memory_mode"] == mode
    assert patches == [{"memory_mode": value} for value in ("hindsight", "off", "native")]
