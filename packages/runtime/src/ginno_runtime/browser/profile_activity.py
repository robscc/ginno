"""Only main-frame browser signals, in an isolated CDP world on Ginno targets."""

from .activity import WindowTab, tracks
from .cdp import CDPError

WORLD = "ginno-activity"
BINDING = "__ginnoActivity"
SOURCE = """(() => {
  if (window !== top || globalThis.installed) return;
  globalThis.installed = true;
  for (const [type, kind] of Object.entries({keydown:'keyboard',pointerdown:'pointer',
                                            focus:'focus',blur:'blur'})) {
    window.addEventListener(type, e => {
      if (e.isTrusted) __ginnoActivity(kind);
    }, {capture: type === 'keydown' || type === 'pointerdown', passive:true});
  }
  document.addEventListener('visibilitychange', e => {
    if (e.isTrusted) __ginnoActivity(document.hidden ? 'hidden' : 'visible');
  });
})()"""


async def install(tab, tid, generation):
    track = tracks["profile"]
    try:
        info = await tab.conn.send("Browser.getWindowForTarget", {"targetId": tab.target_id})
        if type(info.get("windowId")) is not int or generation != track.generation:
            return
        track.tabs.setdefault(tid, WindowTab()).window = info["windowId"]
        await tab.cmd("Runtime.addBinding", {"name": BINDING, "executionContextName": WORLD})
        await tab.cmd(
            "Page.addScriptToEvaluateOnNewDocument",
            {"worldName": WORLD, "source": SOURCE, "runImmediately": True},
        )
        # runImmediately only runs in *existing* worlds. Create one for this document.
        frame = (await tab.cmd("Page.getFrameTree"))["frameTree"]["frame"]["id"]
        world = await tab.cmd("Page.createIsolatedWorld", {"frameId": frame, "worldName": WORLD})
        await tab.cmd(
            "Runtime.evaluate", {"expression": SOURCE, "contextId": world["executionContextId"]}
        )
    except (CDPError, KeyError, TypeError, AttributeError):
        # Older CDP targets may lack isolated bindings. No inferred idle state.
        return


def receive(tab, tid, generation, params):
    track = tracks["profile"]
    state = track.tabs.get(tid)
    kind = params.get("payload")
    if (
        not state
        or params.get("name") != BINDING
        or kind not in ("focus", "blur", "visible", "hidden", "keyboard", "pointer")
    ):
        return
    if kind == tab.expected_input:
        tab.expected_input = None
        return
    track.signal(generation, tid, state.window, kind)
