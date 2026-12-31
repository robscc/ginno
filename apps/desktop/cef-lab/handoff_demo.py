"""Local, user-started handoff demo, with the same native bridge as the lab."""

import asyncio
import re
import secrets
from pathlib import Path

from starlette.responses import HTMLResponse, Response

from ginno_runtime.browser.cdp import CDPError
from ginno_runtime.cua_access import access
from ginno_runtime.tools.browser_tools import build_browser_tools
from pane_backend import Selection, demo_selection


async def postcard(request):
    if request.url.path != "/start":
        return Response(status_code=404)
    html = Path(__file__).with_name("handoff.html").read_text(encoding="utf-8")
    return HTMLResponse(
        html.replace("__DOC__", secrets.token_hex(12)),
        headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
        },
    )


class Interrupted(Exception):
    pass


async def rehearse(conn, sid, origin, test):
    """Wait for the trusted `give` toolbar action. A denied read never starts a turn."""
    tools = {t.name: t for t in build_browser_tools(sid)}
    page = origin + "/start"
    previous = None

    async def current():
        try:
            info = await conn.rpc(sid)
        except (CDPError, TimeoutError):
            return None
        return info if not info["loading"] and info["url"] == page else None

    async def click(info, labels, target):
        sel = Selection(sid, info["id"], info["epoch"], page)
        token = demo_selection.set(sel)
        try:
            tree = await tools["browser_read_page"].ainvoke(
                {"tabId": sel.tid, "filter": "interactive"}
            )
            refs = [
                m[1]
                for m in re.finditer(
                    r'^ *\[(ref_\d+)\] button "([^"]+)"', str(tree), re.M
                )
                if m[2] in labels
            ]
            if len(refs) != 1:
                raise Interrupted
            # Leave enough time for the user to see the pulse and take over mid-step.
            await asyncio.sleep(0.3 if test is not None else 4.0)
            result = await tools["browser_computer"].ainvoke(
                {"action": "left_click", "ref": refs[0], "tabId": sel.tid}
            )
            if "Clicked" not in str(result):
                raise Interrupted
            for _ in range(18):
                now = await current()
                if not now or (now["id"], now["epoch"]) != (sel.tid, sel.epoch):
                    raise Interrupted
                if now["title"] == target:
                    return
                await asyncio.sleep(0.08)
            raise Interrupted
        finally:
            demo_selection.reset(token)

    async def handoff(info):
        sel = Selection(sid, info["id"], info["epoch"], page)
        token = demo_selection.set(sel)
        waiting = asyncio.create_task(
            tools["browser_handoff"].ainvoke(
                {"tabId": sel.tid, "note": "请在本地明信片上写一句测试留言。"}
            )
        )
        demo_selection.reset(token)
        try:
            if test is not None:
                async with asyncio.timeout(5):
                    while await current():
                        await asyncio.sleep(0.06)
                await asyncio.sleep(0.5)
                if waiting.done() or await current():
                    raise AssertionError("handoff did not hold")
                print("verified handoff suspended and access withheld", flush=True)
                test["op"] = "give"
            result = await waiting
            if "[error]" in str(result):
                raise Interrupted
            resumed = await current()
            if (
                not resumed
                or resumed["epoch"] == sel.epoch
                or resumed["id"] != sel.tid
                or resumed["title"] != info["title"]
            ):
                raise Interrupted
            print("handoff: resumed on original page", flush=True)
            return resumed
        finally:
            if not waiting.done():
                waiting.cancel()
                await asyncio.gather(waiting, return_exceptions=True)

    if test is not None:
        test["op"] = "give"
    print("handoff: ready for a local postcard", flush=True)
    while not conn.closed:
        await asyncio.sleep(0.2)
        info = await current()
        if not info or info["epoch"] == previous:
            continue
        previous = info["epoch"]
        match = re.fullmatch(
            r"(Postcard-[a-f0-9]{24}-)(blank|note|done)", info["title"]
        )
        if not match:
            continue
        doc, state = match.groups()
        if test is not None:
            test["op"] = "idle"
        # This one-page lab has a fresh session and a fresh loopback origin.
        # Scope the disposable test policy to that page's origin only after
        # native control has been given. Never touch global or saved grants.
        store = access()
        store.sessions[sid] = {"embedded", "embedded|" + origin}
        try:
            if state == "blank":
                print("handoff: preparing postcard", flush=True)
                await click(info, {"选用海岸图案"}, doc + "note")
                info = {**info, "title": doc + "note"}
                print("handoff: waiting for the user", flush=True)
                info = await handoff(info)
                previous = info["epoch"]
            if state != "done":
                await click(info, {"生成明信片", "使用默认留言生成"}, doc + "done")
                print("handoff: preview confirmed", flush=True)
        except (Interrupted, CDPError, TimeoutError):
            if test is not None:
                raise
            print("handoff: interrupted, waiting for explicit control", flush=True)
        finally:
            store.sessions.pop(sid, None)
            # Release only this exact lease. Never override a newer user action.
            try:
                await conn.rpc(
                    sid, tid=info["id"], epoch=info["epoch"], url=page, method="handoff"
                )
            except (CDPError, TimeoutError, OSError):
                pass
        if test is not None:
            if await current():
                raise AssertionError("control not released")
            print("verified preview complete and control returned", flush=True)
            test["op"] = "finish"
            return
