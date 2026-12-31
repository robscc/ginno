"""Browser tools (browser-companion-extension-design.md §4).

The gateway binds the browser choice to the calling session. Auto prefers an
installed embedded host, otherwise uses the extension and falls back to the
dedicated Chrome profile per ``fallback_profile_mode``. Tool schemas
embed their own usage guidance (设计 §4 — guidance lives in the schema, not
the system prompt).

Builtin contract: never raise — failures degrade to ``[error] …`` results.
Screenshots return ``[text, image_url]`` content blocks (vision input for the
model; ``graph.strip_old_images`` preserves the ToolMessage class when
trimming old ones).
"""

from __future__ import annotations

import asyncio
import time
from functools import partial, wraps
from pathlib import Path
from typing import Any

from langchain_core.tools import tool

from ..browser.dispatch import active, guarded
from ..browser.access import authorize, origin
from ..browser import activity, owned_tabs, routing
from ..browser.cdp import CDPError
from ..browser.config import load_browser_config
from ..browser.executor import get_profile_backend, single_run_js
from ..browser.relay import RelayError, RelayRejected, invoke_tool, relay_state
from ..lang import t
from .action_evidence import DISPATCHED, MISMATCH, REJECTED, TIMEOUT, UNKNOWN

BROWSER_TOOL_NAMES = (
    "browser_computer", "browser_read_page", "browser_find",
    "browser_form_input", "browser_navigate", "browser_page_text",
    "browser_js", "browser_console", "browser_network",
    "browser_file_upload", "browser_resize_window", "browser_tabs_context",
    "browser_tabs_create", "browser_tabs_close", "browser_handoff",
    "browser_stop",
)

_COMPUTER_ACTIONS = (
    "left_click", "right_click", "double_click", "triple_click", "type",
    "screenshot", "zoom", "scroll", "scroll_to", "hover", "left_click_drag",
    "key", "wait",
)

# One signal per in-flight CDP action. A stop in one chat must never poison
# future calls or interrupt a different session using the same backend.
_input_signals: dict[str, set[asyncio.Event]] = {}

# handoff release event (browser_handoff blocks on it; the Connectors UI
# "已接管/继续" button sets it via api/connectors)
_handoff_owners: dict[str, str | None] = {}
_handoff_events: dict[str, asyncio.Event] = {}


def _fallback_note(cfg) -> str:
    mode = cfg.fallback_profile_mode
    if mode == "off":
        return t(
            "[error] The browser extension is not connected and the fallback "
            "browser instance is disabled (fallback=off). Ask the user to "
            "install the extension or enable the fallback instance on the "
            "Connectors page.",
            "[error] 浏览器扩展未连接,且备用浏览器实例已关闭(fallback=off)。"
            "请让用户在 连接器 页面安装扩展或启用备用实例。")
    return ""


def _err(prefix: str, e: Exception) -> str:
    msg = getattr(e, "message", None) or str(e)
    return f"[error] {prefix}: {msg}"


def _ext_result_to_content(res: dict) -> Any:
    """Relay (MCP-style) result → tool return value (str or content blocks)."""
    blocks = res.get("content") or []
    texts, images = [], []
    for b in blocks:
        if not isinstance(b, dict):
            continue
        if b.get("type") == "text":
            texts.append(b.get("text", ""))
        elif b.get("type") == "image" and b.get("data"):
            images.append({
                "type": "image_url",
                "image_url": {"url": f"data:{b.get('mimeType', 'image/jpeg')}"
                                     f";base64,{b['data']}"},
            })
    if not images:
        return "\n".join(t for t in texts if t)
    return [{"type": "text", "text": "\n".join(t for t in texts if t)}] + images


def _shot_blocks(data_b64: str, note: str) -> Any:
    return [
        {"type": "text", "text": note},
        {"type": "image_url",
         "image_url": {"url": f"data:image/jpeg;base64,{data_b64}"}},
    ]


def browser_mutates(name: str, args: dict) -> bool:
    """Conservative dispatch policy. This does not grant permission."""
    if name == "browser_computer":
        return args.get("action") not in ("screenshot", "zoom", "wait")
    if name in ("browser_console", "browser_network"):
        return bool(args.get("clear"))
    return name not in ("browser_read_page", "browser_find", "browser_page_text", "browser_tabs_context")


def _action_tool(fn):
    @wraps(fn)
    async def receipt(*args, **kwargs):
        result = await fn(*args, **kwargs)
        if isinstance(result, tuple):
            return result
        # Early validation / domain guard exits. Gateway action results are tuples.
        if browser_mutates(fn.__name__, kwargs):
            return result, REJECTED
        return result, None

    return tool(response_format="content_and_artifact")(receipt)


async def _dispatch(tool_name: str, args: dict, slow: bool = False, *, owner: str | None = None) -> Any:
    if not browser_mutates(tool_name, args):
        return await _route(tool_name, args, slow, mutation=False, owner=owner)
    try:
        return await _route(tool_name, args, slow, mutation=True, owner=owner)
    except RelayRejected as exc:
        return _err(tool_name, exc), REJECTED.rejection(exc)
    except Exception as exc:
        evidence = TIMEOUT if isinstance(exc, TimeoutError) else UNKNOWN
        note = t("Outcome unknown. Inspect before acting. Do not replay.",
                 "结果不确定，请重新观测，禁止自动重放。")
        return f"{_err(tool_name, exc)} {note}", evidence.rejection(exc)


