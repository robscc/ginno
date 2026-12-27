/* ------------------------------------------------------------ tools (16) */

async function invoke(tool, a) {
  const needsTab = tool !== "browser_tabs_create" && tool !== "browser_stop" && tool !== "browser_handoff";
  let tabId = a.tabId;
  if (needsTab) {
    if (!tabId) throw new Error("tabId is required. Call browser_tabs_context first.");
    const stale = () => a.expectedRevision !== undefined && a.expectedRevision !== (revisions.get(tabId) || 0);
    if (a.expectedOrigin) {
      const t = (await ginnoTabs()).find(tab => tab.id === tabId);
      if (!t || !t.url || t.pendingUrl || stale() ||
          (t.url === "about:blank" ? t.url : new URL(t.url).origin) !== a.expectedOrigin) {
        throw Object.assign(new Error("CUA_STALE"), {beforeDispatch: true});
      }
    }
    mostRecentToolTab = tabId;
    const source = activeCommand.source;
    await watchTab(await chrome.tabs.get(tabId), source);
    await ensureAttached(tabId);
    if (source !== transport || activeCommand.interrupted || stale()) {
      throw Object.assign(new Error("Browser changed before dispatch; observe again"), {beforeDispatch: true});
    }
    buf(tabId);
  }
  switch (tool) {
    case "browser_computer": return computer(tabId, a);
    case "browser_read_page": return [await readPage(tabId, a)];
    case "browser_find": return [textBlock(await findEls(tabId, a))];
    case "browser_form_input": return [textBlock(await formInput(tabId, a))];
    case "browser_navigate": return [textBlock(await navigate(tabId, a))];
    case "browser_page_text": return [textBlock(await pageText(tabId, a))];
    case "browser_js": return [textBlock(await jsTool(tabId, a))];
    case "browser_console": return [textBlock(consoleTool(tabId, a))];
    case "browser_network": return [textBlock(networkTool(tabId, a))];
    case "browser_file_upload": return [textBlock(await fileUpload(tabId, a))];
    case "browser_resize_window": return [textBlock(await resizeWindow(tabId, a))];
    case "browser_tabs_create": return [textBlock(await tabsCreate(a))];
    case "browser_tabs_close": return [textBlock(await tabsClose(a))];
    case "browser_handoff": return [textBlock(L(
      "The extension-track handoff is rendered by Ginno's UI; this call has been forwarded.",
      "扩展轨 handoff 由 Ginno 侧 UI 承载;此调用已转交。"))];
    case "browser_stop": S.stopRequested = true; return [textBlock(L("Stop requested.", "已请求停止。"))];
    default: throw new Error(L(`Unknown tool: ${tool}`, `未知工具: ${tool}`));
  }
}

async function resolveRef(tabId, ref) {
  const c = await bridgeAction(tabId, "__ginnoAT", "coords", ref, true);
  if (!c) throw new Error(`Element not found: ${ref}. Use browser_read_page or browser_find to get a fresh ref.`);
  return c;
}

