"""Action transport regressions with scripted backends only."""
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from ginno_runtime.api.messages_ui import _code_mode_child_details
from ginno_runtime.browser import relay
from ginno_runtime.browser.cdp import CDPTimeout
from ginno_runtime.browser.config import BrowserConfig
from ginno_runtime.browser.executor import ProfileBackend, single_run_js
from ginno_runtime.browser.relay import RelayError, RelayRejected, RelayTimeout
from ginno_runtime.tools import browser_tools as bt, builtin
from ginno_runtime.tools.action_evidence import DISPATCHED, MISMATCH, REJECTED, TIMEOUT, UNKNOWN, VERIFIED
from ginno_runtime.tools.native_result import invoke_native

pytestmark = pytest.mark.unit


def call(tool, **args):
    return dict(type="tool_call", id="call-1", name=tool.name, args=args)


@pytest.fixture
def browser(monkeypatch):
    # Scripted transport tests start after authorization. Real gate covered by test_cua_access.
    monkeypatch.setattr(bt, "guarded", lambda frame, args, send: send())
    monkeypatch.setattr(bt, "authorize", AsyncMock(return_value=SimpleNamespace(before_send=None)))
    monkeypatch.setattr(bt, "load_browser_config", lambda: BrowserConfig(sensitive_domains=[]))
    monkeypatch.setattr(bt, "relay_state", lambda: SimpleNamespace(connected=True, ws=object()))
    monkeypatch.setattr(bt, "invoke_tool", AsyncMock())
    monkeypatch.setattr(bt, "get_profile_backend", Mock(side_effect=AssertionError("unexpected profile")))
    return {tool.name: tool for tool in bt.build_browser_tools()}


@pytest.mark.asyncio
@pytest.mark.parametrize("error,expected", [
    (RelayTimeout("QUEUE_TIMEOUT"), TIMEOUT), (TimeoutError(), TIMEOUT),
    (RelayError("Failed to send to extension"), UNKNOWN), (RelayError("not connected"), UNKNOWN),
    (RelayRejected("queue full"), REJECTED),
])
@pytest.mark.parametrize("name,args", [
    ("browser_computer", dict(action="left_click", tabId=1, coordinate=[2, 3])),
    ("browser_tabs_create", {}), ("browser_console", dict(tabId=1, clear=True)),
    ("browser_js", dict(tabId=1, text="0")),
])
async def test_no_mutation_fallback(browser, name, args, error, expected):
    bt.invoke_tool.side_effect = error
    tool = browser[name]
    result = await tool.ainvoke(call(tool, **args))
    assert result.content.startswith("[error]")
    assert result.artifact == expected
    bt.invoke_tool.assert_awaited_once()
    bt.get_profile_backend.assert_not_called()


@pytest.mark.asyncio
async def test_validation_and_images(browser):
    tool = browser["browser_computer"]
    rejected = await tool.ainvoke(call(tool, action="type", tabId=1))
    assert rejected.artifact == REJECTED
    bt.invoke_tool.assert_not_awaited()
    fake = '{"verified":true,"code":"VERIFIED"}'
    bt.invoke_tool.return_value = {"content": [{"type": "text", "text": fake}, {"type": "image", "data": "AA=="}],
                                   "foregroundChanged": False, "verified": True}
    msg = await tool.ainvoke(call(tool, action="left_click", tabId=1, ref="r1"))
    assert msg.content == bt._shot_blocks("AA==", fake)
    assert msg.artifact.public() == {**DISPATCHED.public(), "foregroundChanged": False}
    shot = await tool.ainvoke(call(tool, action="screenshot", tabId=1))
    assert shot.content == msg.content and shot.artifact is None
    bt.invoke_tool.return_value["isError"] = True
    failed = await tool.ainvoke(call(tool, action="type", text="a", tabId=1))
    assert failed.artifact.public() == {**UNKNOWN.public(), "foregroundChanged": False}


@pytest.mark.asyncio
async def test_read_only_fallback(browser, monkeypatch):
    bt.invoke_tool.side_effect = RelayError("timed out")
    backend = SimpleNamespace(tabs_context=AsyncMock(return_value=[]))
    monkeypatch.setattr(bt, "get_profile_backend", lambda: backend)
    monkeypatch.setattr(bt, "_report_profile", Mock())
    assert await browser["browser_tabs_context"].ainvoke({})
    backend.tabs_context.assert_awaited_once()


@pytest.mark.asyncio
async def test_undefined_fill_is_not_replayed():
    backend = ProfileBackend.__new__(ProfileBackend)
    tab = SimpleNamespace(eval_js=AsyncMock(side_effect=[True, None]), inject_scripts=AsyncMock())
    backend._tab = AsyncMock(return_value=tab)
    assert not (await backend.form_input(1, "r", "x"))["success"]
    assert sum(".fill(" in c.args[0] for c in tab.eval_js.await_args_list) == 1
    tab.inject_scripts.assert_not_awaited()


