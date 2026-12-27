/* ------------------------------------------------------------------ relay */

async function savedPort() {
  const { relayPort } = await chrome.storage.local.get("relayPort");
  return relayPort || null;
}

function reportNativeDisconnect() {
  // Chrome exposes lastError only during the onDisconnect callback.
  const err = chrome.runtime.lastError;
  if (err) log("Native host disconnected", NATIVE_HOST, chrome.runtime.id, err.message);
}

async function nativeDiscoverPort() {
  return new Promise((resolve) => {
    let done = false;
    let port;
    try {
      port = chrome.runtime.connectNative(NATIVE_HOST);
    } catch (e) {
      return resolve(null);
    }
    const timer = setTimeout(() => finish(null), 3000);
    function finish(v) {
      if (done) return;
      done = true;
      clearTimeout(timer);
      try { port.disconnect(); } catch (e) {}
      S.nativePort = null;
      resolve(v);
    }
    port.onMessage.addListener((msg) => {
      if (msg && typeof msg.port === "number") finish(msg.port);
    });
    port.onDisconnect.addListener(() => {
      reportNativeDisconnect();
      finish(null);
    });
    try { port.postMessage({ type: "getPort" }); } catch (e) { finish(null); }
  });
}

async function resolvePort() {
  const viaNative = await nativeDiscoverPort();
  if (viaNative) return viaNative;
  const saved = await savedPort();
  return saved || DEFAULT_PORTS[0];
}

/* Transport layer: WS 主通道,native messaging 备用(设计 §2 —— WS 连不上
 * 时把 native host 整体降级为传输通道,帧协议一致,分块突破消息上限)。 */
let transport = null;        // {send(str), close()} | null
let transportKind = "";      // "websocket" | "native"

function send(obj, source = transport) {
  if (source && source === transport) {
    try { source.send(JSON.stringify(obj)); } catch (e) { log("send failed", e); }
  }
}

function onFrame(text, source) {
  if (source !== transport) return;
  let msg;
  try { msg = JSON.parse(text); } catch (e) { return; }
  if (msg.method === "ping") return send({ method: "pong" });
  if (msg.method === "configChanged") {
    const p = msg.params || {};
    const scope = p.tabScope === "all" ? "all" : "group";
    S.tabScope = scope;
    if (p.lang === "zh" || p.lang === "en") S.lang = p.lang;
    chrome.storage.local.set({ tabScope: scope, lang: S.lang });
    return;
  }
  if (msg.method === "browserHandoff" && Number.isInteger(msg.params?.tabId)) {
    interruptTab(msg.params.tabId);
    return;
  }
  if (msg.method === "stopToolExecution") {
    S.stopRequested = true;
    return;
  }
  if (msg.method === "replaced") {
    // 服务端告知本连接被新连接取代(即将被关):立刻抬高档位进入长退避
    // "让位"——否则按 1s 最小间隔重连会把对方也顶掉,形成每秒互踢死循环
    // (2026-11-18 实锤,全天 2900+ 条重连日志)。旧版本服务端不发此帧,
    // 行为不变。
    log("relay replaced by a newer connection; yielding");
    S.replacedByServer = true;
    S.reconnectAttempt = Math.max(S.reconnectAttempt, 5);
    return;
  }
  if (msg.method === "tools/dispatch") {
    if (activeCommand?.id === msg.id && activeCommand.source === source) {
      activeCommand.confirm?.(msg.allow === true);
    }
    return;
  }
  if (msg.method === "tools/cancel") {
    const id = msg.params?.id;
    if (typeof id === "number") {
      const waiting = queue.findIndex((command) => command.id === id);
      if (waiting !== -1) queue.splice(waiting, 1);
      else if (activeCommand?.id === id && activeCommand.source === source) {
        activeCommand.interrupted = S.stopRequested = true;
        activeCommand.confirm?.(false);
      }
    }
    return;
  }
  if (typeof msg.id === "number" && msg.method === "tabs/identity") {
    void readTabIdentity(msg.id, source, msg.params?.tabId);
    return;
  }
  if (typeof msg.id === "number" && msg.method === "tools/invoke") {
    const params = msg.params || {};
    if (params.tool === "browser_tabs_context") {
      void readTabList(msg.id, source);
    } else {
      enqueue(msg.id, params, source);
    }
  }
}

