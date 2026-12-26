import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { SessionMeta } from "./types";
import type { ChatMsg } from "@/components/chat/streamCore";
import {
  IDLE_SLEEP_MS, MEMORY_BUDGET_BYTES, ORDINARY_LRU_LIMIT, PINNED_KEEP_TURNS,
  SessionResourceManager, WARM_CONCURRENCY, estimateMessagesBytes,
  pendingInteraction, protectedContent, recycleToolDetails, trimRowsForTurns, type MemoryProtection, type ResourceProbe,
} from "./sessionResources";
import { clearReadingAnchor, getReadingAnchor, saveReadingAnchor } from "./sessionReading";

function meta(id: string, extra: Partial<SessionMeta> = {}): SessionMeta {
  return { id, title: id, pinned: false, ...extra } as SessionMeta;
}
function row(id: string, size = 0, role: ChatMsg["role"] = "assistant", blocks?: ChatMsg["blocks"]): ChatMsg {
  return {
    id, role, history: true, ts: 1,
    blocks: blocks ?? [{ kind: "text", text: "x".repeat(size) }],
  };
}

function setup(initialSessions: SessionMeta[]) {
  const sessions = [...initialSessions];
  const stores = new Map<string, ChatMsg[]>();
  const protections = new Map<string, MemoryProtection[]>();
  const calls: string[] = [];
  const probe: ResourceProbe = {
    sessions: () => sessions,
    messages: (sid) => {
      if (!stores.has(sid) && (manager as unknown)) stores.set(sid, [row(`${sid}-1`, 10), row(`${sid}-2`, 10)]);
      return stores.get(sid) ?? [];
    },
    history: () => undefined,
    replaceMessages: (sid, rows, reason) => {
      if (reason === "lru-evict" || reason === "purge") stores.delete(sid);
      else stores.set(sid, rows);
      calls.push(`${reason}:${sid}`);
    },
    memoryProtections: (sid) => protections.get(sid) ?? [],
    connectionProtected: (sid) => (protections.get(sid) ?? []).includes("live"),
    openSocket: (sid) => { calls.push(`open:${sid}`); },
    sleepSocket: (sid) => { calls.push(`sleep:${sid}`); },
    abortPending: (sid) => { calls.push(`abort:${sid}`); },
    warmHistory: async (sid) => { calls.push(`warm:${sid}`); },
    isSocketOpen: () => false,
    purgeSession: (sid) => { stores.delete(sid); calls.push(`purge:${sid}`); },
  };
  let manager!: SessionResourceManager;
  manager = new SessionResourceManager(probe);
  return { manager, sessions, stores, protections, calls, probe };
}

