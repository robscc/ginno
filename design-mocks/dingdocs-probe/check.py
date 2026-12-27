from playwright.sync_api import sync_playwright
from urllib.parse import urlsplit
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from html import escape
import re

url = "https://sf-alidocs.dingtalk.com/"


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        if self.path == "/csp":
            import json

            self.send_header(
                "Content-Security-Policy",
                json.load(open("apps/desktop/tauri.conf.json"))["app"]["security"][
                    "csp"
                ],
            )
        self.end_headers()
        child = f'<iframe width="960" height="660" src="{url}"></iframe>'
        self.wfile.write(
            (
                child
                if self.path == "/frame"
                else '<iframe width="1000" height="700" sandbox="allow-scripts" srcdoc="'
                + escape(child)
                + '"></iframe>'
            ).encode()
        )


server = HTTPServer(("127.0.0.1", 0), H)
Thread(target=server.serve_forever, daemon=True).start()


def host(u):
    return urlsplit(u).hostname or "local"


with sync_playwright() as p:
    b = p.chromium.launch()
    print(b.version, flush=True)
    for mode in ("app", "frame", "csp"):
        page = b.new_page()
        errs = set()
        resp = []

        def record(r):
            if r.request.resource_type == "document":
                resp.append(
                    (
                        host(r.url),
                        r.status,
                        r.headers.get("x-frame-options"),
                        re.findall(
                            r"frame-ancestors [^;]+",
                            r.headers.get("content-security-policy", ""),
                        ),
                    )
                )

        def err(msg):
            for k in [
                "frame-ancestors",
                "X-Frame-Options",
                "localStorage",
                "sessionStorage",
                "sandbox",
                "cookie",
                "ERR_",
                "SecurityError",
                "Content Security Policy",
            ]:
                if k.lower() in msg.lower():
                    errs.add(k)

        page.on("response", record)
        page.on("console", lambda m: err(m.text))
        page.on("pageerror", lambda m: err(str(m)))
        try:
            page.goto(
                url
                if mode == "direct"
                else "http://127.0.0.1:%d/%s" % (server.server_port, mode),
                wait_until="commit",
                timeout=13000,
            )
            page.wait_for_timeout(5500)
        except Exception as e:
            err(str(e))
            errs.add(type(e).__name__)
        print(mode, resp[:10], sorted(errs), flush=True)
        for frame in page.frames:
            try:
                print(
                    host(frame.url),
                    frame.evaluate(
                        """()=>({length:document.body?.innerText.length,login:/登录|扫码|sign in|log in/i.test(document.body?.innerText||''),qr:!!document.querySelector('canvas,[class*=qrcode]'),visibleLogin:[...document.querySelectorAll('a,button,[role=button]')].some(e=>e.getBoundingClientRect().width&&/登录|sign in/i.test(e.innerText)),storage:(()=>{try{return typeof window.localStorage}catch(e){return e.name}})(),origin:self.origin,state:document.readyState})"""
                    ),
                    flush=True,
                )
            except Exception:
                print("navigating")
        page.close()
    b.close()
server.shutdown()
