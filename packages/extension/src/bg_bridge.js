/* ------------------------------------------------------- FIFO + lifecycle */

const queue = [];
let activeCommand = null;
const revisions = new Map();

async function confirmDispatch(command) {
  const allowed = await new Promise(resolve => {
    const timer = setTimeout(() => resolve(false), 2000);
    command.confirm = allow => { clearTimeout(timer); resolve(allow); };
    send({method: "tools/ready", id: command.id}, command.source);
  });
  delete command.confirm;
  return allowed && !command.interrupted && !S.stopRequested && command.source === transport;
}

function enqueue(id, params, source) {
  if (queue.length >= QUEUE_CAP) {
    return sendError(id, "QUEUE_FULL", "Tool command queue is full", source);
  }
  queue.push({ id, params, source, waited: !!activeCommand || queue.length > 0 });
  void processQueue();
}

async function processQueue() {
  if (activeCommand) return;
  while (queue.length > 0) {
    activeCommand = queue.shift();
    const { id, params, source } = activeCommand;
    S.stopRequested = false;
    try {
      if (activeCommand.interrupted) {
        sendError(id, "USER_ACTIVE", "Browser changed in queue; observe again", source);
        continue;
      }
      if (params.dispatchCheck && activeCommand.waited && !await confirmDispatch(activeCommand)) {
        sendError(id, "CUA_STALE", "Dispatch denied; observe again", source);
        continue;
      }
      const content = await withActivity(() => invoke(params.tool || "", params.arguments || {}));
      if (activeCommand.interrupted) throw new Error("USER_ACTIVE: inspect before acting; do not replay");
      sendResult(id, Array.isArray(content) ? content : [content], source);
    } catch (e) {
      sendError(id, e?.beforeDispatch ? "USER_ACTIVE" : "TOOL_ERROR", (e && e.message) || String(e), source);
    } finally {
      activeCommand = null;
    }
  }
}

async function notifyTab(tabId, message) {
  try { await chrome.tabs.sendMessage(tabId, message); } catch (e) {}
}

async function withActivity(fn) {
  if (S.idleTimer) { clearTimeout(S.idleTimer); S.idleTimer = null; }
  const tabId = mostRecentToolTab;
  if (tabId != null) void notifyTab(tabId, { type: "SHOW_BORDER" });
  try {
    return await fn();
  } finally {
    S.idleTimer = setTimeout(async () => {
      // idle: detach everything + hide overlays(设计 §5.4)
      if (mostRecentToolTab != null) void notifyTab(mostRecentToolTab, { type: "HIDE_BORDER" });
      for (const t of [...S.attachedTabs]) await detach(t);
    }, IDLE_DETACH_MS);
  }
}

/* ----------------------------------------------------------- debugger ops */

let mostRecentToolTab = null;

async function ensureAttached(tabId) {
  if (S.attachedTabs.has(tabId)) return;
  const tab = await chrome.tabs.get(tabId);
  const url = tab.url || "";
  if (/^(chrome|edge|devtools|view-source|chrome-extension):/.test(url)) {
    throw new Error(L(
      `Blocked URL: ${url || "(empty)"} — Ginno cannot drive browser-internal pages`,
      `Blocked URL: ${url || "(empty)"} — Ginno 不能驱动浏览器内部页面`,
    ));
  }
  try {
    await chrome.debugger.attach({ tabId }, "1.3");
  } catch (e) {
    if (!String(e.message || "").includes("Already attached")) throw e;
  }
  S.attachedTabs.add(tabId);
  for (const m of ["Page.enable", "Runtime.enable", "Network.enable"]) {
    try { await chrome.debugger.sendCommand({ tabId }, m); } catch (e) {}
  }
  await ensureScripts(tabId);
}

async function detach(tabId) {
  try { await chrome.debugger.detach({ tabId }); } catch (e) {}
  S.attachedTabs.delete(tabId);
}