describe("session resource manager", () => {
  beforeEach(() => { vi.useFakeTimers(); vi.setSystemTime(new Date("2026-01-01T00:00:00Z")); });
  afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks(); });

  it("keeps ordinary LRU <= 8 and total estimate <= 32MiB across 100 heavy switches", () => {
    const sessions = Array.from({ length: 100 }, (_, i) => meta(`s${i}`));
    const { manager, stores, calls } = setup(sessions);
    manager.onSessionsChanged(sessions);
    for (let i = 0; i < 100; i += 1) {
      const sid = `s${i}`;
      // Two 1.5 Mi-character rows, estimated at 6 MiB plus metadata.
      stores.set(sid, [row(`${sid}-a`, 1.5 * 1024 * 1024), row(`${sid}-b`, 1.5 * 1024 * 1024)]);
      manager.touch(sid);
      manager.setActive(sid);
      vi.advanceTimersByTime(1_000);
    }
    const snap = manager.snapshot();
    expect(snap.ordinary.length).toBeLessThanOrEqual(ORDINARY_LRU_LIMIT);
    expect(snap.count).toBeLessThanOrEqual(ORDINARY_LRU_LIMIT);
    expect(snap.totalBytes).toBeLessThanOrEqual(MEMORY_BUDGET_BYTES);
    expect(snap.ordinary).toEqual(["s95", "s96", "s97", "s98"]);
    expect(calls.filter(c => c.startsWith("lru-evict:"))).toHaveLength(95);
    console.info("100 synthetic sessions", { resident: snap.count, ordinary: snap.ordinary.length,
      bytes: snap.totalBytes, evicted: calls.filter(c => c.startsWith("lru-evict:")).length });
    // The most recent session must still be resident.
    expect(stores.has("s99")).toBe(true);
    expect(stores.has("s0")).toBe(false);
  });

  it("never evicts or sleeps active/pinned/running/waiting/approval/draft/failed content", () => {
    const sessions = [
      meta("pin", { pinned: true }),
      meta("run"),
      meta("wait"),
      meta("draft"),
      meta("fail"),
      meta("active"),
      ...Array.from({ length: 12 }, (_, i) => meta(`idle${i}`)),
    ];
    const { manager, stores, protections, calls } = setup(sessions);
    manager.onSessionsChanged(sessions);
    protections.set("run", ["live"]);
    protections.set("wait", ["question"]);
    protections.set("draft", ["draft"]);
    protections.set("fail", ["failed", "unpersisted"]);
    for (const s of sessions) stores.set(s.id, [row(`${s.id}-m`, 2 * 1024 * 1024)]);
    manager.setActive("active");
    for (const s of sessions) manager.touch(s.id);
    manager.rebalance();
    for (const sid of ["pin", "run", "wait", "draft", "fail", "active"]) expect(stores.has(sid)).toBe(true);
    expect(calls.some((c) => c === "sleep:pin")).toBe(false);
    expect(manager.isPinned("pin")).toBe(true);
  });

  it("sleeps ordinary idle sockets after 60s, cancels on activity, and never reconnects manual sleep", () => {
    const sessions = [meta("a"), meta("b")];
    const { manager, calls } = setup(sessions);
    manager.onSessionsChanged(sessions);
    manager.setActive("a");
    manager.noteSocketConnected("a");
    manager.setActive("b");
    manager.noteSocketConnected("b");
    vi.advanceTimersByTime(IDLE_SLEEP_MS - 1);
    expect(calls).not.toContain("sleep:a");
    manager.noteActivity("a", Date.now());
    vi.advanceTimersByTime(2);
    expect(calls).not.toContain("sleep:a");
    vi.advanceTimersByTime(IDLE_SLEEP_MS);
    expect(calls).toContain("sleep:a");
    // Manual sleep path must not enqueue a reconnect.
    calls.length = 0;
    manager.noteDisconnect("a");
    vi.advanceTimersByTime(60_000);
    expect(calls.filter((c) => c === "open:a")).toHaveLength(0);
  });

  it("pinned wakes immediately, leaves the ordinary pool, unpin reclassifies, archive/delete stop residency", () => {
    const sessions = [meta("p"), ...Array.from({ length: 9 }, (_, i) => meta(`o${i}`))];
    const { manager, stores, calls } = setup(sessions);
    manager.onSessionsChanged(sessions);
    for (const s of sessions) { stores.set(s.id, [row(`${s.id}-m`)]); manager.touch(s.id); }
    manager.setActive("o0");
    manager.onSessionsChanged(sessions.map((s) => (s.id === "p" ? { ...s, pinned: true } : s)));
    expect(calls).toContain("open:p");
    expect(manager.snapshot().ordinary).not.toContain("p");
    expect(manager.isAsleep("p")).toBe(false);

    manager.setActive("o1");
    manager.noteSocketConnected("p");
    manager.onSessionsChanged(sessions.map((s) => (s.id === "p" ? { ...s, pinned: false } : s)));
    vi.advanceTimersByTime(IDLE_SLEEP_MS);
    expect(calls).toContain("sleep:p");

    manager.onSessionsChanged(sessions.map((s) => (s.id === "p" ? { ...s, pinned: true, archived: true } : s)));
    expect(stores.has("p")).toBe(false);
    const before = manager.snapshot().generations.p;
    manager.purge("p");
    expect(stores.has("p")).toBe(false);
    expect(manager.snapshot().generations.p).toBeGreaterThan(before);
    expect(manager.isCurrent("p", before)).toBe(false);
  });

  it("does not request unvisited ordinary histories before the foreground session opens", async () => {
    const { manager, sessions, calls } = setup([meta("recent"), meta("other"), meta("pin", { pinned: true })]);
    manager.onSessionsChanged(sessions);
    manager.warmStart(null);
    await vi.advanceTimersByTimeAsync(0);
    expect(calls.filter(c => c.startsWith("warm:"))).toEqual(["warm:pin"]);
    manager.destroy();
  });

  it("warms all pinned connections and recent history with concurrency at most 2", async () => {
    const sessions = [meta("active"), ...Array.from({ length: 5 }, (_, i) => meta(`pin${i}`, { pinned: true }))];
    const { manager, calls } = setup(sessions);
    const gates: Array<() => void> = [];
    (manager as unknown as { probe: ResourceProbe }).probe.warmHistory = (sid: string) => {
      calls.push(`warm:${sid}`);
      return new Promise<void>((resolve) => gates.push(resolve));
    };
    manager.onSessionsChanged(sessions);
    manager.warmStart("active");
    await vi.advanceTimersByTimeAsync(0);
    expect(gates.length).toBe(WARM_CONCURRENCY);
    // Resolve one by one; in-flight never exceeds two and every pinned gets warmed.
    while (gates.length || calls.filter((c) => c.startsWith("warm:")).length < 5) {
      const next = gates.shift();
      if (next) next();
      await vi.advanceTimersByTimeAsync(0);
      expect(gates.length).toBeLessThanOrEqual(WARM_CONCURRENCY);
      if (!next) break;
    }
    for (const sid of ["pin0", "pin1", "pin2", "pin3", "pin4"]) {
      expect(calls).toContain(`warm:${sid}`);
      expect(calls).toContain(`open:${sid}`);
    }
  });

  it("reconnects necessary sessions after transport reset in batches of 2 with backoff", async () => {
    const sessions = [meta("p1", { pinned: true }), meta("p2", { pinned: true }), meta("p3", { pinned: true })];
    const { manager, calls } = setup(sessions);
    manager.onSessionsChanged(sessions);
    manager.warmStart(null);
    await vi.advanceTimersByTimeAsync(100);
    calls.length = 0;
    manager.onTransportReset();
    await vi.advanceTimersByTimeAsync(999);
    expect(calls.filter((c) => c.startsWith("open:")).length).toBe(0);
    await vi.advanceTimersByTimeAsync(1);
    expect(calls.filter((c) => c.startsWith("open:")).length).toBe(2);
    await vi.advanceTimersByTimeAsync(1_000);
    expect(calls.filter((c) => c.startsWith("open:")).length).toBe(3);
  });

  it("shares two lanes across repeated lists, startup, slow handshakes and dynamic pins", async () => {
    const sessions = Array.from({ length: 6 }, (_, i) => meta(`p${i}`, { pinned: true }));
    const { manager, calls, probe } = setup(sessions);
    const sockets = new Map<string, () => void>();
    const reads = new Map<string, () => void>();
    let peak = 0;
    probe.openSocket = sid => {
      calls.push(`open:${sid}`);
      if (sid !== "p5") return new Promise<void>(resolve => sockets.set(sid, resolve));
    };
    probe.warmHistory = sid => {
      calls.push(`warm:${sid}`);
      return new Promise<void>(resolve => {
        reads.set(sid, resolve);
        peak = Math.max(peak, reads.size);
      });
    };
    manager.onSessionsChanged(sessions);
    manager.onSessionsChanged([...sessions]);
    manager.warmStart("p5");
    expect(calls[0]).toBe("open:p5");
    sessions.push(meta("dynamic", { pinned: true }));
    for (let i = 0; i < 4; i++) manager.onSessionsChanged(sessions.map(s => ({ ...s })));
    await vi.advanceTimersByTimeAsync(0);
    expect(reads.size).toBe(2);
    for (let i = 0; i < 6; i++) {
      const [sid, resolve] = [...reads][0];
      reads.delete(sid);
      resolve();
      await vi.advanceTimersByTimeAsync(0);
      expect(sockets.size).toBeLessThanOrEqual(2);
      expect(reads.size).toBeLessThan(2);
      sockets.get(sid)!();
      sockets.delete(sid);
      await vi.advanceTimersByTimeAsync(0);
      manager.onSessionsChanged([...sessions]);
    }
    expect(peak).toBe(2);
    expect(calls.filter(c => c === "warm:p5")).toHaveLength(0);
    for (const { id } of sessions.filter(s => s.id !== "p5")) {
      expect(calls.filter(c => c === `warm:${id}`)).toHaveLength(1);
      expect(calls.filter(c => c === `open:${id}`)).toHaveLength(1);
    }
  });

  it("releases canceled retry lanes and ignores stale closes after archive and deletion", async () => {
    const sessions = ["a", "b", "c", "d"].map(id => meta(id, { pinned: true }));
    const { manager, calls } = setup(sessions);
    manager.onSessionsChanged(sessions);
    manager.warmStart(null);
    await vi.advanceTimersByTimeAsync(0);
    calls.length = 0;
    for (const s of sessions) manager.noteDisconnect(s.id);
    manager.onSessionsChanged([{ ...sessions[0], archived: true }, ...sessions.slice(2)]);
    manager.noteDisconnect("a");
    manager.noteDisconnect("b");
    await vi.advanceTimersByTimeAsync(1000);
    expect(calls.filter(c => c.startsWith("open:"))).toEqual(["open:c", "open:d"]);
    manager.noteDisconnect("c");
    await vi.advanceTimersByTimeAsync(1999);
    expect(calls.filter(c => c === "open:c")).toHaveLength(1);
    await vi.advanceTimersByTimeAsync(1);
    expect(calls.filter(c => c === "open:c")).toHaveLength(2);
  });

  it("retains eight ordinary sessions in addition to protected sessions", () => {
    const reasons: MemoryProtection[] = ["draft", "upload", "failed", "steer", "unpersisted", "approval", "question", "live"];
    const sessions = [...reasons.map(id => meta(id)), ...Array.from({ length: 10 }, (_, i) => meta(`idle${i}`))];
    const { manager, protections } = setup(sessions);
    manager.onSessionsChanged(sessions);
    for (const reason of reasons) protections.set(reason, [reason]);
    sessions.forEach((session, i) => manager.touch(session.id, i));
    manager.rebalance();
    expect(manager.snapshot().ordinary).toEqual(sessions.slice(-8).map(s => s.id));
    expect(manager.snapshot().count).toBe(8 + reasons.length);
  });

  it("does not trim active or unpersisted pinned messages, then trims on release", () => {
    const sessions = [meta("p", { pinned: true })];
    const { manager, stores, protections } = setup(sessions);
    manager.onSessionsChanged(sessions);
    manager.setActive("p");
    stores.set("p", Array.from({ length: 60 }, (_, i) => row(`u${i}`, 0, "user")));
    manager.noteHistoryCommitted("p");
    expect(stores.get("p")).toHaveLength(60);
    protections.set("p", ["unpersisted"]);
    manager.setActive(null);
    expect(stores.get("p")).toHaveLength(60);
    protections.delete("p");
    manager.noteHistoryCommitted("p");
    expect(stores.get("p")).toHaveLength(40);
  });

  it("sleeps a woken external session only after activity protection is released", () => {
    const { manager, protections, calls } = setup([]);
    protections.set("external", ["live"]);
    manager.noteActivity("external");
    vi.advanceTimersByTime(90000);
    expect(calls).not.toContain("sleep:external");
    protections.delete("external");
    manager.noteActivity("external");
    vi.advanceTimersByTime(60000);
    expect(calls).toContain("sleep:external");
  });

  it("trims pinned to 40 turns + anchor and recycles only re-fetchable tool details", () => {
    const rows: ChatMsg[] = [];
    for (let i = 0; i < 60; i += 1) {
      rows.push(row(`u${i}`, 0, "user"), row(`a${i}`));
    }
    const anchorId = "u5";
    const trimmed = trimRowsForTurns(rows, PINNED_KEEP_TURNS, anchorId);
    expect(trimmed.rows[0].id).toBe(anchorId);
    expect(trimmed.rows.at(-1)?.id).toBe("a59");
    expect(trimmed.removed).toBe(10);
    const noAnchor = trimRowsForTurns(rows, PINNED_KEEP_TURNS);
    expect(noAnchor.rows[0].id).toBe("u20");

    const big = "z".repeat(5000);
    const toolRows: ChatMsg[] = [
      row("t1", 0, "assistant", [{ kind: "tool", name: "read", content: big, pending: false, detail: { sessionId: "s", key: "k", lines: 1, chars: 5000 } }]),
      row("t2", 0, "assistant", [{ kind: "tool", name: "read", content: big, pending: false }]),
    ];
    const recycled = recycleToolDetails(toolRows);
    expect(recycled.changed).toBe(1);
    const b0 = recycled.rows[0].blocks[0];
    const b1 = recycled.rows[1].blocks[0];
    expect(b0.kind === "tool" && b0.content).toBe("");
    expect(b1.kind === "tool" && b1.content).toBe(big);
  });

  it("reading anchors persist per session and clear on delete", () => {
    const sessions = [meta("s1")];
    const { manager } = setup(sessions);
    manager.onSessionsChanged(sessions);
    manager.saveReadingPosition("s1", { messageId: "m42", block: 2, offset: -120, atBottom: false });
    expect(getReadingAnchor("s1")).toMatchObject({ messageId: "m42", block: 2, offset: -120 });
    manager.purge("s1");
    expect(getReadingAnchor("s1")).toBeUndefined();
    saveReadingAnchor("s2", { messageId: "m1", offset: 0, atBottom: true });
    clearReadingAnchor("s2");
    expect(getReadingAnchor("s2")).toBeUndefined();
  });

  it("uses real draft, file, steering, delivery, tool and question guards", () => {
    const question = { kind: "question", status: "pending", question: "?", options: [], allowFreeText: true } as const;
    const tool = { kind: "tool", name: "cmd", pending: false, content: "", backgroundTaskId: "task" } as const;
    const rows: ChatMsg[] = [{ ...row("a"), history: false }, { ...row("u"), status: "sending" },
      row("q", 0, "assistant", [{ ...question, options: [] }, tool])];
    expect(protectedContent(rows, { files: [{ uploading: true }] }, false, true, new Set(["task"])).sort())
      .toEqual(["draft", "failed", "pending-tool", "question", "steer", "unpersisted", "upload"]);
    expect(protectedContent([], { input: "draft" }, false, false)).toEqual(["draft"]);
    expect(protectedContent([], { files: [{}] }, false, false)).toEqual(["draft"]);
    expect(protectedContent([], undefined, true, false)).toEqual(["upload"]);
    expect(protectedContent([{ ...row("u"), status: "failed" }], undefined, false, false)).toEqual(["failed"]);
    expect(pendingInteraction(tool, new Set())).toBe(false);
    expect(pendingInteraction({ ...question, options: [] })).toBe(true);
  });

  it("estimates large rows once and caches the result", () => {
    const r = row("big", 100_000);
    const a = estimateMessagesBytes([r]);
    expect(a).toBeGreaterThan(200_000);
    expect(estimateMessagesBytes([r])).toBe(a);
  });
});

