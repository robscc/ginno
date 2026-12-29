"""CUA acceptance. Real packaged runtime unless CUA_PEER_BIN is explicitly selected."""

import json
import os
import shlex
import sys
import time
from pathlib import Path

import pytest
import test_packaged_ui_tasks_overview as harness
from playwright.sync_api import expect
from test_packaged_ui_computer_access import button
from test_packaged_ui_transcript_event_rows import (
    app,  # noqa: F401
    capture_socket,
    open_session,
    wait_for_session_socket,
)

pytestmark = pytest.mark.e2e


def start(instance):
    page, port, sid = instance
    health = harness._api(port, "GET", "/api/health")
    assert not health["runtime_stale"]
    build = json.loads((Path(__file__).parents[2] / "build-info.json").read_text())
    assert health["build"]["fingerprint"] == build["fingerprint"]
    assert health["build"]["built_at"] == build["built_at"]
    print("runtime", build["fingerprint"], sid)
    frames = []
    capture_socket(page)

    def watch(socket):
        if socket.url.partition("?")[0].endswith("/" + sid):
            socket.on("framereceived", lambda text: frames.append(json.loads(text)))

    page.on("websocket", watch)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    return page, port, sid, frames


def control(page, sid, backend):
    panel = page.locator(f'[data-computer-access="{sid}"]')

    def click(label):
        def matches(response):
            return response.url.endswith(f"/api/sessions/{sid}/computer-use") and (
                label != "Stop and revoke" or response.request.post_data_json["command"] == "stop"
            )

        with page.expect_response(matches) as response:
            button(panel if panel.is_visible() else page, label).press("Enter")
        assert response.value.ok, response.value.text()
        assert response.value.request.headers["x-cua-session"] == sid
        return response.value.json()

    page.get_by_role("button", name="Session actions", exact=True).press("Enter")
    assert click("Computer use (experimental)") == {"stage": "off"}
    if backend == "dsh":
        panel.get_by_label("DSH", exact=True).check()
    return panel, click


def test_real_dsh_isolated_profile(app):  # noqa: F811
    page, _, sid, _ = start(app)
    panel, click = control(page, sid, "dsh")
    reply = click("Enable experiment and check availability")
    print("DSH preflight", reply)
    assert reply["code"] in ("profile", "unsupported", "UNSUPPORTED", "grant")
    assert reply["evidence"]["dispatched"] is False
    expect(panel.get_by_role("alert")).to_contain_text(reply["code"])


@pytest.fixture
def peer(request, tmp_path, monkeypatch):
    binary = os.environ.get("CUA_PEER_BIN")
    if not binary:
        pytest.skip("requires separate build_cua_test_runtime.sh output")
    assert Path(binary).is_file() and Path(binary).resolve() != harness.RUNTIME_BIN.resolve()
    monkeypatch.setattr(harness, "RUNTIME_BIN", Path(binary))
    backend = request.param
    tool = "ginno_computer_use" if backend == "native" else "dsh_computer_use"
    (tmp_path / "cua-test-only").touch()
    (tmp_path / "position").write_text("0")
    exe = tmp_path / "cua-peer"
    exe.write_text(
        f"#!{sys.executable} -I\n" + Path(__file__).with_name("_cua_peer.py").read_text()
    )
    exe.chmod(0o700)
    prepare_log = shlex.quote(str(tmp_path / "prepare"))
    veto = shlex.quote(str(tmp_path / "veto"))
    command = (
        f"cat >> {prepare_log} && echo >> {prepare_log}; "
        f"""if test -f {veto}; then printf '%s' '{{"block":true}}'; fi"""
    )
    settings = harness._settings()
    settings.update(
        bypass_permissions=False,
        permissions=dict(allow=[tool], ask=[], deny=[]),
        hooks={"Prepare": [{"command": command}]},
    )
    monkeypatch.setattr(harness, "_settings", lambda: settings)
    monkeypatch.setenv(
        "GINNO_FAKE_LLM_SCRIPTS",
        json.dumps(
            [
                {"tool_calls": [{"name": tool, "args": {"operation": "scroll_down"}}]},
                {"content": "Closed window operation"},
            ]
        ),
    )
    return backend, tool


