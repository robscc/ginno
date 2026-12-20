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
# 面板用行内二次确认（Tauri WKWebView 里 window.confirm 恒返回 false，不能依赖原生框）。
CONFIRM = 'Confirm: '
STOP_CONFIRM = 'Confirm stop'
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
    page.on("dialog", lambda dialog: dialog.dismiss())
    with page.expect_response('**/api/sessions/*/relations/*/watching') as cancelled:
        row.get_by_role('button', name=CANCEL_TITLE, exact=True).click()
        row.get_by_role('button', name=CONFIRM + CANCEL_TITLE, exact=True).click()
    assert cancelled.value.request.method == 'DELETE'
    expect(panel.get_by_role('status')).to_contain_text('Completed · Unsubscribe')
    expect(panel.get_by_role('status').get_by_role('button', name='Undo', exact=True)).to_be_visible()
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
    # 第一次点只展开行内确认；点「取消」不登记。全程不出现原生 confirm。
    page.on('dialog', lambda d: d.dismiss())
    cancel.click()
    confirm = row.get_by_role('button', name=CONFIRM + 'Unsubscribe', exact=True)
    expect(confirm).to_be_visible()
    row.get_by_role('button', name='Cancel', exact=True).click()
    expect(confirm).to_have_count(0)
    assert writes == []
    # Keep the first request pending while attempting a second click.
    held = []
    path = f'{base}/{peer}/watching'
    page.route('**' + path, lambda route: held.append(route), times=1)
    cancel.click()
    with page.expect_request('**' + path):
        confirm.click()
    expect(confirm).to_have_count(0)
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
            row.get_by_role('button', name=CONFIRM + label, exact=True).click()
        assert response.value.status == 200
        expected.append(('DELETE', path))
        remaining.remove(key)
        expect(panel.get_by_role('status')).to_contain_text('Completed · ' + label)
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
    panel.get_by_role('button', name=CONFIRM + 'Clear missing link', exact=True).click()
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
    stop = panel.get_by_role('button', name='Stop task', exact=True)
    page.on('dialog', lambda d: d.dismiss())
    stop.click()
    # 行内确认：Esc 先取消确认，面板不关、不发请求。
    page.keyboard.press('Escape')
    expect(panel).to_be_visible()
    expect(panel.get_by_role('button', name=STOP_CONFIRM, exact=True)).to_have_count(0)
    assert writes == []
    stop.click()
    panel.get_by_role('button', name=STOP_CONFIRM, exact=True).click()
    # stopped:true 只是受理：对方并无运行中的任务（mode=idle），面板不得报「已完成 · 停止任务」。
    expect(panel.get_by_role('status')).to_contain_text('Stop request sent to "Same name"')
    expect(panel.get_by_role('status')).not_to_contain_text('Completed · Stop task')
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
    page.on('dialog', lambda d: d.dismiss())
    with page.expect_response(f'**/relations/{target}/watching?stale_only=true') as response:
        panel.get_by_role('button', name='清理订阅记录').click()
        panel.get_by_role('button', name='确认清理订阅记录', exact=True).click()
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
    page.on('dialog', lambda d: d.dismiss())
    row.get_by_role('button', name='Stop sending updates').click()
    row.get_by_role('button', name=CONFIRM + 'Stop sending updates', exact=True).click()
    expect(panel).to_contain_text('Linked 0 · Subscribed 0')
    assert writes == [('DELETE', f'/api/sessions/{me}/relations/{peer}/watching_me')]
    assert _api(port, 'GET', f'/api/sessions/{me}/linked')['relations'] == []