async def _route(tool_name: str, args: dict, slow: bool, *, mutation: bool, owner: str | None = None) -> Any:
    """Use the session selection; only Auto may fall back after a read failure."""
    cfg = load_browser_config()
    reg_state = relay_state()
    tid = args.get("tabId")
    if tool_name not in BROWSER_TOOL_NAMES:
        raise RelayRejected("APP_APPROVAL_UNAVAILABLE")
    preference = routing.get(owner)
    backend_name = preference.resolve(reg_state.connected)
    if tool_name == "browser_tabs_close":
        frame = await authorize(owner, tool_name, args, backend_name)
        owned_tabs.require_owned(owner, f"{backend_name}:{tid}")
        async def close():
            return await owned_tabs.close_owned(owner, f"{backend_name}:{tid}"), DISPATCHED
        return await activity.run(backend_name, owner, tool_name, args, True, partial(guarded, frame, args, close))
    if backend_name == "extension":
        owned_tabs.check(f"extension:{tid}")

        frame = await authorize(owner, tool_name, args, backend_name)
        async def extension():
            ws = reg_state.ws
            command = {**args, "text": single_run_js(args["text"])} if tool_name == "browser_js" else args
            res = await invoke_tool(tool_name, command, slow=slow, before_send=active.get() or frame.before_send)
            if tool_name == "browser_read_page" and args.get("snapshot"):
                from .read_snapshot import Page

                blocks = res.get("content")
                if (res.get("isError") or not isinstance(blocks, list) or len(blocks) != 1
                        or not isinstance(blocks[0], dict) or reg_state.ws is not ws):
                    return None
                block = blocks[0]
                if (block.get("type") != "text" or not isinstance(block.get("text"), str)
                        or not isinstance(block.get("pageKey"), str) or not block["pageKey"]):
                    return None
                return Page(block["text"], ("extension", id(ws), reg_state.connected_at,
                                             block["pageKey"]), block.get("truncated"))
            content = _ext_result_to_content(res)
            if not mutation:
                if res.get("isError"):
                    raise RelayRejected(content)
                return content
            if res.get("isError") or not res.get("content"):
                return content or "[error] Empty extension response", UNKNOWN.with_foreground(res)
            if tool_name == "browser_tabs_create":
                owned_tabs.created(owner, content, relay=reg_state, ws=ws, invoke=invoke_tool)
            return content, DISPATCHED.with_foreground(res)
        try:
            return await activity.run("extension", owner, tool_name, args, mutation,
                                      partial(guarded, frame, args, extension) if mutation else extension)
        except RelayRejected:
            raise
        except RelayError as e:
            if (mutation or preference.backend != "auto" or not _looks_recoverable(e)
                    or routing.get(owner) != preference):
                raise
            backend_name = "profile"
    if backend_name == "profile" and cfg.fallback_profile_mode == "off":
        raise RelayRejected(_fallback_note(cfg))
    try:
        args.pop("expectedOrigin", None)
        args.pop("expectedRevision", None)
        frame = await authorize(owner, tool_name, args, backend_name)
        if tool_name == "browser_navigate" and args.get("url") not in ("back", "forward"):
            _normalize_url((args.get("url") or "").strip())
    except (CDPError, ValueError, OSError) as exc:
        return _err(tool_name, exc), REJECTED.rejection(exc)
    if backend_name == "profile" and preference.backend == "auto" and cfg.fallback_profile_mode == "ask":
        # 「提示一次」(设计 §3):首降提示,经事件通道出 toast;工具照常执行
        # —— 不阻塞 agent,用户知情后可在连接器页改 off/auto。
        _emit_event("browser_fallback_used", {
            "tool": tool_name,
            "hint": t(
                "Extension unavailable. Using the separate Chrome profile "
                "(change this in Connectors settings).",
                "扩展不可用，已使用独立 Chrome（可在连接器设置中更改）。"),
        })
    owned_tabs.check(f"{backend_name}:{tid}")
    backend = routing.cdp_backend(backend_name)
    backend.cfg = cfg
    try:
        if not mutation and tid is not None and hasattr(backend, "ensure_running"):
            await backend.ensure_running()
        run = partial(_profile_run, backend, tool_name, args)
        out = await activity.run(backend_name, owner, tool_name, args, mutation,
                                 partial(guarded, frame, args, run) if mutation else run)
        if tool_name == "browser_tabs_create":
            owned_tabs.created(owner, out, profile=backend)
    except RelayRejected:
        raise
    except Exception:
        # 状态上抛给连接器卡片,但异常继续走 never-raise 之外的真实路径
        if backend_name == "profile":
            _report_profile("error", t("B-track execution failed", "B 轨执行失败"))
        raise
    if backend_name == "profile":
        _report_profile("connected", t("Running", "运行中"))
    if not mutation or isinstance(out, tuple):
        return out
    return out, DISPATCHED


def _emit_event(type_: str, data: dict) -> None:
    try:
        from ..connectors.events import connector_events

        connector_events().emit(type_, data)
    except Exception:  # noqa: BLE001 — 事件绝不影响工具执行
        pass


_ACTION_TOOLS = {
    "browser_computer", "browser_form_input", "browser_js", "browser_tabs_create",
    "browser_file_upload", "browser_navigate", "browser_tabs_close", "browser_resize_window",
}


def _report_profile(status: str, detail: str) -> None:
    try:
        from ..connectors import registry as _reg
        _reg.registry().report("browser-profile", status, detail,
                               extra=({"idle": True} if status == "disconnected" else {}))
    except Exception:  # noqa: BLE001 — 状态上报绝不影响工具执行
        pass


