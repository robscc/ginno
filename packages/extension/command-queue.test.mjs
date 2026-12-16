import assert from "node:assert/strict";
import { webcrypto } from "node:crypto";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { setImmediate } from "node:timers/promises";
import { createContext, runInContext } from "node:vm";

// Keep the real frame handler, queue and tab filter. The tests supply their own transport.
const source = readFileSync(new URL("./src/background.js", import.meta.url), "utf8")
  .replace(/\nconnectRelay\(\);\s*$/, "\n");

function serviceWorker(runTool, { sendMessage = async () => {} } = {}) {
  const messages = [];
  const event = { addListener() {} };
  let debuggerAttaches = 0;
  const context = createContext({
    console, crypto: webcrypto, TextEncoder, clearTimeout() {}, setTimeout: () => 1, runTool,
    chrome: {
      storage: { local: { get: async () => ({}), set: async () => {} } },
      runtime: { onMessage: event, onInstalled: event, onStartup: event },
      debugger: { onEvent: event, onDetach: event, attach: async () => { debuggerAttaches++; } },
      tabs: {
        onRemoved: event, onUpdated: event, sendMessage,
        query: async () => [
          { id: 11, groupId: 10, title: "Ginno test tab", url: "https://example.test/" },
          { id: 12, groupId: -1, title: "Outside the group", url: "https://outside.test/" },
        ],
      },
      tabGroups: { query: async () => [{ id: 10, title: "Ginno" }] },
    },
  });
  runInContext(source, context);
  const evaluate = (code) => runInContext(code, context);
  const connect = (label) => {
    context.connection = { send(text) { messages.push({ label, ...JSON.parse(text) }); } };
    evaluate("transport = connection");
  };
  evaluate("invoke = runTool");
  connect("initial");
  const frame = (message) => {
    context.frameText = JSON.stringify(message);
    evaluate("onFrame(frameText, connection)");
  };
  return {
    messages, connect, evaluate, frame, debuggerAttaches: () => debuggerAttaches,
    call: (id, tool = "browser_navigate") => frame({ id, method: "tools/invoke", params: { tool, arguments: { id } } }),
    cancel: (id) => frame({ method: "tools/cancel", params: { id } }),
  };
}

test("a missing fill result cannot replay an action on a re-injected page", async () => {
  const worker = serviceWorker();
  worker.evaluate(`
    globalThis.fills = 0;
    globalThis.injections = 0;
    globalThis.__ginnoBridge = { fill() { fills++; } };
    ensureScripts = async (_, force) => { if (force) injections++; };
    evalInPage = async (_, expression) => eval(expression);
  `);
  await assert.rejects(worker.evaluate(`formInput(11, {ref:"ref_1", value:"a"})`));
  assert.equal(worker.evaluate("fills"), 1);
  assert.equal(worker.evaluate("injections"), 0);
});

test("a missing bridge is repaired before the first input", async () => {
  const worker = serviceWorker();
  worker.evaluate(`
    globalThis.fills = 0;
    globalThis.injections = 0;
    ensureScripts = async (_, force) => {
      if (!force) return;
      injections++;
      globalThis.__ginnoBridge = { fill() { fills++; return {success:true,fieldName:"email"}; } };
    };
    evalInPage = async (_, expression) => eval(expression);
  `);
  assert.equal(await worker.evaluate(`formInput(11, {ref:"ref_1", value:"a"})`), "Filled ref_1 (field: email)");
  assert.equal(worker.evaluate("fills"), 1);
  assert.equal(worker.evaluate("injections"), 1);
});

test("unacknowledged scrolling and file target marking stop before CDP input", async () => {
  const worker = serviceWorker();
  worker.evaluate(`
    globalThis.calls = [];
    ensureScripts = async () => {};
    evalInPage = async (_, expression) => { calls.push(expression); return undefined; };
    cdp = async (_, method) => { calls.push(method); };
  `);
  await assert.rejects(worker.evaluate(`resolveRef(11, "ref_1")`));
  await assert.rejects(worker.evaluate(`fileUpload(11, {ref:"ref_2", paths:["dummy.txt"]})`));
  assert.equal(worker.evaluate("calls.length"), 2);
  assert.match(worker.evaluate("calls[0]"), /coords/);
  assert.match(worker.evaluate("calls[1]"), /markRef/);
});

