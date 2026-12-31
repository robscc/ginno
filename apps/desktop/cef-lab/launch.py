"""Run the isolated Ginno server, local test origin and Tauri application together."""

import asyncio
import json
import os
import socket
import sys
from pathlib import Path

import uvicorn
from starlette.applications import Starlette
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route
from starlette.staticfiles import StaticFiles

from ginno_runtime import paths, server
from ginno_runtime.api.sessions.crud import CreateSessionRequest, create_session
from ginno_runtime.browser import executor, routing
from pane_backend import PaneBackend, PaneConnection
from smoke import exercise

WEB = Path(__file__).resolve().parents[2] / "web/.ginno-export-ceflab"


async def demo(request):
    if request.url.path not in ("/start", "/next"):
        return Response(status_code=404)
    name = "Start" if request.url.path == "/start" else "Next"
    first_language = (
        request.headers.get("accept-language", "").split(",")[0].split(";")[0]
    )
    if first_language not in {"zh-CN", "zh", "en-US", "en"}:
        first_language = "other"
    return HTMLResponse(
        """<!doctype html><html lang="zh-CN"><meta charset="utf-8"><style>
    :root{color-scheme:light dark}body{font:15px system-ui; margin:22px;overflow-wrap:anywhere}
    h1{font-size:21px}p{line-height:1.6}input,button{font:inherit;padding:8px;box-sizing:border-box;max-width:100%;margin-bottom:12px}
    section{min-height:115vh}output{display:block;margin:8px 0}a{color:LinkText}</style>
    <section><h1>Ginno Browser · PAGE_NAME</h1><small id="storage"></small><br><small id="locale"></small><br>
    <input aria-label="Memo" placeholder="输入测试 / IME" autocomplete="off"><br>
    <div id="receipt" role="status"></div><small id="events"></small>
    <button id="increment">Count</button><output>Counted 0</output>
    <a href="/next">Next page</a><p>在地址栏输入 HTTPS 网址。此实验使用临时会话，请勿输入账号或密码。</p>
    <p>Try typing, scrolling or opening another tab. This lab uses temporary storage.</p></section><p>End</p>
    <script>const token=crypto.getRandomValues(new Uint32Array(1))[0];let n=0;
    function update(){document.title=['CEF',innerWidth,innerHeight,token,'PAGE_NAME',n].join('_')}
    document.getElementById('storage').textContent=localStorage.getItem('lab-test')?'Storage shared':'Fresh storage';
    localStorage.setItem('lab-test','yes');
    const showLocale=()=>document.getElementById('locale').textContent=
      'HTTP=LANG_HEADER JS='+navigator.language+' LIST='+navigator.languages[0];
    showLocale();window.addEventListener('languagechange',showLocale);
    document.querySelector('input').oninput=e=>{document.getElementById('receipt').textContent=e.target.value==='同窗输入'?'Input confirmed':''};
    window.addEventListener('keydown',e=>{if(e.key==='Escape')document.getElementById('events').textContent='Key confirmed'});
    window.addEventListener('scroll',()=>{if(scrollY>0)document.getElementById('events').textContent='Scroll confirmed'});
    window.onresize=update;document.querySelector('button').onclick=()=>{document.querySelector('output').textContent='Counted '+(++n);update()};update()</script></html>""".replace(
            "PAGE_NAME", name
        ).replace("LANG_HEADER", first_language),
        headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors 'none'",
        },
    )


def listener():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    return sock


async def serve(app, sock):
    instance = uvicorn.Server(
        uvicorn.Config(
            app,
            log_level="error",
            lifespan="off",
            proxy_headers=False,
            access_log=False,
        )
    )
    task = asyncio.create_task(instance.serve(sockets=[sock]))
    while not instance.started:
        if task.done():
            await task
            raise RuntimeError("lab server did not start")
        await asyncio.sleep(0.01)
    return instance, task