def history(port, sid):
    data = harness._api(port, "GET", f"/api/sessions/{sid}/history?turns=40")
    return [b for m in data["messages"] for b in m["blocks"] if b["kind"] == "tool"]


@pytest.mark.parametrize("peer", ["native", "dsh"], indirect=True)
@pytest.mark.parametrize("mode", ["chat", "timeout", "stop", "veto"])
def test_peer_lifecycle(peer, app, tmp_path, mode):  # noqa: F811
    backend, tool = peer
    page, port, sid, frames = start(app)
    panel, click = control(page, sid, backend)
    requests = []
    page.on(
        "request",
        lambda req: (
            requests.append(req.post_data_json) if req.url.endswith("/computer-use") else None
        ),
    )
    log = tmp_path / "events"
    assert not log.exists()

    def events():
        return [json.loads(row) for row in log.read_text().splitlines()]

    def execute(key):
        return page.evaluate(
            """async ([sid,body]) => (await fetch(`/api/sessions/${sid}/computer-use`,{
          method:'POST',headers:{'Content-Type':'application/json','X-CUA-Session':sid},
          body:JSON.stringify({...body,command:'execute'})})).json()""",
            [sid, key],
        )

    def grant(window):
        result = click("Enable experiment and check availability")
        assert result["stage"] == "select", result
        key = dict(backend=backend, generation=result["generation"])
        if backend == "dsh":
            panel.get_by_role("checkbox").check()
        selected = click(
            "Find TextEdit windows" if backend == "native" else "Select TextEdit and list windows"
        )
        assert selected["stage"] == "authorize", selected
        assert requests[-1] == dict(
            key, command="select", **({"allow_launch": True} if backend == "dsh" else {})
        )
        expect(button(panel, "Grant once")).to_be_disabled()
        assert not selected["window"] and [r["command"] for r in requests[-2:]] == [
            "enable",
            "select",
        ]
        assert execute(key) == {"code": "STALE"}
        panel.get_by_label("Window", exact=True).select_option(window)
        panel.get_by_label("Scope", exact=True).select_option("scroll_down")
        granted = click("Grant once")
        assert granted["stage"] == "granted" and granted["window"] == window
        return key

    old = grant("29")
    # Hold the real POST on the client until a different window is authorized.
    pending = []
    path = f"**/api/sessions/{sid}/computer-use"
    page.route(path, lambda route: pending.append(route), times=1)
    with page.expect_request(path):
        page.evaluate(
            """([sid, key]) => {window.queued = fetch(`/api/sessions/${sid}/computer-use`, {
            method:'POST',headers:{'Content-Type':'application/json','X-CUA-Session':sid},
            body:JSON.stringify({...key,command:'execute'})}).then(r=>r.json())}""",
            [sid, old],
        )
    assert click("Revoke and disable")["stage"] == "off"
    current = grant("17")
    assert old != current and len(pending) == 1
    pending.pop().continue_()
    assert page.evaluate("window.queued") == {"code": "STALE"}
    assert execute(dict(current, backend="native" if backend == "dsh" else "dsh")) == {
        "code": "STALE"
    }
    assert not any(row[2].startswith(("dispatch", "read:")) for row in events())
    if mode == "chat":
        panel.locator("h3").press("Escape")
        composer = page.locator("textarea")
        composer.fill("Use the approved one-window operation once")
        composer.press("Enter")
        expect(page.get_by_text("Closed window operation", exact=True)).to_be_visible(timeout=30000)
        ends = [e for e in frames if e.get("event") == "tool.end"]
        (end,) = ends
        print("tool receipt", end)
        evidence = end["evidence"]
        assert evidence["code"] == ("VERIFIED" if backend == "native" else "VERIFY_UNAVAILABLE")
        assert evidence["dispatched"] is True
        assert evidence["verified"] is (True if backend == "native" else None)
        (row,) = history(port, sid)
        assert row["name"] == tool and row["evidence"] == evidence and row["id"] == end["id"]
        open_session(page, port, sid)
        expect(page.get_by_text("Closed window operation", exact=True)).to_be_visible()
        assert history(port, sid) == [row]
        expect(page.locator(f'[data-action-evidence="{evidence["code"]}"]')).to_have_count(1)
    elif mode == "veto":
        (tmp_path / "veto").touch()
        result = click("Run once now")
        assert result["evidence"]["reason"] == "PREPARE_DENIED"
        assert result["evidence"]["dispatched"] is False
    else:
        (tmp_path / "hang").touch()
        if mode == "stop":
            button(panel, "Run once now").press("Enter")
            deadline = time.monotonic() + 10
            while "dispatch" not in [row[2] for row in events()]:
                assert time.monotonic() < deadline
                page.wait_for_timeout(30)
            with page.expect_response(
                lambda r: (
                    r.url.endswith("/computer-use")
                    and r.request.post_data_json["command"] == "execute"
                )
            ) as cancelled:
                assert click("Stop and revoke")["outcome"] == "unknown"
            assert (
                cancelled.value.ok
                and cancelled.value.json()["evidence"]["code"] == "OUTCOME_UNKNOWN"
            )
            expect(panel).to_contain_text("Outcome unknown")
        else:
            result = click("Run once now")
            print("timeout receipt", result)
            assert result["evidence"]["code"] == "OUTCOME_UNKNOWN"
    assert execute(current) == {"code": "STALE"}
    rows = events()
    print(backend, mode, rows, requests)
    assert [r[2] for r in rows].count("dispatch") == int(mode != "veto")
    assert (tmp_path / "position").read_text() == ("0" if mode == "veto" else "0.5")
    reads = [r[2] for r in rows if r[2].startswith("read:")]
    expected = {"chat": ["read:0.0", "read:0.5"], "veto": []}
    assert reads == expected.get(mode, ["read:0.0"])
    ids = [(pid, i) for pid, i, action in rows if i and action.startswith("rpc:")]
    assert len(set(ids)) == len(ids)
    prepared = [
        json.loads(line) for line in (tmp_path / "prepare").read_text().splitlines() if line
    ]
    print("Prepare", prepared)
    assert all(
        r["tool"] == tool and r["backend"] == backend and r["event"] == "Prepare" for r in prepared
    )
    assert (
        len({r["operation_id"] for r in prepared})
        == len(prepared)
        == (1 if backend == "native" else 3)
    )
    for pid in {row[0] for row in rows}:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