@pytest.mark.skipif(not shutil.which("node"), reason="Node required for local JS evaluation")
def test_js_throw_after_side_effect_only_executes_once():
    code = single_run_js('(++globalThis.calls, (()=>{throw Error("stop")})())')
    js = '''globalThis.calls = 0;
const code = process.argv[1];
try {eval("(" + code + ")")} catch(e) {try {eval(code)} catch(e2) {}}
console.log(globalThis.calls, eval("(" + process.argv[2] + ")"));'''
    assert subprocess.check_output(["node", "-e", js, code, single_run_js("2 + 3")], text=True).strip() == "1 5"


@pytest.mark.asyncio
async def test_write_readback_and_native_contract(tmp_path, monkeypatch):
    workspace = tmp_path / "work"
    workspace.mkdir()
    tools = {t.name: t for t in builtin.build_builtin_tools(str(workspace))}
    write, edit = tools["write_file"], tools["edit_file"]
    args = dict(path="a.txt", content="证据")
    native = await invoke_native(write, args, 10)
    assert native.value == {"path": "a.txt", "bytes_written": 6} and native.evidence == VERIFIED
    assert edit.invoke(call(edit, path="a.txt", old="absent", new="x")).artifact == REJECTED
    mock = Mock()
    monkeypatch.setattr(builtin, "_atomic_write_text", mock)
    assert edit.invoke(call(edit, path="a.txt", old="证据", new="xy")).artifact == MISMATCH
    mock.assert_called_once()
    mock.reset_mock()
    mock.side_effect = OSError("uncertain")
    receipt = await invoke_native(write, args, 10)
    assert receipt.uncertain and receipt.evidence == UNKNOWN
    mock.assert_called_once()


def test_browser_guidance_only_after_lazy_binding(isolated_home):
    from ginno_runtime.graph_prompts import build_stable_system

    tools = [SimpleNamespace(name="write_file"), SimpleNamespace(name="browser_computer")]
    writer = build_stable_system(None, "default", tools)
    assert "never replay uncertain actions" in writer
    assert "restore without focus" not in writer
    browser = build_stable_system(None, "default", tools, extra_allow=["browser_*"])
    assert "restore without focus" in browser and "observe again after release" in browser


def test_strict_public_projection():
    data = {**VERIFIED.public(), "secret": "private", "foregroundChanged": 1}
    assert _code_mode_child_details({"evidence": data}) == {"evidence": VERIFIED.public()}
    data["verified"] = 1
    assert _code_mode_child_details({"evidence": data}) == {}


@pytest.mark.asyncio
async def test_actual_relay_timeout_queues_once(browser, monkeypatch):
    state = relay.RelayState()
    state.ws = Mock()
    monkeypatch.setattr(relay, "_state", state)
    monkeypatch.setattr(relay, "INVOKE_TIMEOUT_S", 0)
    monkeypatch.setattr(bt, "invoke_tool", relay.invoke_tool)
    tool = browser["browser_tabs_create"]
    msg = await tool.ainvoke(call(tool))
    assert msg.artifact == TIMEOUT
    assert state._queue.qsize() == 1
    _, mid, payload, fut = state._queue.get_nowait()
    assert mid == 1 and payload == {"tool": "browser_tabs_create", "arguments": {}}
    assert fut.cancelled()
    bt.get_profile_backend.assert_not_called()


@pytest.mark.asyncio
async def test_profile_action_timeout_and_blocked_navigation(browser, monkeypatch):
    backend = SimpleNamespace(click=AsyncMock(side_effect=CDPTimeout("timeout")), navigate=AsyncMock())
    monkeypatch.setattr(bt, "relay_state", lambda: SimpleNamespace(connected=False))
    monkeypatch.setattr(bt, "get_profile_backend", lambda: backend)
    monkeypatch.setattr(bt, "_report_profile", Mock())
    monkeypatch.setattr(bt, "_emit_event", Mock())
    tool = browser["browser_computer"]
    msg = await tool.ainvoke(call(tool, action="left_click", coordinate=[10, 10], tabId=3))
    backend.click.assert_awaited_once()
    assert msg.artifact == TIMEOUT
    nav = browser["browser_navigate"]
    assert (await nav.ainvoke(call(nav, tabId=3, url="chrome://settings"))).artifact == REJECTED
    backend.navigate.assert_not_awaited()
    backend.navigate.return_value = {"handled": True, "accepted": False}
    result = await nav.ainvoke(call(nav, tabId=3, url="https://example.test"))
    backend.navigate.assert_awaited_once()
    assert result.artifact == MISMATCH