chrome.debugger.onEvent.addListener(async (src, method, params) => {
  const tabId = src.tabId;
  if (!tabId) return;
  const buf = S.tabEventBuffers.get(tabId);
  if (!buf) return;
  if (method === "Runtime.consoleAPICalled") {
    buf.console.push({
      type: params.type || "log",
      args: (params.args || []).map((a) =>
        ["string", "number", "boolean"].includes(a.type) ? a.value
          : a.description || a.type || "").join(" "),
      timestamp: params.timestamp || Date.now(),
    });
    if (buf.console.length > 1000) buf.console.shift();
  } else if (method === "Runtime.exceptionThrown") {
    const d = params.exceptionDetails || {};
    buf.console.push({
      type: "exception",
      args: (d.exception && d.exception.description) || d.text || "",
      timestamp: Date.now(),
    });
  } else if (method === "Network.requestWillBeSent") {
    buf.network.push({
      requestId: params.requestId,
      method: (params.request || {}).method || "GET",
      url: (params.request || {}).url || "",
      type: params.type || "Other",
      timestamp: params.timestamp || Date.now(),
      status: null,
    });
    if (buf.network.length > 500) buf.network.shift();
  } else if (method === "Network.responseReceived") {
    for (let i = buf.network.length - 1; i >= 0; i--) {
      if (buf.network[i].requestId === params.requestId && buf.network[i].status === null) {
        buf.network[i].status = (params.response || {}).status || 0;
        break;
      }
    }
  } else if (method === "Page.navigatedWithinDocument") {
    // SPA 软导航:坐标映射短时失效即清(设计 §5.2)
    S.screenshotCtx.delete(tabId);
  } else if (method === "Page.javascriptDialogOpening") {
    const pol = S.beforeunload.get(tabId) || { policy: "dismiss" };
    const accept = params.type === "beforeunload" ? pol.policy === "accept" : true;
    if (params.type === "beforeunload") pol.result = { handled: true, accepted: accept };
    S.beforeunload.set(tabId, pol);
    try {
      await chrome.debugger.sendCommand({ tabId }, "Page.handleJavaScriptDialog", { accept });
    } catch (e) {}
  }
});

chrome.debugger.onDetach.addListener((src) => {
  if (src.tabId) S.attachedTabs.delete(src.tabId);
});

async function ensureScripts(tabId, force = false) {
  // force=true 重新注入。缓存的失效条件只有 chrome.tabs.onUpdated 的
  // status==="loading"，而 SPA（pushState 客户端路由）不触发该事件——新
  // 的 JS 上下文里 __ginnoBridge/__ginnoAT 已不存在，缓存却仍说"就绪"。
  // 只读调用可重试。修改类调用仅在确认桥接缺失、未执行时才重注入。
  if (!force && S.readyTabs.has(tabId)) return;
  try {
    const [r] = await chrome.scripting.executeScript({
      target: { tabId },
      func: () => !!(globalThis.__ginnoAT && globalThis.__ginnoBridge),
    });
    if (!force && r && r.result === true) { S.readyTabs.add(tabId); return; }
  } catch (e) {}
  try {
    await chrome.scripting.executeScript({
      target: { tabId },
      files: ["content-scripts/accessibility-tree.js", "content-scripts/page-bridge.js"],
    });
    S.readyTabs.add(tabId);
  } catch (e) {
    log("script inject failed", tabId, e.message);
  }
}

// Track only commanded tabs, bound to the transport that requested them. No
// tab enumeration or input values. A CDP press can itself produce a trusted event.
const watched = new Map();
let watchSequence = 0;
function interruptTab(tabId) {
  S.screenshotCtx.delete(tabId);
  for (const cmd of queue) {
    if (cmd.params.arguments?.tabId === tabId) cmd.interrupted = true;
  }
  if (activeCommand?.params.arguments?.tabId === tabId) {
    activeCommand.interrupted = true;
    S.stopRequested = true;
  }
}