def _looks_recoverable(e: RelayError) -> bool:
    """Only fall to B 轨 on transport-level failures; real tool errors
    (the extension answered with an error) must surface as-is."""
    msg = str(e)
    # 词表是双语对 (en, zh)：RelayError 文案经 t() 双语化后，任一 locale 的
    # 传输层错误都必须仍被判为可恢复并落到 B 轨——两份关键词都要匹配。
    return any(en in msg or zh in msg for en, zh in (
        ("not connected", "未连接"),
        ("queue full", "队列已满"),
        ("Failed to send to extension", "发送到扩展失败"),
        ("timed out", "执行超时"),
    ))


async def _profile_run(b, name: str, a: dict) -> Any:
    """Map a tool invocation onto the ProfileBackend (B 轨)."""
    tid = a.get("tabId") or 0
    if name == "browser_computer":
        action = a.get("action", "")
        mods = _parse_modifiers(a.get("modifiers"))
        if a.get("ref") and action in (
                "left_click", "right_click", "double_click", "triple_click",
                "hover", "scroll_to"):
            if action == "scroll_to":
                c = await b.scroll_to(tid, a["ref"])
                return f"Scrolled to {a['ref']} at ({round(c['x'])}, {round(c['y'])})"
            c = await b.resolve_ref_coords(tid, a["ref"])
            a = {**a, "coordinate": [c["x"], c["y"]]}
        if action in ("left_click", "right_click", "double_click", "triple_click"):
            c = a.get("coordinate") or []
            await b.click(tid, action, c[0], c[1], mods)
            label = {"left_click": "Clicked", "right_click": "Right-clicked",
                     "double_click": "Double-clicked",
                     "triple_click": "Triple-clicked"}[action]
            return f"{label} at ({round(c[0])}, {round(c[1])})"
        if action == "hover":
            c = a.get("coordinate") or []
            await b.hover(tid, c[0], c[1])
            return f"Hovered at ({round(c[0])}, {round(c[1])})"
        if action == "left_click_drag":
            s, e = a.get("start_coordinate") or [], a.get("coordinate") or []
            await b.drag(tid, s[0], s[1], e[0], e[1], mods)
            return f"Dragged from ({round(s[0])},{round(s[1])}) to ({round(e[0])},{round(e[1])})"
        if action in ("type", "key"):
            ticket = activity.current_ticket()
            owner = ticket.session if ticket else ""
            signals = _input_signals.setdefault(owner, set())
            stop = asyncio.Event()
            signals.add(stop)
            try:
                if action == "type":
                    r = await b.type_text(tid, a.get("text", ""), stop_check=stop.is_set)
                    if r["typed"] != len(a.get("text", "")):
                        raise CDPError("Typing interrupted")
                    return f"Typed {r['typed']} characters"
                r = await b.press_key(tid, a.get("text", ""), a.get("repeat", 1), stop_check=stop.is_set)
                if r["repeat"] != a.get("repeat", 1):
                    raise CDPError("Key sequence interrupted")
                extra = f" ({r['repeat']}x)" if r["repeat"] > 1 else ""
                return f"Pressed key: {r['pressed']}" + extra
            finally:
                signals.discard(stop)
                if not signals:
                    _input_signals.pop(owner, None)
        if action == "scroll":
            r = await b.scroll(tid, a.get("scroll_direction", "down"),
                               a.get("scroll_amount", 3),
                               *(a.get("coordinate") or [640, 360]))
            return f"Scrolled {r['scrolled']} x{r['amount']}"
        if action == "screenshot":
            r = await b.screenshot(tid, a.get("quality", "low"))
            return _shot_blocks(r["data"], r["note"])
        if action == "zoom":
            r = await b.screenshot(tid, a.get("quality", "medium"),
                                   region=a.get("region"))
            return _shot_blocks(r["data"], r["note"])
        if action == "wait":
            await asyncio.sleep(min(a.get("duration", 1.0), 10.0))
            return f"Waited {a.get('duration', 1.0)}s"
        raise CDPError(t(
            f'Unknown computer action "{action}". Valid: {", ".join(_COMPUTER_ACTIONS)}',
            f'未知的 computer action "{action}"。可选:{", ".join(_COMPUTER_ACTIONS)}'))
    if name == "browser_read_page":
        if a.get("snapshot"):
            from .read_snapshot import Page

            tab = await b._tab(tid)

            async def identity():
                frame = (await tab.cmd("Page.getFrameTree"))["frameTree"]["frame"]
                return (getattr(b, "name", "profile"), tab.session_id, frame["loaderId"], frame["url"], frame.get("urlFragment"))

            before = await identity()
        out = await b.read_page(tid, a.get("filter", "all"),
                                a.get("depth", 15), a.get("max_chars", 50000),
                                a.get("ref_id"))
        if isinstance(out, dict) and out.get("error"):
            raise CDPError(out["error"])
        if a.get("snapshot"):
            if b.tabs.get(tid) is not tab or not before[2] or before != await identity():
                return None
            return Page(out["tree"], before, out.get("truncated"))
        return out["tree"]
    if name == "browser_find":
        out = await b.find_elements(tid, a.get("query", ""), a.get("max_results", 20))
        rows = out.get("results", [])
        if not rows:
            return t(
                f"[find] No elements matching {a.get('query')!r}. Note that find "
                "matches literally — use words that actually appear on the page, "
                "or browse directly with browser_read_page.",
                f"[find] 没有匹配 {a.get('query')!r} 的元素。注意 find 只做字面"
                "匹配——换用页面上实际出现的词,或用 browser_read_page 直接浏览。")
        return "[find] " + a.get("query", "") + "\n" + "\n".join(
            f'[{r["ref"]}] {r["role"]} "{r["text"]}" (score {r["score"]})'
            for r in rows)
    if name == "browser_form_input":
        out = await b.form_input(tid, a.get("ref", ""), a.get("value"))
        if not out.get("success"):
            raise CDPError(out.get("error", t("form_input failed", "form_input 失败")))
        return f'Filled {a.get("ref")} (field: {out.get("fieldName")})'
    if name == "browser_navigate":
        url = (a.get("url") or "").strip()
        force = bool(a.get("force"))
        if url in ("back", "forward"):
            info = await b.history(tid, url)
            return (f"Navigated {url} to: {info.get('url', '')}\n"
                    f"Title: {info.get('title', '')}")
        url = _normalize_url(url)
        r = await b.navigate(tid, url, force=force)
        if r.get("handled") and not r.get("accepted"):
            return t(
                "[error] The page's beforeunload handler blocked the navigation "
                "(unsaved changes were kept under the default policy). To "
                "discard them, retry with force=true.",
                "[error] 页面的 beforeunload 处理器拦下了导航(有未保存的更改,"
                "已按默认策略保留)。确认要丢弃更改请带 force=true 重试。"), MISMATCH
        if getattr(b, "name", None) == "embedded":
            if r.get("continuous"):
                return (f"Navigated to: {r['url']}\nDuration: {r['durationS']}s\n"
                        "[embedded] The user authorized this tab. Observe the new document before acting.")
            return (f"Navigated to: {r['url']}\nDuration: {r['durationS']}s\n"
                    "[embedded] Control returned to the user. Wait for them to give control "
                    "again before observing the new document.")
        redir = "" if r["url"] == url else f" (redirected from {url})"
        return (f"Navigated to: {r['url']}{redir}\nTitle: {r['title']}\n"
                f"Duration: {r['durationS']}s")
    if name == "browser_page_text":
        out = await b.page_text(tid, a.get("max_chars", 50000))
        if out.get("error"):
            raise CDPError(out["error"])
        title, url = out.get("title", ""), out.get("url", "")
        return f"Title: {title}\nURL: {url}\n\n{out.get('content', '')}"
    if name == "browser_js":
        val = await b.eval_js(tid, a.get("text", ""))
        if val is None:
            return "undefined"
        if isinstance(val, str):
            return val
        from ginno_runtime import jsonx as _json
        return _json.dumps(val, ensure_ascii=False, indent=2)
    if name == "browser_console":
        rows = await b.console_messages(tid, a.get("pattern"),
                                        bool(a.get("onlyErrors")),
                                        a.get("limit", 100))
        if a.get("clear"):
            await b.clear_console(tid)
        if not rows:
            return "No console messages recorded"
        import datetime
        lines = []
        for r in rows:
            ts = datetime.datetime.fromtimestamp(
                r["timestamp"] / 1000).strftime("%H:%M:%S")
            lines.append(f'[{ts}] [{r["type"].upper():<9}] {r["args"]}')
        suffix = ", buffer cleared" if a.get("clear") else ""
        return f"Console messages ({len(rows)}{suffix}):\n\n" + "\n".join(lines)
    if name == "browser_network":
        rows = await b.network_requests(tid, a.get("urlPattern"),
                                        a.get("limit", 100))
        if a.get("clear"):
            await b.clear_network(tid)
        if not rows:
            return "No network requests recorded"
        lines = [f'{r["method"]:<4} {str(r["status"] or "pending"):>7} '
                 f'[{str(r["type"])[:10]:<10}] {r["url"]}' for r in rows]
        suffix = ", buffer cleared" if a.get("clear") else ""
        return f"Network requests ({len(rows)}{suffix}):\n\n" + "\n".join(lines)
    if name == "browser_file_upload":
        paths = a.get("paths") or []
        out = await b.file_upload(tid, a.get("ref", ""), paths,
                                  trigger_ref=a.get("triggerRef"))
        files = ", ".join(f"{f['name']} ({f['size']}B)" for f in out.get("files", []))
        return t(
            f"Files selected at browser level: {files}\n"
            "(If the page's upload/attach flow did not consume the files, use "
            "browser_network to check the upload requests and confirm.)",
            f"Files selected at browser level: {files}\n"
            f"(若页面的上传/附件流程未消费文件,可用 browser_network 查看上传请求确认。)")
    if name == "browser_resize_window":
        await b.resize_window(tid, a.get("width", 1280), a.get("height", 800))
        return f"Resized window to {a.get('width')}x{a.get('height')}"
    if name == "browser_tabs_context":
        rows = await b.tabs_context()
        if not rows:
            return t("No tabs are open. Create one with browser_tabs_create.",
                     "当前没有打开的标签页。用 browser_tabs_create 新开一个。")
        # Backend discovery grants no access to titles, query strings or paths.
        labels = []
        for row in rows:
            try:
                site = origin(row.get("url") or "")
            except ValueError:
                site = "[restricted]"
            labels.append(f'- tabId={row["tabId"]} {site}')
        listing = "[tabs]\n" + "\n".join(labels)
        if getattr(b, "name", None) == "embedded":
            return listing + "\n[embedded] Use this tab for HTTPS. The user manages tabs in the toolbar."
        return listing
    if name == "browser_tabs_create":
        r = await b.new_tab(a.get("url") or "about:blank")
        return f'Created tab tabId={r["tabId"]}'
    raise CDPError(t(f"Unimplemented browser tool: {name}", f"未实现的浏览器工具: {name}"))


