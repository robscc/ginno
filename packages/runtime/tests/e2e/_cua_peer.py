"""Synthetic one-window protocol peer. Only touches files in the test directory."""

import json
import os
import sys
import time
from pathlib import Path

root = Path(__file__).resolve().parent
assert (root / "cua-test-only").exists()
native = sys.argv[1:] == ["native"]
assert native or sys.argv[1:] == ["--profile", "cua-mcp"]
window = dict(
    generation="17",
    bounds=[1, 2, 300, 400],
    app=dict(bundle="com.apple.TextEdit", signer="test", cdhash="test", pid="42", birth="10"),
)
position = root / "position"


def record(action):
    with (root / "events").open("a") as log:
        print(json.dumps([os.getpid(), req.get("id"), action]), file=log)


def scroll():
    record("dispatch")
    position.write_text("0.5")
    if (root / "hang").exists():
        time.sleep(90)


def read():
    value = float(position.read_text())
    record(f"read:{value}")
    return value


def ax(method):
    if method == "select":
        assert req.get("pid") is None
        return dict(windows=[window, dict(window, generation="29", bounds=[5, 8, 220, 100])])
    if method == "authorize":
        assert req["generation"] in ("17", "29")
        return (
            window
            if req["generation"] == "17"
            else dict(window, generation="29", bounds=[5, 8, 220, 100])
        )
    if method == "dispatch":
        assert req["ticket"] == "one" and req["generation"] == "17"
        scroll()
        return dict(ticket="one", status="dispatched")
    if method == "observe":
        return dict(nodes=[dict(role="AXScrollArea", position=read(), ref="area", sameArea=True)])
    if method == "prepare":
        assert req["action"] == dict(op="down", ref="area", text=None)
    return {
        "preflight": dict(ax=True),
        "prepare": dict(ticket="one", op="down", ref="area"),
        "release": dict(released=True),
    }[method]


def mcp(method):
    if method == "initialize":
        return dict(
            protocolVersion="2025-11-25", serverInfo=dict(name="dsh_cua", version="0.3.0-rc.2")
        )
    if method == "tools/list":
        keys = ["code", "description"]
        schema = dict(
            type="object", required=keys, properties={k: dict(type="string") for k in keys}
        )
        return dict(
            tools=[
                dict(name="cua_run_code", inputSchema=schema),
                dict(name="cua_reset"),
                dict(name="cua_get_api_reference"),
            ]
        )
    assert method == "tools/call"
    if req["params"]["name"] == "cua_get_api_reference":
        text = (
            "macOS: cua.getApp getWindows getCapabilities getWindow( getAccessibilityTree( "
            "scroll( deltaLinesY relative: true"
        )
    else:
        code = req["params"]["arguments"]["code"]
        if "WINDOWS=" in code:
            text = 'WINDOWS=[["17",1,2,300,400],["29",5,8,220,100]]'
        elif "const id=" in code:
            assert 'const id="17"' in code
            before = read()
            text = "OBSERVED"
            if "win.scroll(" in code:
                scroll()
                text = "CHANGED" if before != read() else "UNCHANGED"
        else:
            assert "CAPABLE" in code
            text = "CAPABLE"
    return dict(content=[dict(type="text", text=text)])


for line in sys.stdin:
    req = json.loads(line)
    method = req["method"]
    record("rpc:" + method)
    if "id" not in req:
        continue
    reply = (
        dict(pid=os.getpid(), result=ax(method))
        if native
        else dict(jsonrpc="2.0", result=mcp(method))
    )
    print(json.dumps(dict(reply, id=req["id"])), flush=True)