describe("reading position recovery", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("restores only valid positions and ignores missing or damaged storage entries", () => {
    const pos = { messageId: "m", offset: -15, updatedAt: 1 };
    const getItem = vi.fn().mockReturnValueOnce(JSON.stringify(pos));
    vi.stubGlobal("sessionStorage", { getItem });
    expect(getReadingAnchor("restored")).toEqual(pos);
    expect(getReadingAnchor("restored")).toEqual(pos);
    expect(getItem).toHaveBeenCalledTimes(1);
    for (const raw of [null, "{", "null", "{}", '{"messageId":"m","offset":"bad"}']) {
      getItem.mockReturnValueOnce(raw);
      expect(getReadingAnchor("invalid")).toBeUndefined();
    }
    clearReadingAnchor("restored");
  });

  it("keeps in-memory reads and cleanup working when browser storage is blocked", () => {
    const blocked = vi.fn(() => { throw new Error("storage blocked"); });
    vi.stubGlobal("sessionStorage", { setItem: blocked, removeItem: blocked });
    const pos = { messageId: "m", offset: 10 };
    saveReadingAnchor("", pos);
    expect(getReadingAnchor("")).toBeUndefined();
    expect(blocked).not.toHaveBeenCalled();
    saveReadingAnchor("blocked", pos);
    expect(getReadingAnchor("blocked")).toMatchObject(pos);
    clearReadingAnchor("blocked");
    expect(blocked).toHaveBeenCalledTimes(2);
    expect(getReadingAnchor("blocked")).toBeUndefined();
  });

  it("evicts the oldest anchor from storage and memory after 200 sessions", () => {
    const removeItem = vi.fn();
    vi.stubGlobal("sessionStorage", { setItem: vi.fn(), getItem: vi.fn(), removeItem });
    for (let i = 0; i <= 200; i++) saveReadingAnchor(`read-${i}`, { messageId: "m", offset: i });
    expect(removeItem).toHaveBeenCalledWith("ginno.reading.v1:read-0");
    expect(getReadingAnchor("read-0")).toBeUndefined();
    expect(getReadingAnchor("read-200")?.offset).toBe(200);
    for (let i = 0; i <= 200; i++) clearReadingAnchor(`read-${i}`);
  });
});