@pytest.fixture
def browser_model(monkeypatch):
    import threading
    from http.server import ThreadingHTTPServer

    from test_packaged_ui_delegated_chat import model_handler

    class Script:
        calls = 0
        snapshots = []

        def reply(self, body):
            self.calls += 1
            last = body["messages"][-1]
            if last["role"] == "tool":
                try:
                    data = json.loads(last["content"])
                except (ValueError, TypeError):
                    data = None
                if isinstance(data, dict) and "snapshot_id" in data:
                    self.snapshots.append(data)
            read = ("browser_read_page", dict(tabId=17, snapshot=True))
            sequence = [
                ("use_skill", dict(name="browser")),
                read,
                "DOM baseline",
                (
                    "browser_read_page",
                    dict(
                        tabId=17,
                        since=(self.snapshots[0]["snapshot_id"] if self.snapshots else "0" * 32),
                    ),
                ),
                "DOM updated",
                ("browser_form_input", dict(tabId=17, ref="ref_1", value="unsafe")),
                "Input blocked",
                read,
                "Fresh observation",
                ("browser_handoff", dict(tabId=17)),
                "Control returned",
            ]
            item = sequence[self.calls - 1]
            if isinstance(item, str):
                return dict(content=item)
            name, args = item
            return dict(
                content=None,
                tool_calls=[
                    dict(
                        index=0,
                        id=f"call-{self.calls}",
                        type="function",
                        function=dict(name=name, arguments=json.dumps(args)),
                    )
                ],
            )

    script = Script()
    with ThreadingHTTPServer(("127.0.0.1", 0), model_handler(script)) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        settings = harness._settings()
        settings["providers"]["custom"]["base_url"] = f"http://127.0.0.1:{server.server_port}/v1"
        settings.update(
            browser=dict(enabled=True, fallback_profile_mode="off"),
            bypass_permissions=False,
            permissions=dict(
                allow=["use_skill", "browser_read_page", "browser_handoff", "browser_form_input"],
                ask=[],
                deny=[],
            ),
        )
        monkeypatch.setattr(harness, "_settings", lambda: settings)
        spawn = harness._spawn
        monkeypatch.setattr(harness, "_spawn", lambda tmp, port: spawn(tmp, port, fake_llm=False))
        try:
            yield script
        finally:
            server.shutdown()
            thread.join()


