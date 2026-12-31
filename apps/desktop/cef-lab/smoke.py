"""End-to-end tool checks. Only ever target the local disposable fixture."""

import asyncio
import re

from ginno_runtime.browser import routing
from ginno_runtime.browser.cdp import CDPError
from ginno_runtime.cua_access import access
from ginno_runtime.tools.browser_tools import build_browser_tools


def check(condition, reason):
    if not condition:
        raise AssertionError(reason)
    print("verified", reason, flush=True)


async def exercise(
    conn, ids, state, origin, https, rotate, *, language=False, background=False
):
    a, b = ids[1], ids[0]
    tools = {sid: {t.name: t for t in build_browser_tools(sid)} for sid in ids}

    async def call(name, sid=a, **kwargs):
        return await tools[sid][name].ainvoke(kwargs)

    def step(sid, op, **extra):
        state.clear()
        state.update(session=sid, op=op, **extra)
        print("step", "A" if sid == a else "B", op, flush=True)

    async def ready(sid, kind="Start", other_than=None, tid=None):
        # Restore agent control only for the lab's freshly-created local documents.
        step(sid, "give")
        async with asyncio.timeout(25):
            while True:
                try:
                    info = await conn.rpc(sid)
                except (CDPError, TimeoutError):
                    await asyncio.sleep(0.1)
                    continue
                if (
                    not info["loading"]
                    and info["url"].startswith(origin + "/")
                    and f"_{kind}_" in info["title"]
                    and info["id"] != other_than
                    and (tid is None or info["id"] == tid)
                ):
                    step(sid, "idle")
                    return info
                await asyncio.sleep(0.1)

    async def denied(sid):
        try:
            await conn.rpc(sid)
        except CDPError:
            return True
        return False

    async def until_lost(sid):
        async with asyncio.timeout(8):
            while not await denied(sid):
                await asyncio.sleep(0.06)

    # Two independent sessions on the same tool registry. No external Chrome
    # is started: the absent extension must fail without falling back to CEF.
    alternate = routing.update(b, "", "extension", False)
    check(
        routing.selected(a) == "embedded" and routing.selected(b) == "extension",
        "session backend isolation",
    )
    check(
        "BROWSER_UNAVAILABLE" in str(await call("browser_tabs_context", sid=b)),
        "disconnected extension stays pinned",
    )
    routing.update(b, alternate["revision"], "embedded", False, share_login=False)
    if background:
        # Only fresh, disposable lab sessions, never change real account settings.
        from types import SimpleNamespace
        from ginno_runtime import cua_wait, server_shared
        from ginno_runtime.cua_access import Blocked
        from ginno_runtime.hooks import prepare

        peer = SimpleNamespace(
            client=SimpleNamespace(host="127.0.0.1"),
            base_url="ws://127.0.0.1:8787",
            headers={"origin": "http://127.0.0.1:8787"},
        )
        peers = server_shared._SESSION_WS.setdefault(a, [])
        peers.append(peer)
        routing.update(a, "", "embedded", True, background=True, auto_control=True)
        server_shared._RUNNING_TURNS[a] = "lab-background"

        async def capture():
            spec = dict(id="tabs", name="browser_tabs_context", args={})
            return await cua_wait.capture(
                a, [spec], {"tabs": prepare.authority(a, None)}, {}, None
            )

        try:
            step(a, "idle")
            skin = dict(
                request="e" * 32,
                background=True,
                accent=[139, 92, 246],
                status="Agent in control",
                take="Take over",
            )
            async with asyncio.timeout(15):
                while True:
                    result = await conn.rpc(a, acquire=skin, readiness=True)
                    if isinstance(result, dict) and result["state"] in (
                        "loading",
                        "pane_hidden",
                    ):
                        await asyncio.sleep(0.12)
                        continue
                    break
            check(
                result["state"] == "foreground_required" and await denied(a),
                "inactive host requires explicit permission to start",
            )
            generation = result["viewGeneration"]
            check(
                await conn.rpc(
                    a, acquire=skin, backgroundStart=True, viewGeneration=generation + 1
                )
                == "changed"
                and await denied(a),
                "stale view rejected before background acquisition",
            )
            check(
                await conn.rpc(b, acquire=skin, backgroundStart=True) == "opening"
                and await denied(a),
                "inactive host rejects other session",
            )
            check(
                await capture() is None and a not in cua_wait.waiting,
                "automatic first acquisition with Ginno inactive",
            )
            current = await conn.rpc(a)
            check(
                current["continuous"] and current["agent"],
                "active overlay and background receipt",
            )
            check(
                "[embedded]" in str(await call("browser_tabs_context")),
                "read current tab through registered background tool",
            )
            shot = await call(
                "browser_computer", action="screenshot", tabId=current["id"]
            )
            check(
                isinstance(shot, list)
                and any(block.get("type") == "image_url" for block in shot),
                "actual CEF screenshot without foreground activation",
            )
            step(a, "take")
            await until_lost(a)
            try:
                await capture()
            except Blocked as exc:
                check(
                    "USER_ACTIVE" in str(exc) and await denied(a),
                    "manual return blocks reacquisition",
                )
            else:
                raise AssertionError("reclaimed user control")
        finally:
            server_shared._RUNNING_TURNS.pop(a, None)
            peers.remove(peer)
            step(a, "finish")
        return
    first = await ready(a)
    tid = first["id"]
    check(await denied(b), "unrelated session cannot see the page")
    blocked = await call("browser_read_page", tabId=tid)
    check("[error]" in str(blocked), "CUA blocks a session without grants")
    # Synthetic policy fixture, isolated GINNO_HOME and fresh local HTTP origin.
    # Never accept or modify a user's real/pending authorization card.
    for sid in ids:
        access().sessions[sid] = {"embedded", "embedded|" + origin}
    if language:

        async def assert_locale(tab, expected, sid=a, shared=False):
            text = str(await call("browser_page_text", sid=sid, tabId=tab["id"]))
            match = re.search(
                r"HTTP=([a-zA-Z-]+) JS=([a-zA-Z-]+) LIST=([a-zA-Z-]+)", text
            )
            print(
                "language probe", match.groups() if match else "unavailable", flush=True
            )
            check(
                match and match.groups() == (expected,) * 3,
                "HTTP and navigator match " + expected,
            )
            if shared:
                check(
                    "Storage shared" in text, "language switch preserves login storage"
                )

        async def switch(tab, target, expected):
            step(a, "locale", value=target)
            # navigator.languages may be cached for the previous document.
            # Check the languagechange signal now and both fields after reload.
            async with asyncio.timeout(7):
                while True:
                    text = str(await call("browser_page_text", tabId=tab["id"]))
                    if f"JS={expected} " in text:
                        break
                    await asyncio.sleep(0.15)
            current = await conn.rpc(a)
            check(
                current["id"] == tab["id"]
                and current["epoch"] == tab["epoch"]
                and current["title"] == tab["title"],
                "live locale change keeps document and control",
            )
            step(a, "reload", epoch=tab["epoch"])
            await until_lost(a)
            loaded = await ready(a, tid=tab["id"])
            await assert_locale(loaded, expected, shared=True)

        try:
            await assert_locale(first, "zh-CN")
            await switch(first, "en", "en-US")
            step(a, "new")
            await until_lost(a)
            second = await ready(a, other_than=tid)
            await assert_locale(second, "en-US", shared=True)
            await switch(second, "zh-CN", "zh-CN")
            step(a, "first")
            await until_lost(a)
            original = await ready(a, tid=tid)
            step(a, "reload", epoch=original["epoch"])
            await until_lost(a)
            await assert_locale(await ready(a, tid=tid), "zh-CN", shared=True)
            other = await ready(b)
            await assert_locale(other, "zh-CN", sid=b)
        finally:
            step(a, "finish")
        return
    tabs = await call("browser_tabs_context")
    check(
        f"tabId={tid}" in str(tabs) and "[embedded]" in str(tabs),
        "browser_tabs_context",
    )
    tree = await call("browser_read_page", tabId=tid)
    check("Memo" in str(tree) and "Count" in str(tree), "browser_read_page")

    async def find(label):
        text = await call("browser_find", query=label, tabId=tid)
        role = "button" if label == "Count" else "input"
        match = re.search(rf'\[(ref_\d+)\] {role} "{label}"', str(text))
        check(bool(match), f"browser_find {label}")
        return match[1]

    memo = await find("Memo")
    filled = await call("browser_form_input", ref=memo, value="同窗输入", tabId=tid)
    check("Filled" in str(filled), "browser_form_input")
    check(
        "Input confirmed" in str(await call("browser_page_text", tabId=tid)),
        "input observed",
    )
    ref = await find("Count")
    click = await call("browser_computer", action="left_click", ref=ref, tabId=tid)
    check("Clicked" in str(click), "browser_computer click via CDP Input")
    for _ in range(16):
        text = await call("browser_page_text", tabId=tid)
        if "Counted 1" in str(text):
            break
        await asyncio.sleep(0.1)
    check("Counted 1" in str(text), "browser_page_text observed click")
    shot = await call("browser_computer", action="screenshot", tabId=tid)
    check(
        isinstance(shot, list)
        and any(
            block.get("type") == "image_url"
            and block["image_url"]["url"].startswith("data:image/jpeg;base64,/9j/")
            for block in shot
        ),
        "browser_computer JPEG",
    )
    # The fixture reports DOM events, separate from the CDP send acknowledgement.
    await call("browser_computer", action="key", text="Escape", tabId=tid)
    key_confirmed = "Key confirmed" in str(await call("browser_page_text", tabId=tid))
    check(key_confirmed, "keyboard event observed")
    await call(
        "browser_computer",
        action="scroll",
        coordinate=[108, 120],
        scroll_direction="down",
        scroll_amount=2,
        tabId=tid,
    )
    for _ in range(15):
        observed = await call("browser_page_text", tabId=tid)
        if "Scroll confirmed" in str(observed):
            break
        await asyncio.sleep(0.1)
    check("Scroll confirmed" in str(observed), "scroll changed the viewport")
    step(a, "take")
    await until_lost(a)
    check(
        "[error]" in str(await call("browser_read_page", tabId=tid)),
        "manual control denies reads",
    )
    check(
        "[error]"
        in str(await call("browser_computer", action="left_click", ref=ref, tabId=tid)),
        "manual control denies clicks",
    )
    again = await ready(a)
    check(again["epoch"] != first["epoch"], "control epoch changed")
    check(
        "[error]"
        in str(await call("browser_computer", action="left_click", ref=ref, tabId=tid)),
        "old reference rejected",
    )
    await call("browser_read_page", tabId=tid)
    handoff = asyncio.create_task(call("browser_handoff", tabId=tid))
    await until_lost(a)
    check(not handoff.done(), "browser_handoff suspended")
    await ready(a, tid=tid)
    receipt = await asyncio.wait_for(handoff, 4)
    check("[error]" not in str(receipt), "browser_handoff returned after explicit give")
    step(a, "new")
    await until_lost(a)
    second = await ready(a, other_than=tid)
    check(second["title"].endswith("_0"), "new tab has independent page")
    check(
        "Storage shared" in str(await call("browser_page_text", tabId=second["id"])),
        "same session shares storage",
    )
    step(a, "first")
    await until_lost(a)
    original = await ready(a, tid=tid)
    check(original["title"].endswith("_1"), "tab switch preserved click")
    step(a, "close")
    await asyncio.sleep(1.5)
    step(b, "idle")
    await until_lost(a)
    other = await ready(b)
    check(other["id"] != tid, "second Ginno session has another Chromium tab")
    check(
        "Fresh storage"
        in str(await call("browser_page_text", sid=b, tabId=other["id"])),
        "different sessions have separate storage",
    )
    check(
        "[error]" in str(await call("browser_read_page", sid=b, tabId=tid)),
        "cannot use another session tab ID",
    )
    step(a, "preview")
    await until_lost(b)
    # A is visible under chat B. Neither chat may claim or read it.
    async with asyncio.timeout(8):
        while True:
            result = await conn.rpc(
                a, readiness=True,
                acquire={"request": "a" * 32, "accent": [139, 92, 246],
                         "take": "Take over", "status": "Agent in control"},
            )
            if isinstance(result, dict) and "viewGeneration" in result:
                check(result["state"] == "pane_hidden", "preview blocks automatic control")
                break
            if result == "acquired":
                raise AssertionError("preview granted control")
            await asyncio.sleep(0.1)
    check(await denied(a) and await denied(b), "preview blocks both session readers")
    await ready(b, tid=other["id"])
    step(b, "new")
    await until_lost(b)
    isolated = await ready(b, other_than=other["id"])
    check(
        "Fresh storage"
        in str(await call("browser_page_text", sid=b, tabId=isolated["id"])),
        "new tabs isolate storage when sharing is off",
    )
    returned = await ready(a, tid=tid)
    check(
        returned["title"].split("_")[3] == first["title"].split("_")[3],
        "original document survived session switch",
    )
    step(a, "idle", width=304)
    async with asyncio.timeout(7):
        while (await conn.rpc(a))["title"].split("_")[1] == first["title"].split("_")[
            1
        ]:
            await asyncio.sleep(0.1)
    check(
        "Input confirmed" in str(await call("browser_page_text", tabId=tid)),
        "resize and switch preserved text",
    )
    for op, kind in [
        ("navigate", "Next"),
        ("back", "Start"),
        ("forward", "Next"),
        ("reload", "Next"),
    ]:
        step(a, op, epoch=returned["epoch"], url=origin + "/next")
        await until_lost(a)
        returned = await ready(a, kind, tid=tid)
        check(f"_{kind}_" in returned["title"], op)
    check(
        "Count" in str(await call("browser_read_page", tabId=tid)),
        "refreshed after reload",
    )
    nav = await call("browser_navigate", tabId=tid, url=origin + "/start")
    check(
        "Navigated to:" in str(nav)
        and "Control returned" in str(nav)
        and await denied(a),
        "browser_navigate revokes control",
    )
    previous = await ready(a, tid=tid)
    conn = await rotate()
    check(await denied(a), "replacement runtime did not inherit control")
    returned = await ready(a, tid=tid)
    check(
        returned["epoch"] != previous["epoch"],
        "replacement runtime observes a fresh document",
    )
    check(
        "Fresh storage" in str(await call("browser_page_text", tabId=tid)),
        "replacement runtime has a fresh browser context",
    )
    step(a, "take")
    await until_lost(a)
    # Simulate the production private acquisition with the disposable local
    # fixture only. A wrong tab and a different session must remain untouched.
    step(a, "idle")
    skin = dict(
        request="f" * 32,
        background=False,
        status="Agent in control",
        take="Take over",
        accent=[139, 92, 246],
    )
    check(
        await conn.rpc(b, acquire=skin) == "opening" and await denied(a),
        "private claim does not cross sessions",
    )
    check(
        await conn.rpc(a, acquire=skin, tid=tid + 9) == "changed" and await denied(a),
        "private claim refuses inactive tab",
    )
    check(
        await conn.rpc(a, acquire=skin, tid=tid) == "acquired",
        "preauthorized native control without UI prompt",
    )
    info = await conn.rpc(a)
    check(
        info["controlRequest"] == skin["request"] and info["continuous"] is True,
        "automatic mode bound to native tab and lease",
    )
    step(a, "take")
    await until_lost(a)
    step(a, "idle")
    # Exercise automatic admission using the session's existing local test
    # grant. No real UI, user's settings or consent response is involved.
    from types import SimpleNamespace
    from ginno_runtime import cua_wait, server_shared
    from ginno_runtime.hooks import prepare
    from ginno_runtime.cua_access import Blocked

    peer = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"),
        base_url="ws://127.0.0.1:8787/",
        headers={"origin": "http://127.0.0.1:8787"},
    )
    peers = server_shared._SESSION_WS.setdefault(a, [])
    peers.append(peer)
    server_shared._RUNNING_TURNS[a] = "cef-fixture-turn"

    async def capture():
        call_spec = dict(id="tabs", name="browser_tabs_context", args={})
        return await cua_wait.capture(
            a, [call_spec], {"tabs": prepare.authority(a, None)}, {}, None
        )

    try:
        check(
            await capture() is None and a not in cua_wait.waiting,
            "authorized real host skips chat permission wait",
        )
        check(
            "Fresh storage" in str(await call("browser_page_text", tabId=tid)),
            "automatic acquisition permits reading the approved fixture",
        )
        step(a, "take")
        await until_lost(a)
        try:
            await capture()
        except Blocked as exc:
            check(
                "USER_ACTIVE" in str(exc) and await denied(a),
                "no same-turn reacquisition after takeover",
            )
        else:
            raise AssertionError("same turn reclaimed the user's page")
    finally:
        server_shared._RUNNING_TURNS.pop(a, None)
        peers.remove(peer)
    request_id = "d" * 32
    step(a, "continuous", request=request_id)
    async with asyncio.timeout(10):
        while True:
            try:
                grant = await conn.rpc(a)
                if grant.get("controlRequest") == request_id:
                    break
            except CDPError:
                pass
            await asyncio.sleep(0.08)
    check(grant["continuous"] is True, "explicit handoff bound to native request")
    # An integer 1 looks active in WK, but cannot verify a manual handoff.
    actual = await routing.cdp_backend("embedded").bind_foreground(
        a, "browser_tabs_context", {}
    )
    check(
        actual.control == (request_id, tid, grant["controlEpoch"]),
        "native receipt accepted by runtime with strict boolean type",
    )
    step(a, "idle")
    # Keep the local HTTP fixture on its synthetic test grants. Exercise
    # continuous document replacement and takeover through the actual host.
    check(
        "Count" in str(await call("browser_read_page", tabId=tid)),
        "fresh observation after handoff",
    )
    nav = await call("browser_navigate", tabId=tid, url=origin + "/next")
    continued = await conn.rpc(a)
    if "Navigated to:" not in str(nav):
        raise AssertionError(f"continuous navigation failed: {str(nav)[:220]}")
    check(
        "Navigated to:" in str(nav)
        and continued["url"] == origin + "/next"
        and continued["epoch"] != grant["epoch"]
        and continued["controlEpoch"] == grant["controlEpoch"]
        and continued["controlRequest"] == request_id,
        "new document preserves the authorized tab only",
    )
    # Simulate a delayed post-login return on this disposable site. The
    # production user clicks Give without a new broad approval request.
    check(
        "Count" in str(await call("browser_read_page", tabId=tid)),
        "observe sign-in fixture",
    )
    login = asyncio.create_task(call("browser_handoff", tabId=tid))
    await until_lost(a)
    check(not login.done() and await denied(a), "sign-in suspends all agent access")
    returned_tab = await ready(a, "Next", tid=tid)
    ack = await asyncio.wait_for(login, 6)
    check("[error]" not in str(ack), "user explicitly returned sign-in tab")
    # Renderer's redirect arrives after the tool returned success. Issue the
    # same navigation as the page via the isolated test host, never on a real site.
    await conn.rpc(
        a,
        tid=tid,
        epoch=returned_tab["epoch"],
        url=returned_tab["url"],
        method="Page.navigate",
        params={"url": origin + "/start"},
    )
    async with asyncio.timeout(7):
        while not await conn.rpc(
            a, tid=tid, epoch=returned_tab["epoch"], confirm=origin + "/start"
        ):
            await asyncio.sleep(0.08)
    after_login = await call("browser_computer", action="screenshot", tabId=tid)
    check(
        isinstance(after_login, list)
        and any(
            block.get("type") == "image_url"
            and block["image_url"]["url"].startswith("data:image/jpeg;base64,/9j/")
            for block in after_login
        ),
        "first screenshot after late login redirect",
    )
    fresh = await conn.rpc(a)
    check(
        fresh["continuous"] is True
        and fresh["controlEpoch"] != grant["controlEpoch"]
        and fresh["epoch"] != returned_tab["epoch"],
        "return keeps scope with fresh lease and document",
    )
    check(
        "Count" in str(await call("browser_read_page", tabId=tid)),
        "read page after login redirect",
    )
    step(a, "take")
    await until_lost(a)
    check(await denied(a), "takeover ends automatic control after navigation")
    returned = await ready(a, "Start", tid=tid)
    check(
        returned.get("continuous") is False,
        "manual handoff does not revive old auto mode",
    )
    if https:
        step(a, "navigate", epoch=returned["epoch"], url="https://example.com/")
        await until_lost(a)
        async with asyncio.timeout(17):
            while not await conn.rpc(
                a, tid=tid, epoch=returned["epoch"], confirm="https://example.com/"
            ):
                await asyncio.sleep(0.2)
        check(True, "HTTPS navigation completed")
    step(a, "finish")