def test_stale_worker_is_not_missing_and_unsubscribe_can_be_undone(subscription_app):
    """live_status=stale（执行器失联）不是「已丢失」；取消订阅可撤销。"""
    page, port, tmp = subscription_app
    me = _create(port, tmp, 'Coordinator')
    target = _create(port, tmp, 'Lost worker')
    _api(port, 'POST', f'/api/sessions/{me}/subscriptions', {'target': target, 'want': 'digest'})
    writes = _writes(page)

    def project(route):
        response = route.fetch()
        report = response.json()
        for row in report['relations']:
            if row['id'] == target:
                row['live_status'] = 'stale'
        route.fulfill(response=response, json=report)

    page.route(f'**/api/sessions/{me}/linked', project)
    open_session(page, port, me)
    _chip(page, CHIP_TITLE).click()
    panel = _dialog(page)
    row = panel.locator(f'section[data-session-id="{target}"]')
    expect(row.get_by_text('lost contact')).to_be_visible()
    expect(row.get_by_text('missing', exact=True)).to_have_count(0)
    expect(row).to_contain_text("Registered as running, but its worker exited")
    # 失联的订阅对象仍可停止任务（执行器已退出，需要收尾）。
    expect(row.get_by_role('button', name='Stop task', exact=True)).to_be_visible()
    page.set_viewport_size({'width': 390, 'height': 780})
    assert panel.evaluate('el => el.scrollWidth <= el.clientWidth && el.getBoundingClientRect().left >= 0')

    page.on('dialog', lambda d: d.dismiss())
    row.get_by_role('button', name=CANCEL_TITLE, exact=True).click()
    with page.expect_response(f'**/relations/{target}/watching') as response:
        row.get_by_role('button', name=CONFIRM + CANCEL_TITLE, exact=True).click()
    assert response.value.status == 200
    status = panel.get_by_role('status')
    expect(status).to_contain_text('Completed · Unsubscribe')
    expect(status.get_by_role('button', name='Undo', exact=True)).to_be_visible()
    assert _members(port, me) == []
    with page.expect_response('**/api/sessions/*/subscriptions') as restored:
        status.get_by_role('button', name='Undo', exact=True).click()
    assert restored.value.request.method == 'POST'
    expect(panel.get_by_role('status')).to_have_text('Subscription to "Lost worker" restored')
    members = _members(port, me)
    assert [m['id'] for m in members] == [target]
    assert [s['want'] for s in members[0]['subscriptions']] == ['digest']
    assert writes == [('DELETE', f'/api/sessions/{me}/relations/{target}/watching'), ('POST', f'/api/sessions/{me}/subscriptions')]


@pytest.mark.parametrize('viewport', [(640, 450), (390, 780)], ids=['200pct-zoom', '390-narrow'])
def test_compact_panel_fits_viewport(subscription_app, viewport):
    """1280×900 放大 200% ≈ 640×450 CSS px；390 窄屏同理。面板不横向溢出，
    摘要、关系行操作、底部搜索都在面板内，操作按钮保留可点高度。"""
    page, port, tmp = subscription_app
    me, peer, other = _seed_links(port, tmp)
    open_session(page, port, me)
    _chip(page, CHIP_TITLE).click()
    panel = _dialog(page)
    expect(panel.locator('section').filter(has_text='Same name')).to_have_count(2)
    page.set_viewport_size({'width': viewport[0], 'height': viewport[1]})
    w, h = viewport
    rects_js = (
        "els => [...els].map((e) => e.getBoundingClientRect())"
        ".filter((r) => r.height > 0).map((r) => ({x: r.x, y: r.y, width: r.width, height: r.height}))"
    )

    def measure():
        box = panel.bounding_box()
        rects = panel.evaluate_all(rects_js, 'button, input, h2')
        return {
            'box': box,
            'overflow': panel.evaluate('e => e.scrollWidth - e.clientWidth'),
            'minH': min(r['height'] for r in rects),
            'inside': all(
                box['x'] - 0.5 <= r['x'] and r['x'] + r['width'] <= box['x'] + box['width'] + 0.5
                for r in rects
            ),
            'inViewport': (
                box['x'] >= 0 and box['y'] >= 0
                and box['x'] + box['width'] <= w and box['y'] + box['height'] <= h
            ),
        }

    m = measure()
    assert m['overflow'] <= 1, m
    assert m['minH'] >= 32, m  # min-h-8：放大/窄屏下仍可点
    assert m['inside'] and m['inViewport'], m
    expect(panel.get_by_role('textbox', name=SEARCH_LABEL)).to_be_visible()

    row = panel.locator(f'section[data-session-id="{peer}"]')
    row.get_by_role('button', name=CANCEL_TITLE, exact=True).click()
    confirm = row.get_by_role('button', name=CONFIRM + CANCEL_TITLE, exact=True)
    expect(confirm).to_be_visible()
    # 焦点落在行内确认的「取消」上（破坏性操作不默认聚焦确认）。
    expect(row.get_by_role('button', name='Cancel', exact=True)).to_be_focused()
    m = measure()
    assert m['overflow'] <= 1 and m['inside'], m
    # Esc 先取消行内确认，面板保持打开；再按 Esc 才关面板，焦点回到入口按钮。
    page.keyboard.press('Escape')
    expect(confirm).to_have_count(0)
    expect(panel).to_be_visible()
    page.keyboard.press('Escape')
    expect(panel).not_to_be_visible()
    expect(_chip(page, CHIP_TITLE)).to_be_focused()