def _parse_modifiers(spec: str | None) -> int:
    if not spec:
        return 0
    out = 0
    for part in spec.lower().split("+"):
        out |= {"alt": 1, "ctrl": 2, "control": 2, "meta": 4, "cmd": 4,
                "command": 4, "shift": 8, "win": 4, "windows": 4}.get(part.strip(), 0)
    return out


def _normalize_url(url: str) -> str:
    if not url:
        raise CDPError(t("url must not be empty", "url 不能为空"))
    import re
    if re.match(r"^[a-z][a-z0-9+.-]*:", url, re.I):
        u = url
    else:
        u = "https://" + url
    if u.startswith(("chrome://", "chrome-extension://", "devtools://",
                     "view-source:", "javascript:", "edge://", "about:")
            ) and u != "about:blank":
        raise CDPError(f"Blocked URL: {u}")
    return u


def _sensitive_guard(cfg, url: str) -> str | None:
    d = cfg.sensitive_match(url)
    if not d:
        return None
    # 用户在 连接器 页面确认过的域名放行(connector config confirmed_domains)
    try:
        from ..connectors import registry as _reg
        confirmed = _reg.registry().read_config("chrome-extension").get(
            "confirmed_domains") or []
    except Exception:  # noqa: BLE001
        confirmed = []
    if d in confirmed:
        return None
    return t(
        f"[error] This site ({d}) is on the protected-domains list (payments/"
        "email/cloud consoles); browser actions there require user "
        "confirmation. Use ask_user to get the user's explicit consent; after "
        "the user adds the domain under Connectors → Chrome Browser Extension "
        f"→ Config → Protected-domain confirmation, retry with {d}.",
        f"[error] 该站点({d})在受保护域名列表中(支付/邮箱/云控制台),"
        "浏览器动作需要用户确认。请用 ask_user 征得用户明确同意;"
        "用户在 连接器 → Chrome 浏览器扩展 → 配置 → 受保护域名确认 "
        f"中加入 {d} 后即可重试。")


