"""Delivery view, resource audit and read-only recovery in an isolated sidecar."""

import pytest
import test_packaged_ui_right_compact as right
from playwright.sync_api import expect
from test_packaged_ui_inline_image import PNG
from test_packaged_ui_right_compact import app as app

from ginno_runtime import artifacts

pytestmark = pytest.mark.e2e


def test_delivery_and_build_records(app, tmp_path):
    page, port, base, _ = app
    page.set_viewport_size({'width': 1280, 'height': 820})
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    sid = right.smoke._api(port, 'POST', '/api/sessions', {
        'project_slug': 'default', 'title': 'delivery', 'workspace': str(workspace),
    })['id']
    internal = 'dist/ginno-runtime/_internal/'
    icons = [f'{internal}extension_src/icons/{n}.png' for n in (16, 32, 48, 128)]
    icons.append(internal + 'docx/templates/default-docx-template/docProps/thumbnail.jpeg')
    for relative in [*icons, 'review.md', 'out/chart.png']:
        path = workspace / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        image = path.suffix != '.md'
        path.write_bytes(PNG if image else b'# review')
        artifacts.add_artifact('default', 'image' if image else 'file', path.name, str(path), sid,
                               automatic=image, turn_id='plot-turn')
        right.smoke._api(port, 'POST', '/api/files/ensure-registered', {
            'session_id': sid, 'path': str(path),
        })
    page.goto(base, wait_until='load')
    right._prefs(page, {key: 280 for key in right.ORDER}, right.ORDER)
    right._open_session(page, base, sid)
    right._click_tab(page, 'Artifacts')
    panel = page.locator('aside[data-workspace-pane="details"]')
    deliveries = panel.get_by_role('button', name='Deliveries', exact=True)
    expect(deliveries).to_have_attribute('aria-pressed', 'true')
    expect(panel.get_by_test_id('artifact-preview')).to_have_count(2)
    expect(panel.get_by_text('chart.png', exact=True)).to_be_visible()
    panel.get_by_role('button', name='All records', exact=True).click()
    panel.get_by_text('5 images', exact=True).click()
    expect(panel.locator('[data-source="build"]')).to_have_count(5)
    expect(panel.get_by_text('Bundled resource', exact=False)).to_have_count(5)
    expect(panel.get_by_text('plot-turn', exact=False).first).to_be_visible()
    assert panel.evaluate('e => e.scrollWidth <= e.clientWidth')
    deliveries.click()
    expect(panel.locator('[data-source="build"]')).to_have_count(0)
    chart = workspace / 'out/chart.png'
    chart.rename(workspace / 'moved.png')
    panel.get_by_text('chart.png', exact=True).click()
    retry = panel.get_by_role('button', name='Retry reading')
    expect(retry).to_be_visible()
    expect(panel.get_by_text(str(chart), exact=False).filter(visible=True)).to_have_count(1)
    (workspace / 'moved.png').rename(chart)
    with page.expect_response('**/api/files/*/inline*') as preview:
        retry.click()
    assert preview.value.ok
    expect(page.get_by_role('img', name='chart.png', exact=True)).to_have_js_property('naturalWidth', 1)
    expect(retry).to_have_count(0)