function wsTransport(port) {
  const ws = new WebSocket(`ws://127.0.0.1:${port}/extension/v2`);
  const t = {
    kind: "websocket",
    send: (s) => { if (ws.readyState === WebSocket.OPEN) ws.send(s); },
    close: () => { try { ws.close(); } catch (e) {} },
    ws,
  };
  return t;
}

/* native transport: relayData 帧 + relayDataChunk 分块重排(双向) */
const NATIVE_CHUNK = 256 * 1024;

function nativeTransport() {
  const port = chrome.runtime.connectNative(NATIVE_HOST);
  const chunks = new Map();    // messageId -> {count, parts: []}
  let nextId = 1;
  port.postMessage({ type: "relayConnect" });   // 打开到 sidecar 的桥
  const t = {
    kind: "native",
    send: (text) => {
      const id = `nm-${Date.now()}-${nextId++}`;
      const n = Math.ceil(text.length / NATIVE_CHUNK);
      if (n <= 1) {
        port.postMessage({ type: "relayData", messageId: id, encoding: "utf8", data: text });
        return;
      }
      for (let i = 0; i < n; i++) {
        port.postMessage({
          type: "relayDataChunk", messageId: id,
          chunkIndex: i, chunkCount: n, encoding: "utf8",
          data: text.slice(i * NATIVE_CHUNK, (i + 1) * NATIVE_CHUNK),
        });
      }
    },
    close: () => { try { port.disconnect(); } catch (e) {} },
    port,
  };
  port.onMessage.addListener((msg) => {
    if (!msg || typeof msg !== "object") return;
    if (msg.type === "relayData" && typeof msg.data === "string") {
      onFrame(msg.data, t);
    } else if (msg.type === "relayDataChunk") {
      let entry = chunks.get(msg.messageId);
      if (!entry) {
        entry = { count: msg.chunkCount, parts: [] };
        chunks.set(msg.messageId, entry);
      }
      entry.parts[msg.chunkIndex] = msg.data || "";
      if (entry.parts.filter(Boolean).length >= entry.count) {
        chunks.delete(msg.messageId);
        onFrame(entry.parts.join(""), t);
      }
    } else if (msg.error && transport === t) {
      log("native transport error:", msg.error);
      t.close();
      if (transport === t) onTransportClosed();
    }
  });
  port.onDisconnect.addListener(() => {
    reportNativeDisconnect();
    if (transport === t) onTransportClosed();
  });
  return t;
}

function sendResult(id, content, source) {
  send({ id, result: { content } }, source);
}
function sendError(id, code, message, source) {
  send({ id, error: { code, message } }, source);
}
function sendProgress(params) {
  send({ method: "tools/progress", params }, activeCommand?.source);
}

function textBlock(text) { return { type: "text", text }; }
function imageBlock(data, mime) { return { type: "image", data, mimeType: mime || "image/jpeg" }; }

async function connectRelay() {
  if (transport) return;   // already up (or connecting)
  const port = await resolvePort();
  // Ladder: WS → native transport → backoff. Native transport works even
  // when the WS port is blocked (browser policies / port conflicts).
  if (port) {
    const t = wsTransport(port);
    S.ws = t.ws;           // kept for status checks
    S.port = port;
    transport = t;
    transportKind = "websocket";
    let opened = false;
    t.ws.onopen = async () => {
      opened = true;
      S.connectedAt = Date.now();   // 退避重置移到 onTransportClosed(按存活时长)
      log("relay connected via websocket on port", port);
      await announce();
    };
    t.ws.onmessage = (ev) => onFrame(String(ev.data), t);
    t.ws.onclose = () => { if (transport === t) onTransportClosed(); };
    t.ws.onerror = () => {};
    setTimeout(async () => {
      if (transport === t && !opened) {
        log("ws failed, trying native transport");
        t.close();
        transport = null;
        S.ws = null;
        tryNativeTransport();
      }
    }, 2500);
    return;
  }
  tryNativeTransport();
}