describe("session teardown races", () => {
  beforeEach(() => { vi.useFakeTimers(); });
  afterEach(() => { vi.useRealTimers(); });

  it("rejects late history, wake and anchor callbacks after deletion without a purge hook", () => {
    const { manager, probe, stores, calls } = setup([meta("gone")]);
    delete probe.purgeSession;
    probe.notify = vi.fn();
    manager.userAwake("gone");
    manager.purge("gone");
    expect(calls).toContain("purge:gone");
    expect(probe.notify).toHaveBeenCalledWith({ type: "purge", sid: "gone" });
    calls.length = 0;
    manager.touch("gone");
    manager.noteHistoryCommitted("gone");
    manager.noteActivity("gone");
    manager.requestWake("gone", { connection: true, history: true });
    manager.userAwake("gone");
    manager.noteSocketConnected("gone");
    manager.saveReadingPosition("gone", { messageId: "stale", offset: 42 });
    expect(manager.getReadingPosition("gone")).toBeUndefined();
    expect(manager.maybeSleep("gone")).toBe(false);
    expect(stores.has("gone")).toBe(false);
    expect(calls).toEqual([]);
  });

  it("cancels outstanding retries and queued warmups on teardown", async () => {
    const { manager, sessions, calls, probe } = setup([meta("a"), meta("b", { pinned: true })]);
    probe.notify = vi.fn();
    manager.onSessionsChanged(sessions);
    manager.setActive("a");
    manager.noteDisconnect("a");
    manager.touch("other");
    manager.destroy();
    expect(probe.notify).toHaveBeenCalledWith({ type: "sleep", sid: "a" });
    calls.length = 0;
    manager.checkIdle();
    manager.rebalance();
    manager.onTransportReset();
    await vi.advanceTimersByTimeAsync(120000);
    expect(calls).toEqual([]);
    manager.resume();
    manager.requestWake("a", { connection: true, history: false });
    expect(calls).toEqual(["open:a"]);
    manager.destroy();
  });

  it("respects activity, open sockets and protection during an idle deadline", () => {
    const { manager, calls, protections, probe, sessions } = setup([meta("a"), meta("b")]);
    manager.onSessionsChanged(sessions);
    manager.setActive("a");
    manager.noteSocketConnected("a");
    calls.length = 0;
    probe.isSocketOpen = () => true;
    manager.onTransportReset();
    manager.requestWake("a", { connection: true, history: false });
    expect(manager.maybeSleep("a")).toBe(false);
    expect(manager.maybeSleep("unknown")).toBe(false);
    manager.setActive(null);
    manager.noteDisconnect("a");
    expect(manager.maybeSleep("a")).toBe(false);
    protections.set("a", ["live"]);
    vi.advanceTimersByTime(IDLE_SLEEP_MS);
    expect(calls).toEqual([]);
    protections.clear();
    manager.checkIdle();
    vi.advanceTimersByTime(1);
    expect(calls).toContain("sleep:a");
    manager.destroy();
  });
});