async function computer(tabId, a) {
  const action = a.action;
  const mods = parseModifiers(a.modifiers);
  let coord = a.coordinate;
  if (a.ref && ["left_click", "right_click", "double_click", "triple_click", "hover", "scroll_to"].includes(action)) {
    const c = await resolveRef(tabId, a.ref);
    if (action === "scroll_to") return textBlock(`Scrolled to ${a.ref} at (${Math.round(c.x)}, ${Math.round(c.y)})`);
    coord = [c.x, c.y];
  }
  if (coord) coord = mapCoords(tabId, coord[0], coord[1]);
  const px = (v) => Math.round(v);

  if (["left_click", "right_click", "double_click", "triple_click"].includes(action)) {
    if (!coord) throw new Error(L(`computer "${action}" requires coordinate or ref`, `computer "${action}" 需要 coordinate 或 ref`));
    const button = action === "right_click" ? "right" : "left";
    const count = action === "double_click" ? 2 : action === "triple_click" ? 3 : 1;
    void notifyTab(tabId, { type: "SHOW_HIGHLIGHT", ref: a.ref });
    await cdp(tabId, "Input.dispatchMouseEvent", { type: "mouseMoved", x: coord[0], y: coord[1], modifiers: mods });
    await sleep(50);
    await cdp(tabId, "Input.dispatchMouseEvent", { type: "mousePressed", x: coord[0], y: coord[1], button, clickCount: count, modifiers: mods });
    await sleep(50);
    await cdp(tabId, "Input.dispatchMouseEvent", { type: "mouseReleased", x: coord[0], y: coord[1], button, clickCount: count, modifiers: mods });
    const label = { left_click: "Clicked", right_click: "Right-clicked", double_click: "Double-clicked", triple_click: "Triple-clicked" }[action];
    return textBlock(`${label} at (${px(coord[0])}, ${px(coord[1])})`);
  }
  if (action === "hover") {
    await cdp(tabId, "Input.dispatchMouseEvent", { type: "mouseMoved", x: coord[0], y: coord[1] });
    return textBlock(`Hovered at (${px(coord[0])}, ${px(coord[1])})`);
  }
  if (action === "left_click_drag") {
    const s = mapCoords(tabId, a.start_coordinate[0], a.start_coordinate[1]);
    await cdp(tabId, "Input.dispatchMouseEvent", { type: "mouseMoved", x: s[0], y: s[1], modifiers: mods });
    await sleep(50);
    await cdp(tabId, "Input.dispatchMouseEvent", { type: "mousePressed", x: s[0], y: s[1], button: "left", clickCount: 1, modifiers: mods });
    let release = s;
    try {
      await sleep(50);
      await cdp(tabId, "Input.dispatchMouseEvent", { type: "mouseMoved", x: coord[0], y: coord[1], modifiers: mods });
      release = coord;
      await sleep(100);
    } finally {
      await cdp(tabId, "Input.dispatchMouseEvent", { type: "mouseReleased", x: release[0], y: release[1], button: "left", clickCount: 1, modifiers: mods });
    }
    return textBlock(`Dragged from (${px(s[0])},${px(s[1])}) to (${px(coord[0])},${px(coord[1])})`);
  }
  if (action === "type") {
    let typed = 0;
    for (const ch of a.text || "") {
      if (S.stopRequested) break;
      if (ch === "\n" || ch === "\r") {
        await cdp(tabId, "Input.dispatchKeyEvent", { type: "keyDown", key: "Enter", code: "Enter", windowsVirtualKeyCode: 13, nativeVirtualKeyCode: 13 });
        await cdp(tabId, "Input.dispatchKeyEvent", { type: "keyUp", key: "Enter", windowsVirtualKeyCode: 13, nativeVirtualKeyCode: 13 });
      } else {
        const code = ch.charCodeAt(0);
        await cdp(tabId, "Input.dispatchKeyEvent", { type: "keyDown", key: ch, windowsVirtualKeyCode: code, nativeVirtualKeyCode: code });
        try {
          await cdp(tabId, "Input.dispatchKeyEvent", { type: "char", key: ch, text: ch, unmodifiedText: ch, windowsVirtualKeyCode: code, nativeVirtualKeyCode: code });
        } finally {
          await cdp(tabId, "Input.dispatchKeyEvent", { type: "keyUp", key: ch, windowsVirtualKeyCode: code, nativeVirtualKeyCode: code });
        }
      }
      await sleep(20);
      typed++;
    }
    return textBlock(`Typed ${typed} characters`);
  }
  if (action === "key") {
    const parts = String(a.text || "").split("+").map((s) => s.trim());
    const main = KEY_MAP[parts[parts.length - 1].toLowerCase()] || parts[parts.length - 1];
    const m = parseModifiers(parts.slice(0, -1).join("+"));
    const vk = VK[main];
    const n = Math.min(a.repeat || 1, 100);
    let done = 0;
    for (let i = 0; i < n; i++) {
      if (S.stopRequested) break;
      const base = { key: main, modifiers: m, ...(vk ? { windowsVirtualKeyCode: vk, nativeVirtualKeyCode: vk } : {}) };
      await cdp(tabId, "Input.dispatchKeyEvent", { type: "keyDown", ...base });
      await cdp(tabId, "Input.dispatchKeyEvent", { type: "keyUp", ...base });
      done++;
    }
    return textBlock(`Pressed key: ${a.text}${done > 1 ? ` (${done}x)` : ""}`);
  }
  if (action === "scroll") {
    const dir = a.scroll_direction || "down";
    const amt = Math.min(a.scroll_amount || 3, 10);
    const c = coord || [640, 360];
    const d = { up: [0, -100], down: [0, 100], left: [-100, 0], right: [100, 0] }[dir];
    await cdp(tabId, "Input.dispatchMouseEvent", { type: "mouseWheel", x: c[0], y: c[1], deltaX: d[0] * amt, deltaY: d[1] * amt });
    await sleep(200);
    return textBlock(`Scrolled ${dir} x${amt}`);
  }
  if (action === "screenshot" || action === "zoom") return await screenshot(tabId, a);
  if (action === "wait") {
    await sleep(Math.min(a.duration || 1, 10) * 1000);
    return textBlock(`Waited ${a.duration || 1}s`);
  }
  throw new Error(L(`Unknown computer action "${action}"`, `未知 computer action "${action}"`));
}

