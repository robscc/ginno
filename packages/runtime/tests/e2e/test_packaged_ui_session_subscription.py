"""Packaged session relationship manager with isolated, synthetic session indexes."""

from __future__ import annotations

import json
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright
from test_packaged_ui_tasks_overview import _api, _free_port, _require_runtime, _spawn, _stop, _wait_health
from test_packaged_ui_transcript_event_rows import open_session

pytestmark = pytest.mark.e2e

CHIP_TITLE = 'Session relationships'
SEARCH_LABEL = 'Search sessions to subscribe… (by title)'
CANCEL_TITLE = 'Unsubscribe'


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
    expect(panel.get_by_text('No linked sessions.')).to_be_visible()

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
    row = panel.locator('section').filter(has_text='Release build check')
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
    page.once("dialog", lambda dialog: dialog.accept())
    with page.expect_response('**/api/sessions/*/relations/*/watching') as cancelled:
        row.get_by_role('button', name=CANCEL_TITLE, exact=True).click()
    assert cancelled.value.request.method == 'DELETE'
    expect(panel.get_by_role('status')).to_have_text('Completed · Unsubscribe')
    expect(panel.get_by_text('No linked sessions.')).to_be_visible()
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


def _seed_links(port, tmp):
    me = _create(port, tmp, 'Coordinator')
    peer = _create(port, tmp, 'Same name')
    other = _create(port, tmp, 'Same name')
    index = tmp / 'projects' / 'default' / 'sessions' / '_index.json'
    rows = json.loads(index.read_text())
    by_id = {m['id']: m for m in rows}
    for source, target in [(me, peer), (peer, me), (other, me)]:
        by_id[source].setdefault('linked_auto', []).append({'id': target, 'rel': 'assigned'})
        by_id[target].setdefault('in_links', []).append({'id': source, 'rel': 'assigned-by'})
    by_id[me]['linked_auto'].append({'id': 'gone-peer', 'rel': 'assigned'})
    by_id[me]['subscribers'] = [{'session_id': peer, 'want': 'digest'}]
    by_id[peer]['subscribers'] = [{'session_id': me, 'want': w} for w in ('digest', 'terminal')]
    index.write_text(json.dumps(rows))
    return me, peer, other


def _writes(page):
    writes = []

    def record(request):
        path = urlsplit(request.url).path
        if path.startswith('/api/sessions/') and (
            request.method == 'DELETE' or path.endswith(('/stop', '/subscriptions', '/bulk'))
        ):
            writes.append((request.method, path))

    page.on('request', record)
    return writes


def test_directed_links_retry_reload_and_cleanup(subscription_app):
    page, port, tmp = subscription_app
    me, peer, other = _seed_links(port, tmp)
    writes = _writes(page)
    panel = _dialog(page)
    row = panel.locator(f'section[data-session-id="{peer}"]')
    sibling = panel.locator(f'section[data-session-id="{other}"]')
    chip = _chip(page, CHIP_TITLE)
    base = f'/api/sessions/{me}/relations'
    page.add_init_script("localStorage.setItem('ginno-theme', 'light')")
    open_session(page, port, me)
    chip.press('Enter')
    expect(panel.locator('section').filter(has_text='Same name')).to_have_count(2)
    expect(row).to_have_count(1)
    expect(row).to_contain_text('Progress updates + Once when the task ends')
    expect(panel).to_contain_text('Linked 3 · Subscribed 1')
    expect(chip).to_have_text('1')
    assert page.evaluate('document.documentElement.classList.contains("light")')
    actions = {
        'watching': 'Unsubscribe', 'watching_me': 'Stop sending updates',
        'assigned': 'Unlink my assignment', 'assigned_me': 'Unlink their assignment',
    }
    for label in actions.values():
        expect(row.get_by_role('button', name=label, exact=True)).to_be_visible()
    page.set_viewport_size({'width': 360, 'height': 640})
    assert panel.evaluate('el => el.scrollWidth <= el.clientWidth && el.getBoundingClientRect().left >= 0')
    cancel = row.get_by_role('button', name='Unsubscribe', exact=True)
    page.once('dialog', lambda d: d.dismiss())
    cancel.click()
    assert writes == []
    # Keep the first request pending while attempting a second click.
    held = []
    path = f'{base}/{peer}/watching'
    page.route('**' + path, lambda route: held.append(route), times=1)
    page.on('dialog', lambda d: d.accept())
    with page.expect_request('**' + path):
        cancel.click()
    expect(cancel).to_be_disabled()
    cancel.evaluate('button => button.click()')
    held[0].fulfill(status=409, json={'detail': {'error': 'index_changed'}})
    expect(panel.get_by_role('alert')).to_contain_text('index_changed')
    expect(cancel).to_be_enabled()
    expected = [('DELETE', path)]
    assert writes == expected
    remaining = set(actions)
    for key, label in actions.items():
        path = f'{base}/{peer}/{key}'
        with page.expect_response('**' + path) as response:
            row.get_by_role('button', name=label, exact=True).click()
        assert response.value.status == 200
        expected.append(('DELETE', path))
        remaining.remove(key)
        expect(panel.get_by_role('status')).to_have_text('Completed · ' + label)
        expect(panel).to_contain_text(f'Linked {3 if remaining else 2} · Subscribed 0')
        expect(chip).to_have_text('')
        report = _api(port, 'GET', f'/api/sessions/{me}/linked')['relations']
        current = {r['id']: r for r in report}
        assert set(current.get(peer, {}).get('actions', [])) == remaining
        assert current[other]['actions'] == ['assigned_me']
        assert writes == expected
        if key == 'watching':
            page.keyboard.press('Escape')
            expect(chip).to_be_focused()
            page.set_viewport_size({'width': 1200, 'height': 800})
            open_session(page, port, me)
            chip.click()
            expect(panel).to_contain_text('Linked 3 · Subscribed 0')
        for direction, name in actions.items():
            expect(row.get_by_role('button', name=name, exact=True)).to_have_count(int(direction in remaining))
    expect(row).to_have_count(0)
    panel.get_by_role('button', name='Clear missing link').click()
    expect(panel).to_contain_text('Linked 1 · Subscribed 0')
    expect(sibling).to_contain_text('Same name')
    assert writes == [*expected, ('DELETE', f'{base}/gone-peer/orphan')]
    assert [r['id'] for r in _api(port, 'GET', f'/api/sessions/{me}/linked')['relations']] == [other]
    sibling.get_by_role('button', name='Same name').click()
    expect(panel).not_to_be_visible()
    chip.click()
    expect(panel.locator(f'section[data-session-id="{me}"]')).to_have_count(1)