async def main():
    rehearsal = sys.argv[1:] in (["--handoff"], ["--handoff-test"])
    manual = sys.argv[1:] in (["--manual"], ["--handoff"])
    restore = sys.argv[1:] == ["--restore-test"]
    https = restore or sys.argv[1:] == ["--https"]
    language = sys.argv[1:] == ["--language-test"]
    background = sys.argv[1:] == ["--background-test"]
    layout = sys.argv[1:] == ["--layout"]
    if sys.argv[1:] and not (
        manual or https or layout or language or background or rehearsal
    ):
        raise SystemExit(
            "usage: run.sh [--manual | --https | --restore-test | --language-test | --background-test | --layout | --handoff | --handoff-test]"
        )
    home = paths.home().resolve()
    if (
        home != Path.cwd() / "home/.ginno"
        or any(home.iterdir())
        or not Path.cwd().name.startswith("launch.")
    ):
        raise RuntimeError("Only run with run.sh in a new, isolated lab home")
    # Use a non-routable local model fixture, never import user model settings.
    settings = {
        "providers": {
            "custom": {
                "enabled": True,
                "protocol": "openai-compatible",
                "name": "Lab",
                "api_key": "test-only",
                "base_url": "http://127.0.0.1:1",
                "model": "fixture",
            }
        },
        "default_provider": "custom",
        "browser": {"fallback_profile_mode": "auto"},
    }
    if rehearsal or language:
        settings["language"] = "zh-CN"
    paths.settings_path().write_text(json.dumps(settings))
    ui = listener()
    port = ui.getsockname()[1]
    os.environ["GINNO_RUNTIME_PORT"] = str(port)
    fixture = listener()
    origin = f"http://127.0.0.1:{fixture.getsockname()[1]}"
    state = {}
    local, child = socket.socketpair()
    reader, writer = await asyncio.open_connection(sock=local, limit=10 * 1024 * 1024)
    conn = PaneConnection(reader, writer)
    routing.install_embedded(PaneBackend(conn))
    ids = []
    for suffix in ("接管体验",) if rehearsal else ("A", "B"):
        result = await create_session(
            CreateSessionRequest(
                project_slug="default", workspace=str(home), title=f"Browser · {suffix}"
            )
        )
        if not result.get("ok"):
            raise RuntimeError("isolated session unavailable")
        ids.append(result["id"])
    state["session"] = ids[-1]

    def step():
        return (
            JSONResponse(state, headers={"Cache-Control": "no-store"})
            if not manual
            else Response(status_code=404)
        )

    async def router(scope, receive, send):
        headers = dict(scope["headers"])
        host = f"127.0.0.1:{port}".encode()
        path = scope["path"]
        if (
            headers.get(b"host") != host
            or headers.get(b"origin") not in (None, b"http://" + host)
            or headers.get(b"sec-fetch-site") not in (None, b"same-origin", b"none")
            or path.startswith("/extension")
        ):
            if scope["type"] == "websocket":
                return await send({"type": "websocket.close", "code": 1008})
            return await Response(status_code=403)(scope, receive, send)
        if path == "/__lab/step":
            return await step()(scope, receive, send)
        if path.startswith("/api/"):
            return await server.app(scope, receive, send)
        return await web(scope, receive, send)

    web = StaticFiles(directory=WEB, html=True)
    servers = []
    proc = runner = spare = next_child = None
    test_store = None
    fixture_page = demo
    if rehearsal:
        from handoff_demo import postcard, rehearse

        fixture_page = postcard
    try:
        servers.append(
            await serve(
                Starlette(routes=[Route("/{path:path}", fixture_page)]), fixture
            )
        )
        servers.append(await serve(router, ui))
        if layout:
            from check_layout import verify_layout

            # Exercise the real connector WebSocket without giving this headless
            # browser any native browser authority.
            from ginno_runtime.connectors.events import connector_events

            loop = asyncio.get_running_loop()

            def reveal(sid):
                loop.call_soon_threadsafe(
                    connector_events().emit, "browser_reveal", {"sessionId": sid}
                )

            await asyncio.to_thread(
                verify_layout, f"http://127.0.0.1:{port}/", ids[0], ids[1], reveal
            )
            return
        env = dict(
            os.environ,
            LAB_PORT=str(port),
            LAB_FIXTURE=origin,
            LAB_FD=str(child.fileno()),
            LAB_INITIAL_SESSION=ids[-1],
        )
        if background:
            env["LAB_BACKGROUND"] = "1"
        if language:
            env["LAB_LANGUAGE"] = "1"
        if https:
            env["LAB_HTTPS"] = "1"
        if restore:
            import platform

            if int(platform.mac_ver()[0].split(".")[0]) < 14:
                raise RuntimeError("a dedicated WK test data store requires macOS 14+")
            test_store = env["LAB_RESTORE_STORE"] = ids[-1]
        if rehearsal:
            env["LAB_HANDOFF"] = "1"
        inherited = [child.fileno()]
        if not manual and not rehearsal and not restore:
            spare, next_child = socket.socketpair()
            env["LAB_NEXT_FD"] = str(next_child.fileno())
            inherited.append(next_child.fileno())
        proc = await asyncio.create_subprocess_exec(
            "./PaneLab.app/Contents/MacOS/PaneLab",
            *(["--manual"] if manual else []),
            pass_fds=inherited,
            env=env,
        )
        child.close()
        if next_child is not None:
            next_child.close()
        if rehearsal:
            runner = asyncio.create_task(
                rehearse(conn, ids[-1], origin, None if manual else state)
            )
            wait = asyncio.create_task(proc.wait())
            done, _ = await asyncio.wait(
                [runner, wait], return_when=asyncio.FIRST_COMPLETED
            )
            if runner in done:
                await runner
            elif not manual:
                raise RuntimeError("handoff demo closed before the final receipt")
            code = await asyncio.wait_for(wait, 10)
        elif restore:
            # Two independent real Tauri/CEF processes with one WK data store,
            # the same UI origin and an isolated test runtime. No restore URL
            # or tab list is injected on the second launch.
            from ginno_runtime.browser.cdp import CDPError

            sid = ids[-1]
            target = "https://example.com/"

            async def loaded(tid, url):
                async with asyncio.timeout(35):
                    while True:
                        try:
                            if await conn.rpc(sid, tid=tid, epoch=0, confirm=url):
                                return
                        except (CDPError, TimeoutError):
                            pass
                        await asyncio.sleep(0.1)

            state.update(op="new")
            await loaded(2, origin + "/start")
            state.update(op="navigate", url=target)
            await loaded(2, target)
            state.clear()
            state.update(session=sid, op="idle")
            await asyncio.sleep(1)
            state.update(op="finish")
            assert await asyncio.wait_for(proc.wait(), 12) == 0
            print("first host stopped with second tab selected", flush=True)
            await conn.close()
            local, child = socket.socketpair()
            streams = await asyncio.open_connection(sock=local, limit=10 * 1024 * 1024)
            conn = PaneConnection(*streams)
            routing.install_embedded(PaneBackend(conn))
            state.update(op="idle")
            env.update(LAB_FD=str(child.fileno()))
            proc = await asyncio.create_subprocess_exec(
                "./PaneLab.app/Contents/MacOS/PaneLab",
                pass_fds=[child.fileno()],
                env=env,
            )
            child.close()
            try:
                await loaded(2, target)
                try:
                    await conn.rpc(sid)
                except CDPError:
                    print(
                        "second host restored active HTTPS tab without browser control PASS",
                        flush=True,
                    )
                else:
                    raise AssertionError("restored a previous grant")
            finally:
                state.update(op="finish")
                code = await asyncio.wait_for(proc.wait(), 12)
        elif manual:
            code = await proc.wait()
        else:
            async with asyncio.timeout(100):

                async def rotate():
                    nonlocal conn
                    await conn.close()
                    streams = await asyncio.open_connection(
                        sock=spare, limit=10 * 1024 * 1024
                    )
                    conn = PaneConnection(*streams)
                    routing.install_embedded(PaneBackend(conn))
                    return conn

                await exercise(
                    conn,
                    ids,
                    state,
                    origin,
                    https,
                    rotate,
                    language=language,
                    background=background,
                )
                code = await proc.wait()
        if code:
            raise RuntimeError(f"lab exited with {code}")
        if not manual:
            print("CEF lab PASS", flush=True)
    finally:
        child.close()
        if not manual:
            for log in Path.cwd().glob("ginno-web-*/probe.log"):
                for line in log.read_text(errors="replace").splitlines():
                    if "FATAL" in line:
                        print(line[:240], file=sys.stderr)
        if runner:
            runner.cancel()
            await asyncio.gather(runner, return_exceptions=True)
        routing.install_embedded(None)
        if executor._profile_backend is not None:
            await executor._profile_backend.shutdown()
        await conn.close()
        if next_child is not None:
            next_child.close()
            spare.close()
        if proc and proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), 7)
            except TimeoutError:
                proc.kill()
                await proc.wait()
        for instance, _ in servers:
            instance.should_exit = True
        for _, task in servers:
            await task
        if test_store:
            cleanup = await asyncio.create_subprocess_exec(
                "./PaneLab.app/Contents/MacOS/PaneLab",
                env=dict(
                    os.environ,
                    LAB_CLEAR_STORE="1",
                    LAB_INITIAL_SESSION=test_store,
                    LAB_RESTORE_STORE=test_store,
                ),
            )
            try:
                rc = await asyncio.wait_for(cleanup.wait(), 12)
            finally:
                if cleanup.returncode is None:
                    cleanup.kill()
                    await cleanup.wait()
            if rc:
                raise RuntimeError(
                    f"could not remove the temporary WK website store ({rc})"
                )


if __name__ == "__main__":
    asyncio.run(main())