async function screenshot(tabId, a) {
  const t0 = Date.now();
  const prog = (stage, extra) => sendProgress({
    tool: "browser_computer", action: a.action || "screenshot", tabId,
    quality: a.quality || "low", stage, elapsedMs: Date.now() - t0, ...extra,
  });
  const q = { low: 5, medium: 40, high: 60 }[a.quality || "low"] || 5;
  const params = { format: "jpeg", quality: q, captureBeyondViewport: false };
  if (a.action === "zoom" && a.region) {
    const [x1, y1] = mapCoords(tabId, a.region[0], a.region[1]);
    const [x2, y2] = mapCoords(tabId, a.region[2], a.region[3]);
    params.clip = { x: Math.min(x1, x2), y: Math.min(y1, y2), width: Math.abs(x2 - x1), height: Math.abs(y2 - y1), scale: 1 };
  }
  let data = null;
  prog("capture_started", { attempt: 1 });
  for (const fromSurface of [true, false]) {
    try {
      params.fromSurface = fromSurface;
      const out = await cdp(tabId, "Page.captureScreenshot", params);
      if (out && out.data) { data = out.data; break; }
    } catch (e) { prog("capture_failed", { error: e.message }); }
  }
  if (!data) throw new Error(L(
    "Screenshot failed: the page may be in an error state; browser_navigate to a valid page first.",
    "截图失败:页面可能处于错误状态,请先 browser_navigate 到有效页面。"));
  const vp = await evalInPage(tabId,
    "({w: window.innerWidth, h: window.innerHeight})").catch(() => ({ w: 1280, h: 720 }));
  // decode jpeg dims
  const bin = atob(data);
  let sw = vp.w, sh = vp.h;
  for (let i = 2; i + 9 < bin.length; i++) {
    if (bin.charCodeAt(i) !== 0xff) continue;
    const m = bin.charCodeAt(i + 1);
    if (m >= 0xc0 && m <= 0xcf && ![0xc4, 0xc8, 0xcc].includes(m)) {
      sh = bin.charCodeAt(i + 5) * 256 + bin.charCodeAt(i + 6);
      sw = bin.charCodeAt(i + 7) * 256 + bin.charCodeAt(i + 8);
      break;
    }
  }
  S.screenshotCtx.set(tabId, { vw: vp.w, vh: vp.h, sw, sh });
  prog("completed", { sizeKb: Math.round(data.length * 0.75 / 1024) });
  return [textBlock(`Screenshot captured (${sw}x${sh}, quality=${a.quality || "low"}, jpeg=${q})`), imageBlock(data)];
}

async function readPage(tabId, a) {
  async function documentIdentity() {
    const { frameTree: { frame } } = await cdp(tabId, "Page.getFrameTree");
    if (!frame.loaderId) throw new Error("Page identity unavailable");
    return JSON.stringify([frame.loaderId, frame.url, frame.urlFragment]);
  }
  const before = a.snapshot && await documentIdentity();
  const out = await evalBridge(tabId,
    `globalThis.__ginnoAT && __ginnoAT.generate({mode: ${JSON.stringify(a.filter || "all")},` +
    ` depth: ${a.depth || 15}, max_chars: ${a.max_chars || 50000},` +
    ` ref_id: ${JSON.stringify(a.ref_id || "")}})`);
  if (!out || out.error) throw new Error((out && out.error) || L(
    "Accessibility tree unavailable (the page may still be loading)",
    "无障碍树不可用(页面可能还在加载)"));
  if (!a.snapshot) return textBlock(out.tree);
  if (before !== await documentIdentity()) throw new Error("Page changed during read");
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(before));
  const pageKey = Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, "0")).join("");
  return { ...textBlock(out.tree), pageKey, truncated: out.truncated };
}