def test_browser_dom_round_trip(browser_model, app):  # noqa: F811
    page, port, sid, frames = start(app)
    target = page.context.browser.new_page()
    target.goto(f"http://127.0.0.1:{port}/robots.txt")
    target.set_content("<input>" + "".join(f"<button>sample-{i}</button>" for i in range(40)))
    target.evaluate(r"""() => new Promise(resolve => {
      const ws = new WebSocket(`ws://${location.host}/extension`);
      const send = obj => ws.send(JSON.stringify(obj));
      window.calls = []; window.trees = [];
      window.addEventListener('keydown', e => {
        if (e.isTrusted) send({method:'browserActivity',params:{tabId:17,windowId:3,kind:'keyboard'}});
      });
      ws.onopen = () => {
        send({method:'extensionInfo',params:{browserClientId:'dom-test',
          capabilities:['tab-identity','dispatch-check','browser-activity']}}); resolve();
      };
      ws.onmessage = ({data}) => {
        const {id,method,params} = JSON.parse(data);
        if(method==='tabs/identity') send({id,result:{tabId:17,revision:1,url:location.href}});
        if(method==='tools/invoke') {
          window.calls.push([id, params.tool]);
          if(params.tool!=='browser_read_page') return send({id,error:'unexpected mutation'});
          const text = Array.from(document.querySelectorAll('input,button'), (node,i) =>
            `[ref_${i+1}] ${i?'button':'textbox'} "${node.value||node.textContent}"`).join('\n');
          window.trees.push(text);
          send({id,result:{content:[{type:'text',text,truncated:false,pageKey:'dom'}]}});
        }
        if(method==='browserHandoff') window.handoff = params.tabId;
        if(method==='ping') send({method:'pong'});
      };
    })""")
    composer = page.locator("textarea")

    def send(prompt, result=None):
        composer.fill(prompt)
        composer.press("Enter")
        if result:
            expect(page.get_by_text(result, exact=True)).to_be_visible(timeout=20000)

    send("Read the test tab")
    panel = page.locator(f'[data-browser-access="{sid}"]')
    panel.get_by_role("button", name="Allow for session").press("Enter")
    expect(page.get_by_text("DOM baseline", exact=True)).to_be_visible(timeout=20000)
    assert len(target.evaluate("window.calls")) == 1
    target.locator("button").first.evaluate("node => node.textContent='changed'")
    send("Read the update", "DOM updated")
    full, delta = browser_model.snapshots
    assert delta["mode"] == "delta" and delta["base"] == full["snapshot_id"]
    before, after = target.evaluate("window.trees")
    assert full["text"] == before
    (change,) = delta["patch"]
    assert change[:2] == ["~", "ref_2"]
    lines = before.splitlines()
    lines[1] = change[2]
    assert "\n".join(lines) == after and before != after
    target.locator("input").press("x")
    send("Test an obsolete reference", "Input blocked")
    expect(target.locator("input")).to_have_value("x")
    send("Observe again", "Fresh observation")
    assert '"x"' in browser_model.snapshots[-1]["text"]
    send("Return control")
    target.wait_for_function("window.handoff === 17")
    with page.expect_response("**/api/connectors/chrome-extension/action") as response:
        page.locator('[data-operation-state="waiting"]').filter(has_text="#17").last.get_by_role(
            "button"
        ).press("Enter")
    assert response.value.request.post_data_json == dict(
        action="browser_return_control", sessionId=sid, tabId=17
    )
    expect(page.get_by_text("Control returned", exact=True)).to_be_visible()
    calls = target.evaluate("window.calls")
    print("DOM", calls, delta)
    assert [tool for _, tool in calls] == ["browser_read_page"] * 3
    assert len({i for i, _ in calls}) == 3 and browser_model.calls == 11
    records = history(port, sid)
    (blocked,) = [b for b in records if b["name"] == "browser_form_input"]
    print("blocked", blocked["id"], blocked["evidence"])
    assert blocked["failed"] and blocked["evidence"]["reason"] in ("USER_ACTIVE", "STALE_SNAPSHOT")
    summaries = [
        e["snapshot"] for e in frames if e.get("event") == "tool.end" and e.get("snapshot")
    ]
    assert [s["mode"] for s in summaries] == ["full", "delta", "full"]
    assert [b["snapshot"] for b in records if "snapshot" in b] == summaries
    page.get_by_role("button", name="Session actions", exact=True).press("Enter")
    button(page, "Browser access").click()
    site = panel.locator("article").filter(has_text="127.0.0.1")
    revoke_button = site.get_by_role("button", name="Revoke session access")
    expect(revoke_button).to_be_enabled()
    with page.expect_response(lambda r: r.url.endswith("/cua-access/manage")) as revoke:
        revoke_button.click()
    assert revoke.value.ok and len(revoke.value.json()["resources"]) == 1
    expect(site).to_have_count(0)
    open_session(page, port, sid)
    expect(page.get_by_text("Control returned", exact=True)).to_be_visible()
    assert history(port, sid) == records and target.evaluate("window.calls") == calls
    target.close()