test("tab listing still respects the group scope when the action queue is full", async () => {
  let finish;
  const running = new Promise((resolve) => { finish = resolve; });
  const seen = [];
  const worker = serviceWorker(async (_tool, args) => {
    seen.push(args.id);
    if (args.id === 1) await running;
    return [];
  });
  const capacity = 128;
  const overflow = capacity + 2; // One active command plus a full waiting queue.
  for (let id = 1; id < overflow; id++) worker.call(id);
  assert.equal(worker.evaluate("queue.length"), capacity);
  worker.call(overflow);
  worker.call(overflow + 1, "browser_tabs_context");
  await setImmediate();
  assert.equal(worker.messages.find((entry) => entry.id === overflow).error.code, "QUEUE_FULL");
  const listing = worker.messages.find((entry) => entry.id === overflow + 1).result.content[0].text;
  assert.match(listing, /tabId=11/);
  assert.doesNotMatch(listing, /tabId=12/);
  assert.equal(worker.debuggerAttaches(), 0);
  assert.deepEqual(seen, [1]);
  worker.cancel(2);
  worker.call(overflow + 2);
  finish();
  await setImmediate();
  assert.deepEqual(seen, [1, ...Array.from({ length: capacity - 1 }, (_, i) => i + 3), overflow + 2]);
});

test("a disconnect discards waiting actions and keeps old replies off the new connection", async () => {
  let finish;
  const running = new Promise((resolve) => { finish = resolve; });
  const seen = [];
  const worker = serviceWorker(async (_tool, args) => {
    seen.push(args.id);
    if (args.id === 1) await running;
    return [];
  });
  worker.call(1);
  worker.call(2);
  worker.evaluate("onTransportClosed()");
  assert.equal(worker.evaluate("S.stopRequested"), true);
  worker.connect("new");
  worker.call(3);
  finish();
  await setImmediate();
  assert.deepEqual(seen, [1, 3]);
  assert.deepEqual(worker.messages.map(({ label, id }) => ({ label, id })), [{ label: "new", id: 3 }]);
  assert.equal(worker.evaluate("S.stopRequested"), false);
});

test("a pending page indicator acknowledgement does not hold the queue", async () => {
  const notifications = [];
  const worker = serviceWorker(async () => [{ type: "text", text: "done" }], {
    sendMessage: (_tab, message) => {
      notifications.push(message.type);
      return new Promise(() => {});
    },
  });
  worker.evaluate("mostRecentToolTab = 11");
  worker.call(1);
  worker.call(2);
  await setImmediate();
  assert.deepEqual(notifications, ["SHOW_BORDER", "SHOW_BORDER"]);
  assert.deepEqual(worker.messages.map(({ id }) => id), [1, 2]);
});

test("page snapshots bind both sides of the read to one document without exporting the URL", async () => {
  const worker = serviceWorker();
  worker.evaluate(`
    globalThis.loader = "a";
    globalThis.calls = [];
    cdp = async (_, method) => {
      calls.push(method);
      return { frameTree: { frame: { loaderId: loader, url: "https://example.test/?private" } } };
    };
    evalBridge = async () => ({ tree: "[ref_1] button", truncated: false });
  `);
  const read = () => worker.evaluate("readPage(11, {snapshot: true})");
  const legacy = await worker.evaluate("readPage(11, {})");
  assert.deepEqual({ ...legacy }, { type: "text", text: "[ref_1] button" });
  assert.equal(worker.evaluate("calls.length"), 0);
  const first = await read();
  assert.match(first.pageKey, /^[0-9a-f]{64}$/);
  assert.equal(first.truncated, false);
  assert.deepEqual([...worker.evaluate("calls")], ["Page.getFrameTree", "Page.getFrameTree"]);
  worker.evaluate('loader = "b"');
  assert.notEqual((await read()).pageKey, first.pageKey);
  worker.evaluate('evalBridge = async () => { loader = "c"; return {tree: "changed"}; }');
  await assert.rejects(read(), /Page changed/);
});

test("dispatch is authorized once at dequeue, with no replay on cancellation or veto", async () => {
  const calls = [];
  let release;
  const held = new Promise(resolve => { release = resolve; });
  const w = serviceWorker(async (_tool, args) => {
    if (args.id === 0) await held;
    else calls.push(args.id);
    return [];
  });
  w.frame({id: 0, method: "tools/invoke", params: {tool: "browser_js", dispatchCheck: true, arguments: {id: 0}}});
  for (const id of [1, 2, 3]) {
    w.frame({id, method: "tools/invoke", params: {tool: "browser_js", dispatchCheck: true, arguments: {id}}});
  }
  assert.deepEqual(w.messages, []);
  release();
  await setImmediate();
  assert.deepEqual(w.messages.filter(m => m.method === "tools/ready").map(m => m.id), [1]);
  w.frame({id: 2, method: "tools/dispatch", allow: true});
  w.frame({id: 1, method: "tools/dispatch", allow: false});
  await setImmediate();
  assert.deepEqual(calls, []);
  w.cancel(2);
  await setImmediate();
  for (let i = 0; i < 2; ++i) w.frame({id: 3, method: "tools/dispatch", allow: true});
  await setImmediate();
  assert.deepEqual(calls, [3]);
});