async function findEls(tabId, a) {
  const out = await evalBridge(tabId,
    `globalThis.__ginnoBridge && __ginnoBridge.find(${JSON.stringify(a.query || "")}, ${a.max_results || 20})`);
  const rows = (out && out.results) || [];
  if (!rows.length) return L(
    `[find] No elements matching "${a.query}". Note: find matches literally — use words that actually appear on the page, or browse with browser_read_page.`,
    `[find] 没有匹配 "${a.query}" 的元素。注意 find 只做字面匹配——换用页面上实际出现的词,或用 browser_read_page 直接浏览。`);
  return "[find] " + a.query + "\n" + rows.map((r) => `[${r.ref}] ${r.role} "${r.text}" (score ${r.score})`).join("\n");
}

async function formInput(tabId, a) {
  const out = await bridgeAction(tabId, "__ginnoBridge", "fill", a.ref, a.value);
  if (!out || !out.success) throw new Error((out && out.error) || L("form_input failed", "form_input 失败"));
  return `Filled ${a.ref} (field: ${out.fieldName})`;
}

async function pageText(tabId, a) {
  const out = await evalBridge(tabId,
    `globalThis.__ginnoBridge && __ginnoBridge.pageText(${a.max_chars || 50000})`);
  if (!out || out.error) throw new Error((out && out.error) || L(
    "Page text unavailable — the page may still be loading, or it navigated "
    + "and dropped the injected script. Re-run browser_navigate on this tab "
    + "to re-establish it (or fall back to browser_js, which needs no script).",
    "正文抽取不可用——页面可能还在加载,或刚刚跳转导致注入的脚本失效。"
    + "对该 tab 重新执行一次 browser_navigate 即可恢复"
    + "(或退回 browser_js,它不依赖注入脚本)。"));
  return `Title: ${out.title}\nURL: ${out.url}\n\n${out.content}`;
}

async function jsTool(tabId, a) {
  const code = a.text || "";
  const wrapped =
    "(function(){try{var v=eval(" + JSON.stringify("(" + code + "\n)") + ");" +
    "return {ok:true,value:v}}catch(e1){try{eval(" + JSON.stringify(code) + ");" +
    "return {ok:true,value:undefined}}catch(e2){return {ok:false,error:e2.message||String(e2)}}}})()";
  const out = await evalInPage(tabId, wrapped);
  if (!out || out.ok === false) throw new Error(L("JavaScript execution failed: ", "JavaScript 执行失败: ") + (out && out.error));
  const v = out.value;
  if (v === undefined) return "undefined";
  if (typeof v === "string") return v;
  return JSON.stringify(v, null, 2);
}

function consoleTool(tabId, a) {
  const b = buf(tabId);
  let rows = [...b.console];
  if (a.onlyErrors) rows = rows.filter((r) => r.type === "error" || r.type === "exception");
  if (a.pattern) {
    let rx;
    try { rx = new RegExp(a.pattern, "i"); } catch (e) { return `Invalid pattern: ${a.pattern}`; }
    rows = rows.filter((r) => rx.test(r.args));
  }
  rows = rows.slice(-(a.limit || 100));
  if (a.clear) b.console = [];
  if (!rows.length) return "No console messages recorded";
  const lines = rows.map((r) => {
    const ts = new Date(r.timestamp).toISOString().split("T")[1].slice(0, 8);
    return `[${ts}] [${r.type.toUpperCase().padEnd(9)}] ${r.args}`;
  });
  return `Console messages (${rows.length}${a.clear ? ", buffer cleared" : ""}):\n\n${lines.join("\n")}`;
}