@pytest.fixture
def adhoc_sidecar(monkeypatch):
    """Only the nested runtime is run. Never launch Ginno.app or GinnoAX."""
    import subprocess

    if os.environ.get("CUA_CHECK_ADHOC") != "1":
        pytest.skip("requires the worktree-local ad-hoc Tauri build")
    root = Path(__file__).resolve().parents[4]
    bundle = root / "apps/desktop/target/release/bundle/macos/Ginno.app"
    runtime = bundle / "Contents/Resources/resources/runtime"
    helper = runtime / "GinnoAX.app"
    assert bundle.resolve() == bundle and (helper / "Contents/MacOS/GinnoAX").is_file()
    for path, identifier in [(bundle, "io.ginno.desktop"), (helper, "io.ginno.desktop.ax")]:
        subprocess.run(
            [
                "/usr/bin/codesign",
                "--verify",
                "--strict",
                "-R",
                f'=identifier "{identifier}"',
                path,
            ],
            check=True,
        )
        details = subprocess.run(
            ["/usr/bin/codesign", "-dv", path], check=True, capture_output=True
        )
        assert b"Signature=adhoc" in details.stderr
    monkeypatch.setattr(harness, "RUNTIME_BIN", runtime / "ginno-runtime")


def test_adhoc_native_rejection(adhoc_sidecar, app):  # noqa: F811
    page, _, sid, _ = start(app)
    panel, click = control(page, sid, "native")
    reply = click("Enable experiment and check availability")
    print("native preflight", reply)
    assert reply["code"] == "SIGNATURE_UNSUPPORTED" and reply["evidence"]["dispatched"] is False
    expect(panel.get_by_role("alert")).to_contain_text("SIGNATURE_UNSUPPORTED")
    expect(panel).not_to_contain_text("System Settings")
