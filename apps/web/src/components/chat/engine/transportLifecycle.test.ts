import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { SessionResourceManager } from "@/lib/sessionResources";
import type { SessionMeta } from "@/lib/types";
import { openSessionSocket, openSocket } from "@/lib/runtime";
import { useActivityChannel } from "./activityChannel";
import { armSocketReady, waitForSocketOpen } from "./connect";
import { createOpenSessionSocketNow } from "./socketOpen";
import type { EngineCtx } from "./ctx";

let cleanup: (() => void) | undefined;
vi.mock("react", async importOriginal => ({
  ...await importOriginal<typeof import("react")>(),
  useEffect: (fn: () => () => void) => { cleanup = fn(); },
}));
vi.mock("@/lib/runtime", () => ({
  openSessionSocket: vi.fn(), openSocket: vi.fn(), wsActivityUrl: () => "local",
  listRunning: async () => ({ sessions: [] }), listLastwordsPending: async () => ({}),
}));
vi.mock("@/lib/devswap/bus", () => ({ resyncDevSwapRun: vi.fn() }));
vi.mock("@/lib/notice", () => ({ pushNotice: vi.fn() }));

class Socket {
  static CONNECTING = 0;
  static OPEN = 1;
  readyState = 0;
  send = vi.fn();
  onopen?: () => void;
  onerror?: () => void;
  onclose?: () => void;
  onmessage?: (e: { data: string }) => void;
  open() { this.readyState = 1; this.onopen?.(); }
  close = vi.fn(() => { this.readyState = 3; this.onclose?.(); });
}
let sockets: Socket[];
beforeEach(() => {
  vi.useFakeTimers();
  vi.stubGlobal("WebSocket", Socket);
  vi.stubGlobal("window", new EventTarget());
  sockets = [];
  const create = () => {
    const socket = new Socket();
    sockets.push(socket);
    return socket as unknown as WebSocket;
  };
  vi.mocked(openSessionSocket).mockReset().mockImplementation(create);
  vi.mocked(openSocket).mockReset().mockImplementation(create);
});
afterEach(() => {
  cleanup?.();
  cleanup = undefined;
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

function setup() {
  const refs = Object.fromEntries([
    "sockets", "socketReady", "status", "lastSeen", "probeSeq", "liveBySession", "busyBySession",
    "reconcileTimer", "pingTimer", "watchTimer", "reconnTimer", "serverRunning", "compaction",
  ].map(name => [name + "Ref", { current: {} }]));
  const ctx = {
    ...refs, syncDisplay: vi.fn(), ioSeqRef: { current: 0 }, historyRef: { current: new Map() },
    curSessionIdRef: { current: "a" }, activeSidRef: { current: "a" },
    g: { setConnected: vi.fn(), reloadSessions: vi.fn(), reloadProviders: vi.fn() },
  } as unknown as EngineCtx;
  const resources = new SessionResourceManager({
    sessions: () => [], messages: () => [], history: () => undefined, replaceMessages: vi.fn(),
    memoryProtections: () => [], connectionProtected: () => true, abortPending: vi.fn(),
    sleepSocket: vi.fn(), warmHistory: vi.fn(), openSocket: sid => open(sid),
    isSocketOpen: sid => ctx.socketsRef.current[sid]?.readyState === Socket.OPEN,
  });
  resources.onSessionsChanged([{ id: "a" } as SessionMeta]);
  const shared = { ctx, coldActivity: { current: new Set<string>() }, getCurrentCtx: () => ctx,
    refreshSessionHistory: vi.fn() };
  const handle = vi.fn();
  const open = createOpenSessionSocketNow({
    ...shared, handle, resourcesRef: { current: resources }, missingSessionsRef: { current: new Set() },
    socketGenRef: { current: {} }, armSocketReady: sid => armSocketReady(ctx, sid),
    abandonLiveTurn: vi.fn(), confirmBackgroundRows: vi.fn(), showComposerHint: vi.fn(),
    clearSessionTimers: sid => {
      for (const ref of [ctx.pingTimerRef, ctx.watchTimerRef, ctx.reconcileTimerRef, ctx.reconnTimerRef]) {
        const timer = ref.current[sid];
        if (timer && (ref === ctx.pingTimerRef || ref === ctx.watchTimerRef)) clearInterval(timer);
        else if (timer) clearTimeout(timer);
        ref.current[sid] = null;
      }
    },
  });
  const useTestActivity = () => useActivityChannel({ ...shared, resources, runningTasks: { current: undefined },
    activitySnapshotRef: { current: { running: new Set(), waiting: new Set() } } });
  return { resources, open, handle, activity: useTestActivity, ...shared };
}

it("settles early close immediately and backs off repeated handshake failures", async () => {
  const { resources, ctx } = setup();
  resources.setActive("a");
  const ready = waitForSocketOpen(ctx, "a");
  sockets[0].close();
  expect(await ready).toBe(false);
  expect(vi.getTimerCount()).toBe(1);
  await vi.advanceTimersByTimeAsync(1000);
  sockets[1].close();
  await vi.advanceTimersByTimeAsync(1999);
  expect(sockets).toHaveLength(2);
  await vi.advanceTimersByTimeAsync(1);
  expect(sockets).toHaveLength(3);
});

it("does not report a previously opened socket as ready after close", async () => {
  const { resources, ctx } = setup();
  resources.setActive("a");
  sockets[0].open();
  sockets[0].close();
  expect(await waitForSocketOpen(ctx, "a")).toBe(false);
});

it("retires closing socket timers before replacement and ignores late frames and close", () => {
  const { resources, ctx, open, handle } = setup();
  resources.setActive("a");
  sockets[0].open();
  sockets[0].readyState = 2;
  open("a");
  expect(ctx.pingTimerRef.current.a).toBeNull();
  sockets[0].onmessage?.({ data: '{"event":"turn.start"}' });
  sockets[0].onclose?.();
  expect(handle).not.toHaveBeenCalled();
  expect(ctx.socketsRef.current.a).toBe(sockets[1]);
  sockets[1].close();
  resources.destroy();
  expect(vi.getTimerCount()).toBe(0);
});

it("recovers from synchronous constructor failure on both initial and scheduled open", async () => {
  const { resources, ctx } = setup();
  const fail = () => { throw new Error("constructor"); };
  vi.mocked(openSessionSocket).mockImplementationOnce(fail).mockImplementationOnce(fail);
  resources.setActive("a");
  expect(ctx.statusRef.current.a).toBe("reconnecting");
  await vi.advanceTimersByTimeAsync(3000);
  expect(sockets).toHaveLength(1);
  sockets[0].open();
  expect(sockets[0].send.mock.calls.map(([frame]) => JSON.parse(frame).type)).toEqual(["turn_state"]);
});

it("does not let stale activity callbacks affect the successor", async () => {
  const { activity, refreshSessionHistory, ctx } = setup();
  activity();
  const old = sockets[0];
  old.open();
  const { onopen, onmessage, onclose, onerror } = old;
  old.close();
  await vi.advanceTimersByTimeAsync(2000);
  sockets[1].open();
  onopen?.();
  onmessage?.({ data: '{"event":"session.activity.hint","frame_session":"a","activity_event":"message.end"}' });
  onerror?.();
  onclose?.();
  await vi.advanceTimersByTimeAsync(2000);
  expect(sockets[1].close).not.toHaveBeenCalled();
  expect(refreshSessionHistory).not.toHaveBeenCalled();
  expect(ctx.g.reloadSessions).toHaveBeenCalledTimes(1);
  expect(sockets).toHaveLength(2);
});

it("bounds stuck activity handshakes and cancels retry on teardown", async () => {
  const { activity } = setup();
  activity();
  await vi.advanceTimersByTimeAsync(10000);
  expect(sockets[0].close).toHaveBeenCalledOnce();
  expect(sockets).toHaveLength(2);
  cleanup?.();
  cleanup = undefined;
  expect(vi.getTimerCount()).toBe(0);
});

it("keeps a retry deadline across repeated activity channel resets", async () => {
  const { resources } = setup();
  resources.setActive("a");
  sockets[0].close();
  for (let i = 0; i < 4; i++) {
    await vi.advanceTimersByTimeAsync(250);
    resources.onTransportReset();
  }
  expect(sockets).toHaveLength(2);
});

it("rejects late wakes even when purge precedes first resource access", () => {
  const { resources } = setup();
  resources.purge("gone");
  resources.requestWake("gone", { connection: true, history: true });
  expect(sockets).toHaveLength(0);
});

it("replaces an offline retry once on online and reconciles a missed first connection", async () => {
  const { activity, ctx } = setup();
  activity();
  sockets[0].close();
  window.dispatchEvent(new Event("online"));
  window.dispatchEvent(new Event("online"));
  expect(sockets).toHaveLength(2);
  sockets[1].open();
  await vi.advanceTimersByTimeAsync(10000);
  expect(sockets).toHaveLength(2);
  expect(ctx.g.reloadSessions).toHaveBeenCalledOnce();
});

it("settles replaced waiters without closing the new socket or leaving timeout jobs", async () => {
  const { resources, ctx, open } = setup();
  resources.setActive("a");
  const first = waitForSocketOpen(ctx, "a");
  sockets[0].readyState = 2;
  open("a");
  const second = waitForSocketOpen(ctx, "a");
  sockets[1].open();
  sockets[0].onerror?.();
  sockets[0].onclose?.();
  expect(await Promise.all([first, second])).toEqual([false, true]);
  expect(vi.getTimerCount()).toBe(2); // only ping and watch
  sockets[1].close();
  resources.destroy();
  expect(vi.getTimerCount()).toBe(0);
});