function networkTool(tabId, a) {
  const b = buf(tabId);
  let rows = [...b.network];
  if (a.urlPattern) rows = rows.filter((r) => r.url.includes(a.urlPattern));
  rows = rows.slice(-(a.limit || 100));
  if (a.clear) b.network = [];
  if (!rows.length) return "No network requests recorded";
  const lines = rows.map((r) =>
    `${r.method.padEnd(4)} ${String(r.status == null ? "pending" : r.status).padStart(7)} [${String(r.type).slice(0, 10).padEnd(10)}] ${r.url}`);
  return `Network requests (${rows.length}${a.clear ? ", buffer cleared" : ""}):\n\n${lines.join("\n")}`;
}

async function fileUpload(tabId, a) {
  await ensureScripts(tabId);
  const paths = a.paths || [];
  const attr = "data-ginno-file-ref";
  if (!paths.length) throw new Error(L("paths must not be empty", "paths 不能为空"));
  if (a.ref) {
    const marked = await bridgeAction(tabId, "__ginnoAT", "markRef", a.ref, attr);
    if (marked !== true) throw new Error(L("File input not confirmed. Inspect the page again.", "未确认文件输入框，请重新查看页面。"));
    try {
      const doc = await cdp(tabId, "DOM.getDocument");
      const sel = await cdp(tabId, "DOM.querySelector", {
        nodeId: doc.root.nodeId, selector: `input[type="file"][${attr}="1"]`,
      });
      if (!sel.nodeId) throw new Error(L("Failed to locate the file input's DOM node", "未能定位文件输入框的 DOM 节点"));
      await cdp(tabId, "DOM.setFileInputFiles", { files: paths, nodeId: sel.nodeId });
    } finally {
      await evalInPage(tabId, `globalThis.__ginnoAT && __ginnoAT.clearMark(${JSON.stringify(a.ref)}, ${JSON.stringify(attr)})`).catch(() => {});
    }
    await sleep(300);
    const check = await evalInPage(tabId,
      `(function(){var at=globalThis.__ginnoAT;var el=at&&at.resolve(${JSON.stringify(a.ref)});` +
      `if(!el||el.tagName!=='INPUT'||el.type!=='file')return {ok:false,error:'input not found'};` +
      `var names=${JSON.stringify(paths)}.map(function(p){return String(p).split(/[\\\\/]/).pop()});` +
      `var files=Array.from(el.files||[]);` +
      `if(files.length!==names.length)return {ok:false,error:'期望 '+names.length+' 个文件,页面实际 '+files.length+' 个'};` +
      `return {ok:true,files:files.map(function(f){return {name:f.name,size:f.size}})}})()`);
    if (!check || !check.ok) throw new Error((check && check.error) || L("File selection verification failed", "文件选择校验失败"));
    return `Files selected: ${check.files.map((f) => `${f.name} (${f.size}B)`).join(", ")}`;
  }
  // triggerRef mode: intercept the file chooser (设计 §4.5)。两跳场景:按钮先弹
  // 菜单(「上传文件/上传文件夹/…」)再开文件选择器 —— 与 chooser 竞速轮询
  // 菜单候选,命中则代点「上传文件」项,避开文件夹/目录选项(QwenWork 同款策略)。
  if (!a.triggerRef) throw new Error(L(
    "Requires ref(input[type=file]) or triggerRef(the upload button)",
    "需要 ref(input[type=file])或 triggerRef(上传按钮)"));
  await cdp(tabId, "Page.setInterceptFileChooserDialog", { enabled: true });
  try {
    const chooserP = waitForFileChooser(tabId, 15000);
    const c = await resolveRef(tabId, a.triggerRef);
    await cdp(tabId, "Input.dispatchMouseEvent", { type: "mouseMoved", x: c.x, y: c.y });
    await cdp(tabId, "Input.dispatchMouseEvent", { type: "mousePressed", x: c.x, y: c.y, button: "left", clickCount: 1 });
    await cdp(tabId, "Input.dispatchMouseEvent", { type: "mouseReleased", x: c.x, y: c.y, button: "left", clickCount: 1 });
    // 竞速:chooser 直接开 → 用之;菜单候选先出现 → 代点后再等 chooser
    const raced = await Promise.race([
      chooserP.then((ch) => ({ kind: "chooser", ch })),
      findUploadMenuItem(tabId, 4000).then((m) => ({ kind: "menu", m })),
    ]);
    let chooser;
    if (raced.kind === "menu" && raced.m) {
      const mc = await resolveRef(tabId, raced.m.ref);
      await cdp(tabId, "Input.dispatchMouseEvent", { type: "mouseMoved", x: mc.x, y: mc.y });
      await cdp(tabId, "Input.dispatchMouseEvent", { type: "mousePressed", x: mc.x, y: mc.y, button: "left", clickCount: 1 });
      await cdp(tabId, "Input.dispatchMouseEvent", { type: "mouseReleased", x: mc.x, y: mc.y, button: "left", clickCount: 1 });
      chooser = await chooserP;
    } else {
      chooser = await chooserP;
    }
    if (!chooser.backendNodeId) throw new Error(L(
      "The file chooser opened, but no target file input was found",
      "文件选择器打开了,但没有目标文件输入框"));
    await cdp(tabId, "DOM.setFileInputFiles", { files: paths, backendNodeId: chooser.backendNodeId });
    const via = raced.kind === "menu" && raced.m
      ? L(` (via menu "${raced.m.text}")`, `(经菜单「${raced.m.text}」)`)
      : "";
    return `Files selected via file-chooser interception${via}: ${paths.join(", ")}`;
  } finally {
    await cdp(tabId, "Page.setInterceptFileChooserDialog", { enabled: false }).catch(() => {});
  }
}