function activity(tabId, kind) {
  const row = watched.get(tabId);
  if (!row || row.source !== transport) return;
  if (kind !== "watch") interruptTab(tabId);
  send({method: "browserActivity", params: {kind, tabId, windowId: row.windowId}}, row.source);
}

// Runs in the extension's isolated world, in the top frame only.
function installActivity(token) {
  globalThis.ginnoActivityAbort?.abort();
  const controller = globalThis.ginnoActivityAbort = new AbortController();
  for (const [type, kind] of [["keydown", "keyboard"], ["pointerdown", "pointer"]]) {
    window.addEventListener(type, e => {
      if (e.isTrusted) chrome.runtime.sendMessage({type: "GINNO_ACTIVITY", kind, token}).catch(() => {});
    }, {capture: true, passive: true, signal: controller.signal});
  }
  setTimeout(() => controller.abort(), 30000);
}

async function watchTab(tab, source) {
  if (source !== transport || !Number.isInteger(tab.windowId)) return;
  const previous = watched.get(tab.id);
  const row = {source, windowId: tab.windowId, active: tab.active, token: ++watchSequence};
  if (previous?.source === source && previous.windowId === tab.windowId) row.focused = previous.focused;
  watched.set(tab.id, row);
  activity(tab.id, "watch");
  try {
    await chrome.scripting.executeScript({target: {tabId: tab.id}, func: installActivity, args: [row.token]});
  } catch { /* Internal pages may expose only tab and window events. */ }
}

chrome.tabs.onActivated?.addListener(({tabId, windowId}) => {
  for (const [id, row] of watched) {
    if (row.windowId !== windowId || row.active === (id === tabId)) continue;
    row.active = id === tabId;
    activity(id, row.active ? "visible" : "hidden");
  }
});
chrome.tabs.onAttached?.addListener((id, {newWindowId}) => {
  const row = watched.get(id);
  if (!row) return;
  row.windowId = newWindowId;
  activity(id, "moved");
});
chrome.windows?.onFocusChanged?.addListener(windowId => {
  for (const [id, row] of watched) {
    const focused = row.windowId === windowId;
    if (row.focused === focused) continue;
    row.focused = focused;
    activity(id, focused ? "focus" : "blur");
  }
});

chrome.tabs.onRemoved.addListener((tabId) => {
  if (activeCommand?.params.tool !== "browser_tabs_close" || activeCommand.params.arguments.tabId !== tabId) {
    activity(tabId, "closed");
  }
  revisions.delete(tabId);
  watched.delete(tabId);
  S.readyTabs.delete(tabId);
  S.tabEventBuffers.delete(tabId);
  S.screenshotCtx.delete(tabId);
});
chrome.tabs.onUpdated.addListener((tabId, info) => {
  if (info.status === "loading" || info.url) {
    revisions.set(tabId, (revisions.get(tabId) || 0) + 1);
    S.screenshotCtx.delete(tabId);
    const row = watched.get(tabId);
    if (row) send({method: "browserActivity", params: {kind: "navigation", tabId, windowId: row.windowId}}, row.source);
  }
  if (info.status === "loading") S.readyTabs.delete(tabId);
  const row = watched.get(tabId);
  if (row && info.status === "complete") {
    void chrome.tabs.get(tabId).then(tab => watchTab(tab, row.source)).catch(() => {});
  }
});

function buf(tabId) {
  if (!S.tabEventBuffers.has(tabId)) S.tabEventBuffers.set(tabId, { console: [], network: [] });
  return S.tabEventBuffers.get(tabId);
}

async function evalInPage(tabId, expression) {
  const out = await chrome.debugger.sendCommand({ tabId }, "Runtime.evaluate", {
    expression, returnByValue: true, awaitPromise: true,
  });
  if (out.exceptionDetails) {
    const d = out.exceptionDetails;
    const desc = (d.exception && d.exception.description) || d.text || "script error";
    throw new Error(L("Page execution failed: ", "页面执行失败: ") + desc);
  }
  const r = out.result || {};
  if (r.subtype === "null") return null;
  return r.value;
}