function tryNativeTransport() {
  if (transport) return;
  let t = null;
  try {
    t = nativeTransport();
  } catch (e) {
    return scheduleReconnect();
  }
  transport = t;
  transportKind = "native";
  log("relay via native messaging transport");
  announce();
}

async function announce() {
  send({
    method: "extensionInfo",
    params: {
      version: chrome.runtime.getManifest().version,
      browserType: detectBrowser(),
      browserClientId: await browserClientId(),
      capabilities: ["mcp-tools", "fifo-command-queue", "tool-progress", "tab-identity", "browser-activity", "dispatch-check"],
      transport: transportKind,
    },
  });
  await chrome.action.setBadgeText({ text: "" });
  await chrome.action.setTitle({
    title: i18nMsg("ext_action_titleConnected", "Ginno Browser Connector · Connected"),
  });
  await chrome.storage.local.set({
    relayStatus: { connected: true, port: S.port, transport: transportKind,
                   connectedAt: Date.now(),
                   version: chrome.runtime.getManifest().version,
                   browserType: detectBrowser() },
  });
  if (transportKind === "native") { S.reconnectAttempt = 0; S.connectedAt = Date.now(); }
}

function onTransportClosed() {
  // 退避重置规则(2026-11-18 每秒重连风暴修复):连接存活≥STABLE_CONN_S 才算
  // 成功,断开时重置档位;短命连接(被顶掉/服务端重启)保留并累加档位——
  // 旧行为是 onopen 即重置,导致被服务端"新顶旧"踢掉后永远以 1s 最小间隔
  // 硬重试,双客户端互踢时每秒一轮、全天 2900+ 条重连。
  // 例外:收到 replaced(被新连接取代)时,即便刚稳定干活过,也抬高档位让位,
  // 否则两边各持 1s 重连会永久互踢。
  const lifeMs = S.connectedAt ? Date.now() - S.connectedAt : 0;
  if (S.replacedByServer) {
    S.replacedByServer = false;
    S.reconnectAttempt = Math.max(S.reconnectAttempt, 5);
  } else if (lifeMs >= STABLE_CONN_S * 1000) {
    S.reconnectAttempt = 0;
  }
  S.connectedAt = 0;
  watched.clear();
  queue.length = 0;
  if (activeCommand) S.stopRequested = true;
  transport = null;
  transportKind = "";
  S.ws = null;
  chrome.storage.local.set({ relayStatus: { connected: false } });
  scheduleReconnect();
}

/* 纯函数便于钉住行为(packages/extension/reconnect.test.mjs 从源码提取求值):
 * attempt 档位 → 指数退避 1s→2s→…→60s 封顶,±20% 抖动错峰。
 * rand 传 [0,1),生产用 Math.random()。 */
function nextReconnectDelayMs(attempt, rand) {
  const base = Math.min(RECONNECT_MIN_MS * Math.pow(2, attempt), RECONNECT_MAX_MS);
  return Math.round(base * (1 + ((rand - 0.5) * 2) * RECONNECT_JITTER));
}

function scheduleReconnect() {
  if (S.reconnectTimer) return;
  const delay = nextReconnectDelayMs(S.reconnectAttempt, Math.random());
  S.reconnectAttempt++;
  S.reconnectTimer = setTimeout(() => {
    S.reconnectTimer = null;
    connectRelay();
  }, delay);
}

function detectBrowser() {
  const ua = navigator.userAgent;
  return ua.includes("Edg/") ? "edge" : ua.includes("Chrome") ? "chrome" : "chromium";
}

async function browserClientId() {
  const { clientId } = await chrome.storage.local.get("clientId");
  if (clientId) return clientId;
  const id = crypto.randomUUID();
  await chrome.storage.local.set({ clientId: id });
  return id;
}
