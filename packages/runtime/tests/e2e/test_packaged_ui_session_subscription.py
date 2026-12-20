"""Packaged session relationship manager: real sidecar, real Chromium, no faked API.

覆盖（全部走真实 /api/sessions/* 响应，不用 page.route 伪造业务体）：
打开面板、已有关系、搜索订阅、digest/terminal 选择、取消订阅与撤销、停止回传、
四方向解除派活、失效记录清理、只读渠道原因、真实运行任务的停止、真实 digest /
终态回传、执行器失联（stale）、中英文 × 深浅色 × 窄屏 × 键盘。

运行中的任务由 GINNO_FAKE_LLM 剧本驱动（bash 等触发文件），不接真实模型。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright
import _isolated_sidecar as iso
from test_packaged_ui_tasks_overview import (
    _api,
    _free_port,
    _require_runtime,
    _spawn,
    _spawn_isolated,
    _stop,
    _wait_health,
)
from test_packaged_ui_transcript_event_rows import open_session

pytestmark = pytest.mark.e2e

CHIP_TITLE = 'Session relationships'
# 面板用行内二次确认（Tauri WKWebView 里 window.confirm 恒返回 false，不能依赖原生框）。
CONFIRM = 'Confirm: '
STOP_CONFIRM = 'Confirm stop'
SEARCH_LABEL = 'Search sessions to subscribe… (by title)'
CANCEL_TITLE = 'Unsubscribe'
# 回合剧本的触发词（模型请求里的用户文本含它才消费对应条目）。
NEEDLE = 'REL-WORK'
LOOP_NEEDLE = 'LOOP-WORK'


def _trigger(tmp_path) -> 'Path':
    """回合剧本里 bash 等待的放行文件。必须放在 GINNO_HOME **之外**：home 内的路径
    属于受保护区域，工具会拒绝访问（夹具 home = tmp_path）。"""
    return tmp_path.parent / f'{tmp_path.name}.release-task'


def _fake_scripts(trigger) -> list[dict]:
    """剧本（按请求里的触发词路由）：
    - REL-WORK：bash 阻塞等放行文件 → 收尾文本（digest / 失联 / 索引丢失用例）；
    - LOOP-WORK：一串短步骤（每步 sleep 3s），「停止任务」在两步之间生效；
    - ginno_worker_result：被回传唤醒的订阅会话只回一句。"""
    wait = f'while [ ! -f {trigger} ]; do sleep 0.1; done; echo released'
    return [
        {'when': NEEDLE, 'content': '', 'tool_calls': [{'name': 'bash', 'args': {'command': wait, 'timeout': 120}}]},
        {'when': NEEDLE, 'content': 'All 42 checks passed.', 'tool_calls': []},
        *[
            {'when': LOOP_NEEDLE, 'content': '', 'tool_calls': [
                {'name': 'bash', 'args': {'command': f'sleep 3; echo step {i}', 'timeout': 30}}]}
            for i in range(12)
        ],
        {'when': LOOP_NEEDLE, 'content': 'Loop finished.', 'tool_calls': []},
        {'when': 'ginno_worker_result', 'content': 'Noted, thanks.', 'tool_calls': []},
    ]


@pytest.fixture
def subscription_app(tmp_path, monkeypatch):
    _require_runtime()
    port = _free_port()
    desktop_home = tmp_path / 'desktop-home'
    desktop_home.mkdir()
    scripts = tmp_path / 'fake-scripts.json'
    scripts.write_text(json.dumps(_fake_scripts(_trigger(tmp_path))), encoding='utf-8')
    monkeypatch.setenv('GINNO_FAKE_LLM_SCRIPTS', str(scripts))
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


def _edit_index(tmp_path, edit) -> None:
    """直接改会话索引（夹具数据）。写前断言测试进程与 sidecar 看的是同一个
    GINNO_HOME，绝不碰真实 ~/.ginno。"""
    from ginno_runtime import paths

    assert paths.home() == tmp_path.resolve(), (paths.home(), tmp_path)
    index = tmp_path / 'projects' / 'default' / 'sessions' / '_index.json'
    rows = json.loads(index.read_text(encoding='utf-8'))
    edit(rows)
    index.write_text(json.dumps(rows), encoding='utf-8')


def _index_row(tmp_path, sid) -> dict:
    index = tmp_path / 'projects' / 'default' / 'sessions' / '_index.json'
    return next(m for m in json.loads(index.read_text(encoding='utf-8')) if m.get('id') == sid)


def _start_turn(port: int, sid: str, message: str = NEEDLE):
    """后台线程里经 WS 发起一个真实回合；返回 (事件列表, 结束 Event)。"""
    events: list[dict] = []
    done = threading.Event()

    def run():
        async def main():
            import websockets

            async with websockets.connect(f'ws://127.0.0.1:{port}/api/ws/sessions/{sid}', max_size=None) as ws:
                await ws.send(json.dumps({'type': 'invoke', 'message': message, 'turn_id': f't-{time.time_ns()}'}))
                deadline = time.monotonic() + 150
                while True:
                    raw = await asyncio.wait_for(ws.recv(), timeout=max(1.0, deadline - time.monotonic()))
                    event = json.loads(raw)
                    events.append(event)
                    # 协作停止后流以 turn.stopped 收口（不再有 message.end）。
                    if event.get('event') in ('message.end', 'turn.stopped', 'error'):
                        return

        try:
            asyncio.run(main())
        except Exception as exc:  # noqa: BLE001 — 断言放在 with 退出处
            events.append({'event': 'client_error', 'error': repr(exc)})
        finally:
            done.set()

    threading.Thread(target=run, daemon=True).start()
    return events, done


@contextlib.contextmanager
def _turn(port: int, sid: str, message: str = NEEDLE):
    """跑一个真实回合；退出 with 时等它正常结束（客户端连接失败即失败）。"""
    events, done = _start_turn(port, sid, message)
    yield events
    assert done.wait(160), events[-3:]
    assert not any(e.get('event') == 'client_error' for e in events), events[-3:]


def _relation(port: int, me: str, peer: str) -> dict | None:
    return next((r for r in _api(port, 'GET', f'/api/sessions/{me}/linked')['relations'] if r['id'] == peer), None)


def _live(port: int, me: str, peer: str):
    row = _relation(port, me, peer)
    return None if row is None else row['live_status']


def _wait_for(predicate, timeout: float = 30.0, what: str = 'condition'):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(0.25)
    raise AssertionError(f'{what} not reached within {timeout}s; last={last!r}')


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
    def settle(rows):
        for row in rows:
            if row.get('id') == target:
                row['type'] = 'subagent'
                row['subagent'] = {'status': 'done', 'goal': 'g', 'result_summary': 'All 42 checks passed.'}
    _edit_index(tmp, settle)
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
    def seed(rows):
        by_id = {m['id']: m for m in rows}
        for source, target in [(me, peer), (peer, me), (other, me)]:
            by_id[source].setdefault('linked_auto', []).append({'id': target, 'rel': 'assigned'})
            by_id[target].setdefault('in_links', []).append({'id': source, 'rel': 'assigned-by'})
        by_id[me]['linked_auto'].append({'id': 'gone-peer', 'rel': 'assigned'})
        by_id[me]['subscribers'] = [{'session_id': peer, 'want': 'digest'}]
        by_id[peer]['subscribers'] = [{'session_id': me, 'want': w} for w in ('digest', 'terminal')]
    _edit_index(tmp, seed)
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
    # 只延迟、不伪造：扣住第一个 DELETE，确认期间按钮禁用（重复点击不再发请求），
    # 放行后由真实 sidecar 处理并返回真实结果。
    held = []
    path = f'{base}/{peer}/watching'
    page.route('**' + path, lambda route: held.append(route), times=1)
    cancel.click()
    with page.expect_request('**' + path):
        confirm.click()
    expect(confirm).to_have_count(0)
    expect(cancel).to_be_disabled()
    cancel.evaluate('button => button.click()')
    _wait_for(lambda: held, what='held DELETE')
    with page.expect_response('**' + path) as response:
        held[0].continue_()
    assert response.value.status == 200
    expected = [('DELETE', path)]
    assert writes == expected
    remaining = set(actions) - {'watching'}
    expect(panel.get_by_role('status')).to_contain_text('Completed · Unsubscribe')
    expect(panel).to_contain_text('Linked 3 · Subscribed 0')
    expect(chip).to_have_text('')
    page.keyboard.press('Escape')
    expect(chip).to_be_focused()
    page.set_viewport_size({'width': 1200, 'height': 800})
    open_session(page, port, me)
    chip.click()
    expect(panel).to_contain_text('Linked 3 · Subscribed 0')
    for key, label in actions.items():
        if key == 'watching':
            continue
        path = f'{base}/{peer}/{key}'
        with page.expect_response('**' + path) as response:
            row.get_by_role('button', name=label, exact=True).click()
            row.get_by_role('button', name=CONFIRM + label, exact=True).click()
        assert response.value.status == 200
        expected.append(('DELETE', path))
        remaining.remove(key)
        expect(panel.get_by_role('status')).to_contain_text('Completed · ' + label)
        expect(panel).to_contain_text(f'Linked {3 if remaining else 2} · Subscribed 0')
        report = _api(port, 'GET', f'/api/sessions/{me}/linked')['relations']
        current = {r['id']: r for r in report}
        assert set(current.get(peer, {}).get('actions', [])) == remaining
        assert current[other]['actions'] == ['assigned_me']
        assert writes == expected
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


def test_chinese_dark_stale_watch(subscription_app):
    page, port, tmp = subscription_app
    me = _create(port, tmp, '测试会话')
    target = _create(port, tmp, '已结束订阅')
    _edit_index(tmp, lambda rows: next(m for m in rows if m['id'] == me).update(
        linked_auto=[{'id': target, 'rel': 'watching'}]))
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
    def channel(rows):
        by_id = {m['id']: m for m in rows}
        by_id[peer].update(type='channel', channel='wecom')
        by_id[me]['subscribers'] = [{'session_id': peer, 'want': 'digest'}]
    _edit_index(tmp, channel)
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


def test_expired_subscription_clear_refused_after_renewal(subscription_app):
    """只剩订阅方戳、对方没有登记 = 失效订阅。清理确认开着时对方被重新订阅 →
    服务端真实 409 subscription_changed，面板报错并刷新成有效订阅。"""
    page, port, tmp = subscription_app
    me = _create(port, tmp, 'Coordinator')
    target = _create(port, tmp, 'Nightly build')
    _edit_index(tmp, lambda rows: next(m for m in rows if m['id'] == me).update(
        linked_auto=[{'id': target, 'rel': 'watching'}]))
    row0 = _api(port, 'GET', f'/api/sessions/{me}/linked')['relations'][0]
    assert row0['stale_watch'] is True and row0['watching'] is False and row0['actions'] == ['watching']

    open_session(page, port, me)
    _chip(page, CHIP_TITLE).click()
    panel = _dialog(page)
    row = panel.locator(f'section[data-session-id="{target}"]')
    expect(row).to_contain_text('Expired subscription')
    clear = row.get_by_role('button', name='Clear expired subscription', exact=True)
    expect(row.get_by_role('button', name='Unsubscribe', exact=True)).to_have_count(0)
    page.on('dialog', lambda d: d.dismiss())
    clear.click()
    expect(row.get_by_role('button', name=CONFIRM + 'Clear expired subscription', exact=True)).to_be_visible()
    # 另一入口重新订阅（真实请求）；确认条还开着。
    renewed = _api(port, 'POST', f'/api/sessions/{me}/subscriptions', {'target': target, 'want': 'digest'})
    assert renewed['watched'] is True
    with page.expect_response(f'**/relations/{target}/watching?stale_only=true') as refused:
        row.get_by_role('button', name=CONFIRM + 'Clear expired subscription', exact=True).click()
    assert refused.value.status == 409
    expect(panel.get_by_role('alert')).to_contain_text('subscription_changed')
    # 写后刷新拿到真实状态：有效订阅，清理入口消失。
    expect(row).to_contain_text('I subscribe to them · Progress updates')
    expect(row.get_by_role('button', name='Clear expired subscription', exact=True)).to_have_count(0)
    expect(row.get_by_role('button', name='Unsubscribe', exact=True)).to_be_visible()
    assert _api(port, 'GET', f'/api/sessions/{me}/linked')['relations'][0]['watching'] is True


def test_disk_only_worker_is_unknown_not_running(subscription_app):
    """索引里有、进程里没加载（重启后未唤醒）= unknown：不是运行中，不给停止；
    派活关系照常可解除。"""
    page, port, tmp = subscription_app
    me = _create(port, tmp, 'Coordinator')
    ghost = 'ghost-worker-0001'
    now = int(time.time())

    def seed(rows):
        rows.append({'id': ghost, 'title': 'Ghost worker', 'type': 'subagent', 'created': now, 'updated': now,
                     'subagent': {'status': 'running', 'goal': 'g'}, 'workspace': str(tmp / 'ws'),
                     'in_links': [{'id': me, 'rel': 'assigned-by'}]})
        next(m for m in rows if m['id'] == me)['linked_auto'] = [{'id': ghost, 'rel': 'assigned'}]
    _edit_index(tmp, seed)
    row0 = _api(port, 'GET', f'/api/sessions/{me}/linked')['relations'][0]
    assert row0['live_status'] == 'unknown' and row0['actions'] == ['assigned'], row0

    writes = _writes(page)
    open_session(page, port, me)
    _chip(page, CHIP_TITLE).click()
    panel = _dialog(page)
    row = panel.locator(f'section[data-session-id="{ghost}"]')
    expect(row).to_contain_text('Ghost worker')
    expect(row).to_contain_text('unknown')
    expect(row).to_contain_text('I assigned work to them')
    expect(row.get_by_role('button', name='Stop task', exact=True)).to_have_count(0)
    page.on('dialog', lambda d: d.dismiss())
    with page.expect_response(f'**/relations/{ghost}/assigned') as unlinked:
        row.get_by_role('button', name='Unlink my assignment', exact=True).click()
        row.get_by_role('button', name=CONFIRM + 'Unlink my assignment', exact=True).click()
    assert unlinked.value.status == 200
    expect(panel.get_by_role('status')).to_contain_text('Completed · Unlink my assignment')
    expect(panel.get_by_text('No linked sessions.')).to_be_visible()
    assert writes == [('DELETE', f'/api/sessions/{me}/relations/{ghost}/assigned')]
    assert _index_row(tmp, ghost).get('in_links', []) == []
    assert _index_row(tmp, me).get('linked_auto', []) == []


def test_loaded_worker_with_lost_index_row_is_unverified(subscription_app):
    """会话仍在进程里（回合在跑或刚结束）但索引行丢失：无法核实——不给清理、
    不给停止、不给解除，只说明原因；刷新与回合结束都不会把它误判成可清理的
    失效记录（active 的会话 state=unavailable，不是 missing）。"""
    page, port, tmp = subscription_app
    me = _create(port, tmp, 'Coordinator')
    peer = _create(port, tmp, 'Running build')

    def stamp(rows):
        by_id = {m['id']: m for m in rows}
        by_id[me]['linked_auto'] = [{'id': peer, 'rel': 'assigned'}]
        by_id[peer]['in_links'] = [{'id': me, 'rel': 'assigned-by'}]
    _edit_index(tmp, stamp)
    writes = _writes(page)
    page.on('dialog', lambda d: d.dismiss())
    with _turn(port, peer) as events:
        _wait_for(lambda: any(e.get('event') == 'tool.start' for e in events), what='peer tool running')
        _wait_for(lambda: _live(port, me, peer) == 'working', what='working peer')

        def drop_peer(rows):
            rows[:] = [m for m in rows if m['id'] != peer]
        _edit_index(tmp, drop_peer)
        open_session(page, port, me)
        _chip(page, CHIP_TITLE).click()
        panel = _dialog(page)
        row = panel.locator(f'section[data-session-id="{peer}"]')
        expect(row).to_contain_text('Unable to verify')
        expect(row).to_contain_text("The index is unavailable; this link can't be changed or cleared until verified.")
        for name in ('Clear missing link', 'Stop task', 'Unlink my assignment'):
            expect(row.get_by_role('button', name=name, exact=True)).to_have_count(0)
        assert writes == []
        (_trigger(tmp)).write_text('go', encoding='utf-8')
    report = _api(port, 'GET', f'/api/sessions/{me}/linked')['relations'][0]
    assert report['state'] == 'unavailable' and report['live_status'] == 'missing' and report['actions'] == [], report
    # 面板轮询拿到同样的结论：仍是无法核实，不出现清理入口。
    expect(row).to_contain_text('Unable to verify')
    expect(row.get_by_role('button', name='Clear missing link', exact=True)).to_have_count(0)
    assert writes == []


def _history_text(port: int, sid: str) -> str:
    return json.dumps(_api(port, 'GET', f'/api/sessions/{sid}/history'), ensure_ascii=False)


def _worker_results(port: int, sid: str) -> list[dict]:
    """history 里由 <ginno_worker_result> 信封折成的员工回传卡（真实回传的证据）。"""
    out = []
    for message in _api(port, 'GET', f'/api/sessions/{sid}/history')['messages']:
        out.extend(b for b in message.get('blocks') or [] if b.get('kind') == 'worker_result')
    return out


def test_running_task_terminal_subscription_stop_and_settled(subscription_app):
    """真实运行中的子代理任务：订阅时选「任务结束时回传」→ 行显示 working →
    停止任务（真实 202 mode=running）→ 任务 stopped → 终态回传一次性投递、订阅消耗。"""
    page, port, tmp = subscription_app
    me = _create(port, tmp, 'Coordinator')
    owner = _create(port, tmp, 'Release owner')
    task = _api(port, 'POST', '/api/sessions', {
        'project_slug': 'default', 'workspace': str(tmp / 'ws'), 'title': 'Build check',
        'type': 'subagent', 'parent_session_id': owner,
    })['id']
    writes = _writes(page)
    page.on('dialog', lambda d: d.dismiss())
    with _turn(port, task, LOOP_NEEDLE) as events:
        _wait_for(lambda: any(e.get('event') == 'tool.end' for e in events), what='task tool running')
        open_session(page, port, me)
        _chip(page, CHIP_TITLE).click()
        panel = _dialog(page)
        panel.get_by_role('textbox', name=SEARCH_LABEL).fill('Build check')
        panel.get_by_role('button', name='Build check subagent · ' + task[:8]).click()
        panel.get_by_role('radio').nth(1).check()
        with page.expect_response('**/api/sessions/*/subscriptions') as subscribed:
            panel.get_by_role('button', name='Confirm', exact=True).click()
        assert subscribed.value.status == 200
        assert subscribed.value.json()['want'] == 'terminal' and subscribed.value.json()['watched'] is True
        subscribe_write = ('POST', f'/api/sessions/{me}/subscriptions')
        assert writes == [subscribe_write]

        row = panel.locator(f'section[data-session-id="{task}"]')
        expect(row).to_contain_text('Once when the task ends')
        _wait_for(lambda: _live(port, me, task) == 'working', what='working task')
        expect(row).to_contain_text('working')
        expect(panel).to_contain_text('Linked 1 · Subscribed 1 · 1 live')
        expect(_chip(page, CHIP_TITLE)).to_have_text('1')
        stop = row.get_by_role('button', name='Stop task', exact=True)
        expect(stop).to_be_visible()

        stop.click()
        expect(row.get_by_role('button', name=STOP_CONFIRM, exact=True)).to_be_visible()
        # Esc 先取消行内确认，面板不关、不发请求。
        page.keyboard.press('Escape')
        expect(panel).to_be_visible()
        expect(row.get_by_role('button', name=STOP_CONFIRM, exact=True)).to_have_count(0)
        assert writes == [subscribe_write]
        stop.click()
        with page.expect_response(f'**/api/sessions/{task}/stop') as stopped:
            row.get_by_role('button', name=STOP_CONFIRM, exact=True).click()
        assert stopped.value.status == 202
        assert stopped.value.json() == {'stopped': True, 'mode': 'running'}
        expect(panel.get_by_role('status')).to_contain_text('Build check')
        expect(panel.get_by_role('status')).not_to_contain_text('nothing was stopped')
    # 任务真的停了；终态订阅一次性投递到订阅方并被消耗。
    _wait_for(lambda: _index_row(tmp, task)['subagent'].get('status') == 'stopped', what='task stopped')
    subs = [s for s in _index_row(tmp, task).get('subscribers') or [] if s.get('want') == 'terminal']
    assert subs == []
    cards = _wait_for(lambda: [c for c in _worker_results(port, me) if c.get('status') == 'stopped'] or None,
                      what='terminal delivery')
    assert cards[0]['from'] == 'Build check' and cards[0]['sessionId'] == task and cards[0]['digest'] is False, cards
    expect(panel).to_contain_text('Linked 0 · Subscribed 0')
    expect(panel.get_by_text('No linked sessions.')).to_be_visible()
    assert writes == [subscribe_write, ('POST', f'/api/sessions/{task}/stop')]


def test_digest_subscription_delivers_progress_and_unsubscribe_ends_it(subscription_app):
    """真实 digest：订阅运行中的会话（默认进度回传）→ 回合结束后面板会话收到
    kind="digest" 回传并被唤醒；取消订阅后对方登记清空。"""
    page, port, tmp = subscription_app
    me = _create(port, tmp, 'Coordinator')
    worker = _create(port, tmp, 'Nightly build')
    page.on('dialog', lambda d: d.dismiss())
    with _turn(port, worker) as events:
        _wait_for(lambda: any(e.get('event') == 'tool.start' for e in events), what='worker tool running')
        open_session(page, port, me)
        _chip(page, CHIP_TITLE).click()
        panel = _dialog(page)
        panel.get_by_role('textbox', name=SEARCH_LABEL).fill('Nightly')
        panel.get_by_role('button', name='Nightly build main · ' + worker[:8]).click()
        # 普通会话没有终态：只有「进度回传」，没有单选。
        expect(panel.get_by_role('radio')).to_have_count(0)
        with page.expect_response('**/api/sessions/*/subscriptions') as subscribed:
            panel.get_by_role('button', name='Confirm', exact=True).click()
        assert subscribed.value.json()['want'] == 'digest'
        row = panel.locator(f'section[data-session-id="{worker}"]')
        expect(row).to_contain_text('I subscribe to them · Progress updates')
        _wait_for(lambda: _live(port, me, worker) == 'working', what='working worker')
        (_trigger(tmp)).write_text('go', encoding='utf-8')
        cards = _wait_for(lambda: [c for c in _worker_results(port, me) if c.get('digest')] or None,
                          timeout=60, what='digest delivery')
        assert cards[0]['from'] == 'Nightly build' and cards[0]['sessionId'] == worker, cards
        assert 'All 42 checks passed.' in _history_text(port, me)
        # 回传把空闲的订阅方唤醒跑了一回合（真实模型回一句）。
        _wait_for(lambda: 'Noted, thanks.' in _history_text(port, me), timeout=60, what='subscriber woken')
    row = panel.locator(f'section[data-session-id="{worker}"]')
    row.get_by_role('button', name=CANCEL_TITLE, exact=True).click()
    with page.expect_response(f'**/relations/{worker}/watching') as cancelled:
        row.get_by_role('button', name=CONFIRM + CANCEL_TITLE, exact=True).click()
    assert cancelled.value.status == 200
    expect(panel.get_by_role('status')).to_contain_text('Completed · Unsubscribe')
    assert _index_row(tmp, worker).get('subscribers') == []
    expect(panel.get_by_text('No linked sessions.')).to_be_visible()


@pytest.mark.timeout(360)
def test_executor_lost_worker_is_stale_and_stop_clears_it(tmp_path, monkeypatch):
    """真实执行器失联：任务回合运行中 sidecar 被 SIGKILL → 重启后启动扫描落
    worker_stale → 面板显示 lost contact（不是 missing）；「停止任务」没有进程可停，
    落到清失联标记（mode=stale, cleared）；取消订阅可撤销。"""
    _require_runtime()
    scripts = tmp_path / 'fake-scripts.json'
    scripts.write_text(json.dumps(_fake_scripts(_trigger(tmp_path))), encoding='utf-8')
    monkeypatch.setenv('GINNO_FAKE_LLM_SCRIPTS', str(scripts))
    (tmp_path / 'ws').mkdir(exist_ok=True)
    port = _free_port()
    sidecar = _spawn_isolated(tmp_path, port=port)
    try:
        iso.wait_health(sidecar.proc, port, sidecar.err_log, timeout_s=90)
        me = _create(port, tmp_path, 'Coordinator')
        worker = _api(port, 'POST', '/api/sessions', {
            'project_slug': 'default', 'workspace': str(tmp_path / 'ws'), 'title': 'Nightly index', 'type': 'scheduled',
        })['id']
        assert _api(port, 'POST', f'/api/sessions/{me}/subscriptions', {'target': worker, 'want': 'digest'})['watched']
        events, finished = _start_turn(port, worker)
        # 定期检查把存活心跳落盘（≤ 一个扫描周期 + 余量）——这是重启扫描判定「退出时仍在跑」的依据。
        _wait_for(lambda: isinstance(_index_row(tmp_path, worker).get('last_hb'), (int, float)),
                  timeout=90, what='persisted heartbeat')
        # SIGKILL 整个进程组（源码模式下 uv 还有一层 python 子进程）：模拟执行器
        # 猝死——不跑任何 shutdown/收尾，失联证据只剩落盘 meta。
        os.killpg(sidecar.proc.pid, signal.SIGKILL)
        sidecar.proc.wait(timeout=10)
        finished.wait(10)
        port = _free_port()
        sidecar = _spawn_isolated(tmp_path, port=port)
        iso.wait_health(sidecar.proc, port, sidecar.err_log, timeout_s=90)
        marker = _wait_for(lambda: _index_row(tmp_path, worker).get('worker_stale'), what='stale marker')
        assert marker['reason'] == 'restart', marker
        rel = _api(port, 'GET', f'/api/sessions/{me}/linked')['relations'][0]
        assert rel['id'] == worker and rel['live_status'] == 'stale' and rel['watching'] is True, rel

        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page(viewport={'width': 1400, 'height': 960})
            page.add_init_script("localStorage.setItem('ginno.language', 'en')")
            writes = _writes(page)
            page.on('dialog', lambda d: d.dismiss())
            open_session(page, port, me)
            _chip(page, CHIP_TITLE).click()
            panel = _dialog(page)
            row = panel.locator(f'section[data-session-id="{worker}"]')
            expect(row.get_by_text('lost contact')).to_be_visible()
            expect(row.get_by_text('missing', exact=True)).to_have_count(0)
            expect(row).to_contain_text("Registered as running, but its worker exited or restarted")
            # 失联不算运行中：摘要不计 live，徽标不亮。
            expect(panel).to_contain_text('Linked 1 · Subscribed 1')
            expect(panel).not_to_contain_text('live')
            stop = row.get_by_role('button', name='Stop task', exact=True)
            expect(stop).to_be_visible()
            stop.click()
            with page.expect_response(f'**/api/sessions/{worker}/stop') as stopped:
                row.get_by_role('button', name=STOP_CONFIRM, exact=True).click()
            assert stopped.value.status == 202
            assert stopped.value.json() == {'stopped': True, 'mode': 'stale', 'cleared': [worker]}
            expect(panel.get_by_role('status')).to_contain_text('lost-contact record was cleared')
            expect(panel.get_by_role('status')).not_to_contain_text('nothing was stopped')
            assert _index_row(tmp_path, worker).get('worker_stale') is None
            expect(row.get_by_text('lost contact')).to_have_count(0)
            expect(row.get_by_role('button', name='Stop task', exact=True)).to_have_count(0)
            # 取消订阅 → 撤销 → 按原回传方式恢复。
            row.get_by_role('button', name=CANCEL_TITLE, exact=True).click()
            with page.expect_response(f'**/relations/{worker}/watching') as cancelled:
                row.get_by_role('button', name=CONFIRM + CANCEL_TITLE, exact=True).click()
            assert cancelled.value.status == 200
            expect(panel.get_by_role('status').get_by_role('button', name='Undo', exact=True)).to_be_visible()
            assert _members(port, me) == []
            with page.expect_response('**/api/sessions/*/subscriptions') as restored:
                panel.get_by_role('status').get_by_role('button', name='Undo', exact=True).click()
            assert restored.value.request.method == 'POST'
            expect(panel.get_by_role('status')).to_have_text('Subscription to "Nightly index" restored')
            members = _members(port, me)
            assert [m['id'] for m in members] == [worker] and [s['want'] for s in members[0]['subscriptions']] == ['digest']
            assert writes == [
                ('POST', f'/api/sessions/{worker}/stop'),
                ('DELETE', f'/api/sessions/{me}/relations/{worker}/watching'),
                ('POST', f'/api/sessions/{me}/subscriptions'),
            ]
            browser.close()
    finally:
        sidecar.stop()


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