function waitForFileChooser(tabId, timeoutMs) {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      chrome.debugger.onEvent.removeListener(h);
      reject(new Error(L(
        `No file chooser opened within ${Math.round(timeoutMs / 1000)}s. `
        + "Make sure triggerRef points at the button that opens the file chooser.",
        `${Math.round(timeoutMs / 1000)}s 内没有文件选择器打开。`
        + "请确认 triggerRef 指向的是打开文件选择器的按钮。")));
    }, timeoutMs);
    function h(src, method, p) {
      if (src.tabId === tabId && method === "Page.fileChooserOpened") {
        clearTimeout(timer);
        chrome.debugger.onEvent.removeListener(h);
        resolve(p || {});
      }
    }
    chrome.debugger.onEvent.addListener(h);
  });
}

/* 轮询可见的「上传文件」菜单项(排除文件夹/目录),返回 {ref, text}。 */
async function findUploadMenuItem(tabId, timeoutMs) {
  await ensureScripts(tabId);
  const t0 = Date.now();
  const expr = `(function(){
    var up = /(upload\s*file|上传文件|选择文件|select\s*file|upload\s*document|上传文档)/i;
    var no = /(folder|文件夹|directory|目录|批量|batch)/i;
    var els = document.querySelectorAll('li,div[role="menuitem"],button,a,span');
    for (var i = 0; i < els.length; i++) {
      var el = els[i];
      var txt = ((el.getAttribute && (el.getAttribute('aria-label') || el.title)) ||
                 (el.textContent || '')).trim().slice(0, 60);
      if (!txt || !up.test(txt) || no.test(txt)) continue;
      var r = el.getBoundingClientRect();
      var cs = window.getComputedStyle(el);
      if (cs.visibility === 'hidden' || cs.display === 'none' || r.width < 4 || r.height < 4) continue;
      var at = globalThis.__ginnoAT;
      if (!at) return null;
      return { ref: at.refFor(el), text: txt };
    }
    return null;
  })()`;
  while (Date.now() - t0 < timeoutMs) {
    try {
      const hit = await evalInPage(tabId, expr);
      if (hit && hit.ref) return hit;
    } catch (e) { /* 页面还在变化 */ }
    await sleep(150);
  }
  return null;
}

async function resizeWindow(tabId, a) {
  const win = await chrome.windows.get((await chrome.tabs.get(tabId)).windowId);
  await chrome.windows.update(win.id, {
    width: Math.max(400, Math.min(a.width || 1280, 7680)),
    height: Math.max(300, Math.min(a.height || 800, 4320)),
  });
  S.screenshotCtx.delete(tabId);
  return `Resized window to ${a.width}x${a.height}`;
}

