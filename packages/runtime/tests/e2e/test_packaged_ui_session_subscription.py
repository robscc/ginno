"""Session subscriptions from the top-bar chip in the packaged UI.

Covers the 2026-12-04 redesign (docs/design/linked-session-subscription.md):
the chip is a pure subscription panel — search, confirm the delivery mode,
subscribe, then cancel from the row — and the REST state follows the UI.
"""

from __future__ import annotations

import json

import pytest
from playwright.sync_api import expect, sync_playwright
from test_packaged_ui_tasks_overview import _api, _free_port, _require_runtime, _spawn, _stop, _wait_health
from test_packaged_ui_transcript_event_rows import open_session

pytestmark = pytest.mark.e2e

CHIP_TITLE = 'Session subscriptions'
SEARCH_LABEL = 'Search sessions to subscribe… (by title)'
CANCEL_TITLE = 'Cancel subscription — stops replies only; assignments stay'


@pytest.fixture
def subscription_app(tmp_path, monkeypatch):
    _require_runtime()
    port = _free_port()
    desktop_home = tmp_path / 'desktop-home'
    desktop_home.mkdir()
    with monkeypatch.context() as child_env:
        child_env.setenv('HOME', str(desktop_home))
        proc, log = _spawn(tmp_path, port)
    try:
        _wait_health(port)
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page(viewport={'width': 1400, 'height': 960})
            page.add_init_script("localStorage.setItem('ginno.language', 'en')")
            yield page, port, tmp_path
            browser.close()
    finally:
        _stop(proc, log)


def _create(port: int, tmp_path, title: str) -> str:
    ws = tmp_path / 'ws'
    ws.mkdir(exist_ok=True)
    return _api(port, 'POST', '/api/sessions', {
        'project_slug': 'default', 'workspace': str(ws), 'title': title,
    })['id']


def _members(port: int, sid: str) -> list[dict]:
    return _api(port, 'GET', f'/api/sessions/{sid}/linked')['members']


def _chip(page, name: str):
    return page.get_by_role('button', name=name, exact=True)


def _dialog(page):
    return page.get_by_role('dialog', name=CHIP_TITLE)


def test_subscribe_from_search_confirm_cancel_and_row_cancel(subscription_app):
    page, port, tmp = subscription_app
    me = _create(port, tmp, 'Release coordination')
    target = _create(port, tmp, 'Release build check')
    open_session(page, port, me)

    # 空态:徽标无计数,面板说明「订阅的会话会出现在这里」。
    _chip(page, CHIP_TITLE).click()
    panel = _dialog(page)
    expect(panel.get_by_text('Sessions you subscribe to show up here')).to_be_visible()

    # 搜索 → 选中结果 → 确认区(普通会话只有「Progress updates」)。
    search = panel.get_by_role('textbox', name=SEARCH_LABEL)
    search.fill('Release build')
    result = panel.get_by_role('button', name='Release build check main · ' + target[:8])
    expect(result).to_be_enabled()
    result.click()
    expect(panel.get_by_text('Replies arrive in this conversation and may wake it when idle.')).to_be_visible()
    expect(panel.get_by_role('radio')).to_have_count(0)
    # 取消确认:回到结果列表,不登记。
    panel.get_by_role('button', name='Cancel', exact=True).click()
    expect(panel.get_by_role('button', name='Confirm', exact=True)).to_have_count(0)
    assert _members(port, me) == []

    panel.get_by_role('button', name='Release build check main · ' + target[:8]).click()
    with page.expect_response('**/api/sessions/*/subscriptions') as subscribed:
        panel.get_by_role('button', name='Confirm', exact=True).click()
    assert subscribed.value.request.method == 'POST'
    assert subscribed.value.status == 200

    # 行立即出现并显示回传方式;徽标 = 已订阅数 1。
    row = panel.locator('div.group').filter(has_text='Release build check')
    expect(row).to_contain_text('Progress updates')
    expect(row).to_contain_text('idle')
    expect(panel.get_by_role('status')).to_have_text('Subscribed to "Release build check"')
    members = _members(port, me)
    assert [m['id'] for m in members] == [target]
    assert [s['want'] for s in members[0]['subscriptions']] == ['digest']
    # 目标视角:谁在订阅我
    assert [m['id'] for m in _api(port, 'GET', f'/api/sessions/{target}/linked')['incoming']] == [me]

    # 已订阅的目标不再出现在搜索结果里(memberIds 过滤)。
    search.fill('Release build')
    expect(panel.get_by_text('No matching sessions')).to_be_visible()

    # 行内取消订阅:登记与订阅方戳一起消失 → 面板回到空态。
    row.hover()
    with page.expect_response('**/api/sessions/*/subscriptions/*') as cancelled:
        row.get_by_role('button', name=CANCEL_TITLE, exact=True).click()
    assert cancelled.value.request.method == 'DELETE'
    expect(panel.get_by_role('status')).to_have_text('Unsubscribed from "Release build check"')
    expect(panel.get_by_text('Sessions you subscribe to show up here')).to_be_visible()
    assert _members(port, me) == []
    assert _api(port, 'GET', f'/api/sessions/{target}/linked')['incoming'] == []


def test_settled_task_shows_existing_result_instead_of_subscribing(subscription_app):
    page, port, tmp = subscription_app
    me = _create(port, tmp, 'Release coordination')
    # 目标 = 已结束的子代理:终态回传不登记,直接带回已有结果。
    target = _create(port, tmp, 'Finished build')
    index = tmp / 'projects' / 'default' / 'sessions' / '_index.json'
    rows = json.loads(index.read_text(encoding='utf-8'))
    for row in rows:
        if row.get('id') == target:
            row['type'] = 'subagent'
            row['subagent'] = {'status': 'done', 'goal': 'g', 'result_summary': 'All 42 checks passed.'}
    index.write_text(json.dumps(rows), encoding='utf-8')
    open_session(page, port, me)

    _chip(page, CHIP_TITLE).click()
    panel = _dialog(page)
    panel.get_by_role('textbox', name=SEARCH_LABEL).fill('Finished build')
    panel.get_by_role('button', name='Finished build subagent · ' + target[:8]).click()
    # 任务类:两种回传方式都可选,默认进度。
    radios = panel.get_by_role('radio')
    expect(radios).to_have_count(2)
    expect(radios.nth(0)).to_be_checked()
    expect(radios.nth(0)).to_have_accessible_name('Progress updates Get an excerpt here whenever it reports progress or fails.')
    expect(radios.nth(1)).to_have_accessible_name('Once when the task ends One message when it finishes, fails or stops; the subscription then ends.')
    radios.nth(1).check()
    with page.expect_response('**/api/sessions/*/subscriptions') as subscribed:
        panel.get_by_role('button', name='Confirm', exact=True).click()
    assert subscribed.value.status == 200
    expect(panel.get_by_role('status')).to_contain_text('"Finished build" already finished: All 42 checks passed.')
    assert _members(port, me) == []  # 不登记