def build_browser_tools(session_id: str | None = None,
                        workspace: str | None = None,
                        context_dirs: list[dict] | None = None) -> list:
    """The 16 browser tools, or [] when browser is disabled in settings."""
    cfg = load_browser_config()
    if not cfg.enabled:
        return []

    dispatch = partial(_dispatch, owner=session_id)

    @_action_tool
    async def browser_computer(
        action: str,
        tabId: int,
        coordinate: list[float] | None = None,
        start_coordinate: list[float] | None = None,
        region: list[float] | None = None,
        ref: str | None = None,
        text: str | None = None,
        scroll_direction: str | None = None,
        scroll_amount: int | None = None,
        duration: float | None = None,
        repeat: int | None = None,
        modifiers: str | None = None,
        quality: str | None = None,
    ) -> Any:
        """Use a mouse and keyboard to interact with a web browser tab, and take
        screenshots. Consult a screenshot to determine element coordinates before
        clicking; click the CENTER of elements, not their edges.

        Actions:
        - left_click / right_click / double_click / triple_click: click at
          `coordinate` [x, y] (viewport pixels), or at element center when
          `ref` is given instead (auto-scrolls into view).
        - hover: move the cursor without clicking (reveals tooltips/menus).
        - type: type `text` (usable after clicking a field).
        - key: press keys from `text` — "Enter", "Backspace Backspace",
          shortcuts like "cmd+a"/"ctrl+a"; `repeat` presses the sequence N times.
        - scroll: `scroll_direction` up/down/left/right, `scroll_amount` 1-10
          (default 3) wheel ticks, at `coordinate` (default viewport center).
        - left_click_drag: drag from `start_coordinate` to `coordinate`.
        - screenshot: capture the tab. `quality` low (default — enough for
          navigation and reading UI) / medium (small text) / high (fine detail
          only; bigger and slower).
        - zoom: capture `region` [x0, y0, x1, y1] for close inspection of
          small elements.
        - scroll_to: scroll `ref` into view.
        - wait: sleep `duration` seconds (0-10, default 1).

        `modifiers` for click actions: ctrl/shift/alt/cmd combinable with "+".
        Without a valid tabId, call browser_tabs_context first."""
        if action not in _COMPUTER_ACTIONS:
            return (t(f'[error] Unknown action "{action}". Valid: ',
                      f'[error] 未知 action "{action}"。可选: ')
                    + ", ".join(_COMPUTER_ACTIONS))
        # argument validation (教学式错误 — 每条都带下一步, 设计 §5.7)
        if action in ("left_click", "right_click", "double_click", "triple_click",
                      "hover") and not coordinate and not ref:
            return t(f'[error] computer "{action}" needs coordinate [x, y], '
                     "or a ref from read_page/find.",
                     f'[error] computer "{action}" 需要 coordinate [x, y],'
                     "或传 read_page/find 拿到的 ref。")
        if action == "left_click_drag" and (not start_coordinate or not coordinate):
            return t('[error] left_click_drag needs both start_coordinate and '
                     'coordinate as [x, y] pairs.',
                     '[error] left_click_drag 需要 start_coordinate 和 coordinate 两组 [x, y]。')
        if action == "zoom" and not region:
            return t('[error] zoom needs region [x0, y0, x1, y1].',
                     '[error] zoom 需要 region [x0, y0, x1, y1]。')
        if action == "type" and not text:
            return t('[error] type needs text.', '[error] type 需要 text。')
        if action == "key" and not text:
            return t('[error] key needs text, e.g. "Enter" / "cmd+a" / '
                     '"Backspace Backspace".',
                     '[error] key 需要 text,如 "Enter" / "cmd+a" / "Backspace Backspace"。')
        if action == "scroll_to" and not ref:
            return t("[error] scroll_to needs a ref from read_page/find.",
                     "[error] scroll_to 需要 read_page/find 的 ref。")
        if action in ("left_click", "right_click", "double_click",
                      "triple_click", "scroll") and coordinate and len(coordinate) < 2:
            return t("[error] coordinate must be the two numbers [x, y].",
                     "[error] coordinate 必须是 [x, y] 两个数。")
        try:
            slow = action in ("screenshot", "zoom")
            return await dispatch("browser_computer", {
                "action": action, "tabId": tabId,
                **({"coordinate": coordinate} if coordinate else {}),
                **({"start_coordinate": start_coordinate} if start_coordinate else {}),
                **({"region": region} if region else {}),
                **({"ref": ref} if ref else {}),
                **({"text": text} if text is not None else {}),
                **({"scroll_direction": scroll_direction} if scroll_direction else {}),
                **({"scroll_amount": scroll_amount} if scroll_amount else {}),
                **({"duration": duration} if duration is not None else {}),
                **({"repeat": repeat} if repeat else {}),
                **({"modifiers": modifiers} if modifiers else {}),
                **({"quality": quality} if quality else {}),
            }, slow=slow)
        except (CDPError, RelayError) as e:
            if isinstance(e, RelayRejected):
                return _err("browser_computer", e), REJECTED.rejection(e)
            return _err("browser_computer", e)

    @tool(response_format="content_and_artifact")
    async def browser_read_page(
        tabId: int,
        filter: str = "all",
        depth: int = 15,
        max_chars: int = 50000,
        ref_id: str | None = None,
        snapshot: bool = False,
        since: str | None = None,
    ) -> tuple:
        """Get an accessibility-tree representation of the page with stable
        element references (`ref_N`) usable by browser_computer /
        browser_form_input / browser_file_upload.

        Output is an indented tree, one line per element:
        `[ref_12] button "Sign in" (disabled)`. Limited to max_chars (default
        50000); when truncated, re-read with ref_id to focus a subtree, or
        raise max_chars. filter: "all" (default, depth-capped) or
        "interactive" (buttons/links/inputs only, any depth).
        For repeated reads use snapshot=true for fresh JSON full text, then
        since=<last snapshot_id> alone with identical filters. full/reset
        replaces text. Apply delta patch in order: [-,ref] remove, [~,ref,line]
        replace, [+,ref,after,line] insert, [>,ref,after] move one row; null
        after means first. Missing context? Force snapshot=true. Narrow to a
        subtree below 16 KiB. Omit both options for legacy plain text."""
        args = {"tabId": tabId, "filter": filter, "depth": depth,
                "max_chars": max_chars, **({"ref_id": ref_id} if ref_id else {})}
        if snapshot or since is not None:
            from . import read_snapshot

            if not session_id or not read_snapshot.slots.acquire(False):
                return "[error] Snapshot unavailable. Retry in a session.", None
            try:
                request = {**args, "snapshot": True, "max_chars": min(max_chars or 50000, read_snapshot.MAX_RESULT)}
                result = await dispatch("browser_read_page", request)
                return read_snapshot.page(session_id, args, result, None if snapshot else since)
            except RelayRejected as exc:
                return _err("browser_read_page", exc), REJECTED.rejection(exc)
            except Exception:
                return "[error] Page snapshot failed. Retry or omit snapshot and since.", None
            finally:
                read_snapshot.slots.release()
        try:
            return await dispatch("browser_read_page", args), None
        except (CDPError, RelayError) as e:
            return _err("browser_read_page", e), REJECTED.rejection(e) if isinstance(e, RelayRejected) else None

    @_action_tool
    async def browser_find(query: str, tabId: int,
                           max_results: int = 20) -> str:
        """Find elements by LITERAL keyword match against element text,
        aria-label, title and role. Does NOT understand synonyms or intent —
        if the page says "Buy Now", searching "purchase button" won't match.
        Use words that actually appear on the element; prefer short specific
        terms. Returns up to max_results refs with scores. No match → fall
        back to browser_read_page and browse directly."""
        try:
            return await dispatch("browser_find", {
                "query": query, "tabId": tabId, "max_results": max_results})
        except (CDPError, RelayError) as e:
            if isinstance(e, RelayRejected):
                return _err("browser_find", e), REJECTED.rejection(e)
            return _err("browser_find", e)

    @_action_tool
    async def browser_form_input(ref: str, value: Any, tabId: int) -> str:
        """Set a form field's value by element ref (from browser_read_page /
        browser_find). checkbox → boolean; select → option value or visible
        text; other inputs/textarea/contenteditable → string. Dispatches
        framework-compatible events (React/Vue safe). For file inputs use
        browser_file_upload instead."""
        try:
            return await dispatch("browser_form_input",
                                   {"ref": ref, "value": value, "tabId": tabId})
        except (CDPError, RelayError) as e:
            return _err("browser_form_input", e)

    @_action_tool
    async def browser_navigate(url: str, tabId: int,
                               force: bool = False) -> str:
        """Navigate a tab to an http(s) URL (bare domains get https://
        prefixed). Supply an explicit target URL instead of history shortcuts. If the page shows a
        "Leave site?" dialog (unsaved changes), navigation is BLOCKED and an
        error is returned by default; pass force=true to discard those
        changes. Returns the final URL (redirects noted), title and duration."""
        try:
            guard = _sensitive_guard(load_browser_config(), url)
            if guard and url not in ("back", "forward"):
                return guard
            return await dispatch("browser_navigate",
                                   {"url": url, "tabId": tabId, "force": force})
        except (CDPError, RelayError) as e:
            return _err("browser_navigate", e)

    @_action_tool
    async def browser_page_text(tabId: int, max_chars: int = 50000) -> str:
        """Extract the raw text of an article-like page (prioritizes article/
        main content over boilerplate). Best for reading posts, docs, news.
        Returns title + URL + plain text (whitespace-collapsed, capped at
        max_chars)."""
        try:
            return await dispatch("browser_page_text",
                                   {"tabId": tabId, "max_chars": max_chars})
        except (CDPError, RelayError) as e:
            if isinstance(e, RelayRejected):
                return _err("browser_page_text", e), REJECTED.rejection(e)
            return _err("browser_page_text", e)

    @_action_tool
    async def browser_js(text: str, tabId: int) -> str:
        """Execute JavaScript in the page. No `return` statements — write the
        expression whose value you want (e.g. `window.location.href` or a
        statement body). The last expression's value comes back as text.
        Arbitrary code execution: requires user approval per permission
        settings."""
        try:
            return await dispatch("browser_js", {"text": text, "tabId": tabId})
        except (CDPError, RelayError) as e:
            return _err("browser_js", e)

    @_action_tool
    async def browser_console(
        tabId: int, pattern: str | None = None,
        onlyErrors: bool = False, clear: bool = False, limit: int = 100,
    ) -> str:
        """Read the tab's console messages (log/warn/error/exceptions),
        buffered passively since attach. ALWAYS pass a `pattern` regex —
        unfiltered buffers are mostly noise. onlyErrors=true keeps error/
        exception rows only; clear=true empties the buffer after reading."""
        try:
            return await dispatch("browser_console", {
                "tabId": tabId, **({"pattern": pattern} if pattern else {}),
                "onlyErrors": onlyErrors, "clear": clear, "limit": limit})
        except (CDPError, RelayError) as e:
            if isinstance(e, RelayRejected):
                return _err("browser_console", e), REJECTED.rejection(e)
            return _err("browser_console", e)

    @_action_tool
    async def browser_network(
        tabId: int, urlPattern: str | None = None,
        clear: bool = False, limit: int = 100,
    ) -> str:
        """Read the tab's HTTP requests (XHR/fetch/documents/…), buffered
        passively; status appears once responses land; buffer resets on
        cross-domain navigation. Filter with urlPattern (substring, e.g.
        "/api/" or a domain). Useful to verify an action actually hit the
        backend (e.g. after browser_file_upload)."""
        try:
            return await dispatch("browser_network", {
                "tabId": tabId, **({"urlPattern": urlPattern} if urlPattern else {}),
                "clear": clear, "limit": limit})
        except (CDPError, RelayError) as e:
            if isinstance(e, RelayRejected):
                return _err("browser_network", e), REJECTED.rejection(e)
            return _err("browser_network", e)

    @_action_tool
    async def browser_file_upload(
        paths: list[str], tabId: int,
        ref: str | None = None, triggerRef: str | None = None,
    ) -> str:
        """Select local files into the page's file input, no OS dialog shown.
        Prefer `ref` of the actual input[type=file] (from browser_read_page).
        If only an Upload/Attach button is visible, pass its ref as
        `triggerRef` — the file chooser it opens gets intercepted. `paths`
        must be absolute, existing files inside the session's accessible
        directories (workspace / mounted context folders). The result verifies
        the input actually received the files; use browser_network afterwards
        to confirm the site consumed them."""
        try:
            return await dispatch("browser_file_upload", {
                "paths": paths, "tabId": tabId,
                **({"ref": ref} if ref else {}),
                **({"triggerRef": triggerRef} if triggerRef else {})}, slow=True)
        except (CDPError, RelayError) as e:
            return _err("browser_file_upload", e)

    @_action_tool
    async def browser_resize_window(width: int, height: int, tabId: int) -> str:
        """Resize the browser window (400-7680 x 300-4320). Useful for
        responsive layouts or standardizing screenshot sizes."""
        try:
            return await dispatch("browser_resize_window",
                                   {"width": width, "height": height, "tabId": tabId})
        except (CDPError, RelayError) as e:
            return _err("browser_resize_window", e)

    @_action_tool
    async def browser_tabs_context() -> str:
        """List the browser tabs Ginno can drive, with tabId and origin.
        Call this first. With [embedded], use only the visible tab the user
        gave you. The user manages tabs. Follow the navigation receipt for control status.
        With external browsers, prefer a new tab for a new conversation."""
        try:
            return await dispatch("browser_tabs_context", {})
        except (CDPError, RelayError) as e:
            if isinstance(e, RelayRejected):
                return _err("browser_tabs_context", e), REJECTED.rejection(e)
            return _err("browser_tabs_context", e)

    @_action_tool
    async def browser_tabs_create(url: str | None = None) -> str:
        """Open a new empty tab (or navigate it to `url`) in Ginno's browser
        tab group and return its tabId. External browsers only."""
        try:
            return await dispatch(
                "browser_tabs_create",
                {"url": url} if url else {})
        except (CDPError, RelayError) as e:
            return _err("browser_tabs_create", e)

    @_action_tool
    async def browser_tabs_close(tabId: int) -> str:
        """Close a tab created by this session, unless handed to the user."""
        try:
            return await dispatch("browser_tabs_close", {"tabId": tabId})
        except (CDPError, RelayError) as e:
            return _err("browser_tabs_close", e)

    @_action_tool
    async def browser_handoff(tabId: int, note: str = "") -> str:
        """Pause and hand the tab to the user for something only a human
        should do (login, captcha, payment confirmation). The UI shows a
        takeover card; this call WAITS (up to 5 min) until the user releases
        it. Use when a page asks for credentials/OTP or a sensitive
        confirmation — never type passwords yourself."""
        try:
            backend_name = routing.selected(session_id)
            key = handoff_key(backend_name, tabId)
            if key in _handoff_events:
                raise RelayRejected("Takeover already pending")
            args = {"tabId": tabId}
            frame = await authorize(session_id, "browser_handoff", args, backend_name)
            wait_for_return = None
            async def transfer():
                nonlocal wait_for_return
                if backend_name in ("profile", "embedded"):
                    transfer_view = getattr(routing.cdp_backend(backend_name), "handoff_foreground", None)
                    if transfer_view:
                        handler = await transfer_view()
                        if backend_name == "embedded":
                            wait_for_return = handler
                owned_tabs.handoff(session_id, f"{backend_name}:{tabId}")
            await guarded(frame, args, transfer)
        except RelayError as e:
            if isinstance(e, RelayRejected):
                return _err("browser_handoff", e), REJECTED.rejection(e)
            return _err("browser_handoff", e)
        track = activity.tracks[backend_name]
        ticket = track.handoff(session_id or "", tabId, True)
        ev = asyncio.Event()
        _handoff_events[key] = ev
        _handoff_owners[key] = session_id
        _emit_event("handoff_changed", {"active": sorted(_handoff_events.keys())})
        try:
            if backend_name == "extension":
                from ..browser.relay import interrupt_tab
                await interrupt_tab(tabId)
            if backend_name == "embedded":
                if not wait_for_return or not await asyncio.wait_for(wait_for_return(ev), timeout=300):
                    return "[error] WINDOW_CHANGED: browser handoff no longer matches this tab", UNKNOWN
            else:
                await asyncio.wait_for(ev.wait(), timeout=300)
            if ticket.generation != track.generation:
                return "[error] WINDOW_CHANGED: request a new handoff", UNKNOWN
            track.handoff(session_id or "", tabId, False)
            return t(
                "The user has finished and handed control back. Take a "
                "screenshot (browser_computer, action=screenshot) to see the "
                "current page state, then continue.",
                "用户已完成操作并交回控制权。用 browser_computer 的 "
                "screenshot action 查看当前页面状态后继续。"), DISPATCHED
        except TimeoutError:
            return t(
                "[error] Timed out waiting for the takeover (5 minutes). The "
                "outcome is unknown. Inspect the page without repeating the action.",
                "[error] 等待接管超时(5 分钟)。结果未知，请先查看页面，不要重复操作。"), TIMEOUT
        finally:
            _handoff_events.pop(key, None)
            _handoff_owners.pop(key, None)
            _emit_event("handoff_changed", {"active": sorted(_handoff_events.keys())})

    @_action_tool
    async def browser_stop() -> str:
        """Request the in-flight browser action to stop (interrupts typing /
        key-repeat loops at the next character). The user's Stop button does
        the same; call this when the model itself notices a wrong action."""
        from ..browser.relay import stop_session

        if session_id:
            for signal in _input_signals.get(session_id, ()):
                signal.set()
            stop_session(session_id)
        return t("Stop requested for the in-flight browser action.",
                 "已请求停止当前浏览器动作。"), DISPATCHED

    return [
        browser_computer, browser_read_page, browser_find,
        browser_form_input, browser_navigate, browser_page_text,
        browser_js, browser_console, browser_network, browser_file_upload,
        browser_resize_window, browser_tabs_context, browser_tabs_create,
        browser_tabs_close, browser_handoff, browser_stop,
    ]


def handoff_key(backend: str, tab_id: int) -> str:
    # Keep the deployed extension's numeric IDs. A tab in another process can
    # have the same ID and must never resolve this future.
    return str(tab_id) if backend == "extension" else f"{backend}:{tab_id}"


def return_control(owner: str, tab_id: int) -> bool:
    if not owner or type(tab_id) is not int:
        return False
    for backend in ("extension", "profile"):
        key = handoff_key(backend, tab_id)
        if _handoff_owners.get(key) == owner:
            return release_handoff(key)
    return False


def release_handoff(tab_id: int | str | None = None) -> bool:
    """Release one pending handoff, or ALL when no tabId given (the chat card
    doesn't carry the id — a single pending takeover at a time is the norm)."""
    if tab_id is None or str(tab_id) == "chrome-extension":
        keys = [k for k in _handoff_events if k.isdecimal()]
        if not keys:
            return False
        for k in keys:
            _handoff_events[k].set()
        return True
    if str(tab_id).startswith("embedded:"):
        return False  # Only the native confirmation for the original page may resume it.
    ev = _handoff_events.get(str(tab_id))
    if ev:
        ev.set()
        return True
    return False