/** Evaluate an expression that NEEDS __ginnoBridge/__ginnoAT, healing a lost
 *  injection once before giving up.
 *
 *  2026-10-08 (turn 4b3a219e): 36kr is an SPA, and its client-side route
 *  changes never fire onUpdated/loading — so readyTabs stayed "ready" while
 *  the new document's context had neither script. `__ginnoBridge && ...`
 *  then short-circuited to undefined and browser_page_text failed with the
 *  content-free "正文抽取不可用". The agent had picked the RIGHT tool (one call
 *  per article) and fell back to a hand-rolled navigate+browser_js pair per
 *  article — 2x the round trips until the turn hit the step budget.
 *
 *  `expr` must be a boolean guard over the call, so a missing bridge is
 *  distinguishable from a legitimate falsy result. */
async function evalBridge(tabId, expr) {
  await ensureScripts(tabId);
  let out = await evalInPage(tabId, expr);
  if (typeof out !== "undefined") return out;
  // Bridge gone (SPA navigation) — force a re-inject and retry exactly once.
  await ensureScripts(tabId, true);
  return evalInPage(tabId, expr);
}

// Detect a missing bridge in the same page evaluation as the action. A lost
// reply (including undefined) cannot prove that a gesture was never sent.
async function bridgeAction(tabId, bridge, method, ...args) {
  await ensureScripts(tabId);
  const expression = `((api) => api == null ? { missing: true } :
    { value: api[${JSON.stringify(method)}](...${JSON.stringify(args)}) })(globalThis[${JSON.stringify(bridge)}])`;
  let reply = await evalInPage(tabId, expression);
  if (reply?.missing === true) {
    await ensureScripts(tabId, true);
    reply = await evalInPage(tabId, expression);
  }
  return reply?.value;
}

/* CDP input helpers — trusted events, human cadence (设计 §5) */
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function cdp(tabId, method, params) {
  const row = watched.get(tabId);
  if (activeCommand?.interrupted && (method === "DOM.setFileInputFiles" ||
      (method.startsWith("Input.") && !["mouseReleased", "keyUp"].includes(params?.type)))) {
    throw new Error("USER_ACTIVE: input interrupted; do not replay");
  }
  const expected = {keyDown: "keyboard", mousePressed: "pointer"}[params?.type];
  if (row && expected) row.expected = expected;
  try {
    return await chrome.debugger.sendCommand({ tabId }, method, params || {});
  } finally {
    if (row && expected) row.expected = null;
  }
}

function mapCoords(tabId, x, y) {
  const c = S.screenshotCtx.get(tabId);
  if (!c) return [x, y];
  return [x * c.vw / c.sw, y * c.vh / c.sh];
}

const KEY_MAP = {
  return: "Enter", enter: "Enter", esc: "Escape", escape: "Escape", space: " ",
  spacebar: " ", tab: "Tab", backspace: "Backspace", delete: "Delete", del: "Delete",
  insert: "Insert", ins: "Insert", home: "Home", end: "End", pageup: "PageUp",
  pagedown: "PageDown", up: "ArrowUp", down: "ArrowDown", left: "ArrowLeft",
  right: "ArrowRight", ctrl: "Control", alt: "Alt", shift: "Shift",
  cmd: "Meta", command: "Meta", meta: "Meta",
};
const VK = {
  Enter: 13, Escape: 27, Tab: 9, Backspace: 8, Delete: 46, Insert: 45, Home: 36,
  End: 35, PageUp: 33, PageDown: 34, ArrowUp: 38, ArrowDown: 40, ArrowLeft: 37,
  ArrowRight: 39, " ": 32, Control: 17, Alt: 18, Shift: 16, Meta: 91,
};
function parseModifiers(spec) {
  if (!spec) return 0;
  let m = 0;
  for (const p of String(spec).toLowerCase().split("+")) {
    m |= { alt: 1, ctrl: 2, control: 2, meta: 4, cmd: 4, command: 4, shift: 8 }[p.trim()] || 0;
  }
  return m;
}