def test_unverified_missing_and_stop_are_separate(subscription_app):
    page, port, tmp = subscription_app
    me, peer, other = _seed_links(port, tmp)
    writes = _writes(page)

    def project(route):
        response = route.fetch()
        report = response.json()
        for row in report['relations']:
            if row['id'] == peer:
                row['live_status'] = 'working'
            elif row['id'] == other:
                row.update(live_status='unknown', actions=['orphan'])
            else:
                row.update(state='unavailable', actions=[])
        route.fulfill(response=response, json=report)

    page.route(f'**/api/sessions/{me}/linked', project)
    open_session(page, port, me)
    _chip(page, CHIP_TITLE).click()
    panel = _dialog(page)
    expect(panel).to_contain_text('Unable to verify')
    expect(panel.get_by_role('button', name='Clear missing link')).to_have_count(0)
    stop = panel.get_by_role('button', name='Stop task')
    page.once('dialog', lambda d: d.dismiss())
    stop.click()
    assert writes == []
    page.once('dialog', lambda d: d.accept())
    stop.click()
    expect(panel.get_by_role('status')).to_have_text('Completed · Stop task')
    assert writes == [('POST', f'/api/sessions/{peer}/stop')]
    expect(panel).to_contain_text('Linked 3 · Subscribed 1')


def test_chinese_dark_stale_watch(subscription_app):
    page, port, tmp = subscription_app
    me = _create(port, tmp, '测试会话')
    target = _create(port, tmp, '已结束订阅')
    index = tmp / 'projects' / 'default' / 'sessions' / '_index.json'
    rows = json.loads(index.read_text())
    next(m for m in rows if m['id'] == me)['linked_auto'] = [{'id': target, 'rel': 'watching'}]
    index.write_text(json.dumps(rows))
    settings = _api(port, 'GET', '/api/settings')
    settings['language'] = 'zh-CN'
    _api(port, 'PUT', '/api/settings', settings)
    page.add_init_script("localStorage.setItem('ginno-theme', 'dark')")
    open_session(page, port, me)
    _chip(page, '会话关联管理').click()
    panel = page.get_by_role('dialog', name='会话关联管理')
    expect(panel).to_contain_text('关联 1 · 我订阅的 0')
    expect(panel).to_contain_text('订阅已失效')
    assert not page.evaluate('document.documentElement.classList.contains("light")')
    writes = _writes(page)
    page.once('dialog', lambda d: d.accept())
    with page.expect_response(f'**/relations/{target}/watching?stale_only=true') as response:
        panel.get_by_role('button', name='清理订阅记录').click()
    assert response.value.status == 200
    expect(panel).to_contain_text('关联 0 · 我订阅的 0')
    assert writes == [('DELETE', f'/api/sessions/{me}/relations/{target}/watching')]


def test_stop_own_updates_to_readonly_channel(subscription_app):
    page, port, tmp = subscription_app
    me = _create(port, tmp, 'Desktop')
    peer = _create(port, tmp, 'Channel')
    index = tmp / 'projects' / 'default' / 'sessions' / '_index.json'
    rows = json.loads(index.read_text())
    by_id = {m['id']: m for m in rows}
    by_id[peer].update(type='channel', channel='wecom')
    by_id[me]['subscribers'] = [{'session_id': peer, 'want': 'digest'}]
    index.write_text(json.dumps(rows))
    writes = _writes(page)
    open_session(page, port, me)
    _chip(page, CHIP_TITLE).click()
    panel = _dialog(page)
    row = panel.locator(f'section[data-session-id="{peer}"]')
    expect(row).to_contain_text('Read only')
    expect(row.get_by_role('button', name='Subscribe', exact=True)).to_have_count(0)
    page.once('dialog', lambda d: d.accept())
    row.get_by_role('button', name='Stop sending updates').click()
    expect(panel).to_contain_text('Linked 0 · Subscribed 0')
    assert writes == [('DELETE', f'/api/sessions/{me}/relations/{peer}/watching_me')]
    assert _api(port, 'GET', f'/api/sessions/{me}/linked')['relations'] == []