async function readTabIdentity(id, source, tabId) {
  try {
    // Only Chrome's control plane supplies identity, never title or page script.
    const tab = (await ginnoTabs()).find(t => t.id === tabId);
    if (!tab || !tab.url || tab.pendingUrl) throw new Error();
    send({ id, result: { tabId: tab.id, url: tab.url, revision: revisions.get(tabId) || 0 } }, source);
  } catch {
    sendError(id, "CUA_IDENTITY_UNAVAILABLE", "Refresh tabs and retry", source);
  }
}

async function readTabList(id, source) {
  // The Chrome tabs API can answer while a page operation is waiting for CDP.
  try {
    sendResult(id, [textBlock(await tabsContext())], source);
  } catch (e) {
    sendError(id, "TOOL_ERROR", (e && e.message) || String(e), source);
  }
}

async function tabsContext() {
  const tabs = await ginnoTabs();
  if (!tabs.length) return L(
    "The Ginno tab group is empty. Create one with browser_tabs_create (it joins the group).",
    "当前 Ginno 标签组为空。用 browser_tabs_create 新开一个(它会进组)。");
  const rows = [];
  for (const t of tabs) {
    let site = "[restricted]";
    try {
      if (t.url === "about:blank") site = t.url;
      else if (/^https?:\/\//.test(t.url)) site = new URL(t.url).origin;
    } catch { /* no origin to expose */ }
    rows.push(`- tabId=${t.id} ${site}`);
  }
  return "[tabs]\n" + rows.join("\n");
}

async function tabsCreate(a) {
  const source = activeCommand.source;
  const tab = await chrome.tabs.create({ url: a.url || "about:blank", active: false });
  await watchTab(tab, source);
  await groupTab(tab.id);
  return `Created tab tabId=${tab.id}`;
}

async function tabsClose(a) {
  const tabId = a.tabId;
  const mine = await ginnoTabs();
  if (!mine.some((t) => t.id === tabId)) throw new Error(L(
    `tabId=${tabId} is not in the Ginno tab group; tabs outside the group cannot be closed.`,
    `tabId=${tabId} 不在 Ginno 标签组内;不能关闭组外的标签。`));
  await chrome.tabs.remove(tabId);
  return `Closed tab ${tabId}`;
}

async function navigate(tabId, a) {
  let url = String(a.url || "").trim();
  S.beforeunload.set(tabId, { policy: a.force ? "accept" : "dismiss" });
  const t0 = Date.now();
  if (url === "back" || url === "forward") {
    await chrome.tabs.goBack?.(tabId) || await evalInPage(tabId, `history.${url}()`).catch(() => {});
    await waitComplete(tabId, 5000);
  } else {
    if (!/^[a-z][a-z0-9+.-]*:\/\//i.test(url)) url = "https://" + url;
    if (/^(chrome|edge|devtools|view-source|javascript|chrome-extension):/.test(url) && url !== "about:blank") {
      throw new Error(`Blocked URL: ${url}`);
    }
    await chrome.tabs.update(tabId, { url });
    await waitComplete(tabId, 10000);
  }
  await sleep(300);
  const tab = await chrome.tabs.get(tabId);
  const pol = S.beforeunload.get(tabId) || {};
  S.beforeunload.delete(tabId);
  if (pol.result && pol.result.handled && !pol.result.accepted) {
    throw new Error(L(
      "The page's beforeunload handler blocked the navigation (unsaved changes; kept per the default policy). To discard them, retry with force=true.",
      "页面的 beforeunload 处理器拦下了导航(有未保存的更改,已按默认策略保留)。确认要丢弃更改请带 force=true 重试。"));
  }
  const dur = ((Date.now() - t0) / 1000).toFixed(1);
  return `Navigated to: ${tab.url}\nTitle: ${tab.title}\nDuration: ${dur}s`;
}

async function waitComplete(tabId, timeoutMs) {
  const t0 = Date.now();
  while (Date.now() - t0 < timeoutMs) {
    try {
      const t = await chrome.tabs.get(tabId);
      if (t.status === "complete") return true;
    } catch (e) { return false; }
    await sleep(100);
  }
  return false;
}