/* ---------------------------------------------------------- tab grouping */

const GROUP_TITLE = "Ginno";

async function groupTab(tabId) {
  try {
    const { windowId } = await chrome.tabs.get(tabId);
    let gid = S.groupIdByWindow.get(windowId);
    if (gid != null) {
      try {
        const g = await chrome.tabGroups.get(gid);
        if (g.windowId === windowId) {
          await chrome.tabs.group({ tabIds: [tabId], groupId: gid });
          return;
        }
      } catch (e) {}
      S.groupIdByWindow.delete(windowId);
    }
    const groups = await chrome.tabGroups.query({ windowId });
    const found = groups.find((g) => g.title === GROUP_TITLE);
    if (found) {
      await chrome.tabs.group({ tabIds: [tabId], groupId: found.id });
      S.groupIdByWindow.set(windowId, found.id);
    } else {
      gid = await chrome.tabs.group({ tabIds: [tabId] });
      await chrome.tabGroups.update(gid, { title: GROUP_TITLE, color: "purple" });
      S.groupIdByWindow.set(windowId, gid);
    }
  } catch (e) { /* 分组失败不影响工具 */ }
}

async function ginnoTabs() {
  const all = await chrome.tabs.query({});
  if (S.tabScope === "all") return all;  // 连接器配置放开后可见全部 tab
  const groups = await chrome.tabGroups.query({ title: GROUP_TITLE });
  if (!groups.length) return [];
  const ids = new Set(groups.map((g) => g.id));
  return all.filter((t) => ids.has(t.groupId));
}


/* ------------------------------------------------- in-page Stop button msg */

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (msg?.type === "GINNO_ACTIVITY" && sender.tab && sender.frameId === 0) {
    const row = watched.get(sender.tab.id);
    if (!row || row.token !== msg.token || !["keyboard", "pointer"].includes(msg.kind)) return;
    if (row.expected === msg.kind) row.expected = null;
    else activity(sender.tab.id, msg.kind);
    return;
  }
  if (msg && msg.type === "GINNO_STOP_TOOL") {
    if (sender.tab) activity(sender.tab.id, "takeover");
    S.stopRequested = true;
    send({ method: "stopToolExecution" });
    sendResponse({ ok: true });
  }
  if (msg && msg.type === "GINNO_SEND_PAGE") {
    (async () => {
      try {
        const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
        if (!tab || !tab.url || !/^https?:/i.test(tab.url)) {
          // 错误码而非成品文案:popup 侧映射 chrome.i18n(ext.popup.sendErrNotHttp),
          // 壳/扩展不持双语文案(i18n-design.md §7/§8);error 字段留作旧 popup 兜底。
          try { chrome.runtime.sendMessage({ type: "GINNO_SEND_PAGE_ACK", ok: false,
            error_code: "not_http",
            error: "This page is not http(s); cannot send" }); } catch (e) {}
          return;
        }
        send({ method: "openInChat", params: {
          url: tab.url, title: tab.title || "", favIconUrl: tab.favIconUrl || "" } });
        try { chrome.runtime.sendMessage({ type: "GINNO_SEND_PAGE_ACK", ok: true }); } catch (e) {}
      } catch (e) {
        try { chrome.runtime.sendMessage({ type: "GINNO_SEND_PAGE_ACK", ok: false,
          error: String(e) }); } catch (e2) {}
      }
    })();
  }
  if (msg && msg.type === "GINNO_RECONNECT") {
    transport && transport.close();   // onTransportClosed → 重连(新端口生效)
    connectRelay();
  }
  if (msg && msg.type === "GINNO_STATUS_QUERY") {
    chrome.storage.local.get("relayStatus").then((st) => sendResponse(st || {}));
    return true;  // async response
  }
  return false;
});
