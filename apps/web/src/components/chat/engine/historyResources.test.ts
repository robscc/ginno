import { beforeEach, describe, expect, it, vi } from "vitest";
import { getReadingAnchor, saveReadingAnchor, clearReadingAnchor } from "@/lib/sessionReading";
import { readingMessageId, readingRowKey } from "../stream/transcriptReading";
import type { HistoryPage } from "@/lib/api/sessions";
import type { EngineCtx } from "./ctx";
import { mergeSettledHistory, readHistory } from "./history";
import { createSessionHistoryOps } from "./sessionHistory";

const getSessionHistoryPage = vi.fn();
vi.mock("@/lib/api/sessions", () => ({
  getSessionHistoryPage: (...args: unknown[]) => getSessionHistoryPage(...args),
}));

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

function response(rows: Array<{ id: string; role: "user" | "assistant"; blocks: unknown[] }>, mode = "replace") {
  return {
    ok: true,
    messages: rows,
    page: { mode, tail: null, before: null, coverage: null, revision: "rev1", notice: null, target: null },
  };
}

function ctx(): EngineCtx {
  return {
    session: null,
    g: { sessions: [], markSessionUnread: () => {} },
    historyRef: { current: new Map() },
    storeRef: { current: {} },
    curSessionIdRef: { current: "s1" },
    busyBySessionRef: { current: {} },
    serverRunningRef: { current: {} },
    compactionRef: { current: {} },
    liveBySessionRef: { current: {} },
    orphanStreamRef: { current: {} },
    syncDisplay: vi.fn(),
    resourceEpochRef: { current: {} },
    readControllersRef: { current: {} },
    i18nRef: { current: { evText: (_e: unknown, fallback: string) => fallback } },
    noteHistoryCommitted: vi.fn(),
  } as unknown as EngineCtx;
}

function abortAll(c: EngineCtx, sid: string) {
  for (const controller of c.readControllersRef.current[sid] ?? []) controller.abort();
  delete c.readControllersRef.current[sid];
  c.resourceEpochRef.current[sid] = (c.resourceEpochRef.current[sid] ?? 0) + 1;
}

describe("history reads under resource generations", () => {
  beforeEach(() => { getSessionHistoryPage.mockReset(); });

  function warmSession() {
    const c = ctx();
    c.historyRef.current.set("s1", { page: response([]).page as HistoryPage });
    const ops = createSessionHistoryOps({
      ctx: c, getCurrentCtx: () => c, resources: { isPurged: () => false }, resourcesRef: { current: null },
      missingSessionsRef: { current: new Set() }, appendDevSwapResult: vi.fn(), dropAbsorbedSteers: vi.fn(),
    });
    return { c, ...ops };
  }

  it("combines overlapping completion hints into one trailing read", async () => {
    const { c, refreshSessionHistory } = warmSession();
    const first = deferred<ReturnType<typeof response>>();
    getSessionHistoryPage.mockReturnValueOnce(first.promise).mockResolvedValueOnce(
      response([{ id: "final", role: "assistant", blocks: [] }]),
    );
    refreshSessionHistory("s1");
    await Promise.resolve();
    for (let i = 0; i < 8; ++i) refreshSessionHistory("s1");
    expect(getSessionHistoryPage).toHaveBeenCalledTimes(1);
    first.resolve(response([]));
    await c.historyRef.current.get("s1")!.pending;
    await c.historyRef.current.get("s1")!.pending;
    expect(getSessionHistoryPage).toHaveBeenCalledTimes(2);
    expect(c.storeRef.current.s1.map(row => row.id)).toEqual(["final"]);
  });

  it("does not revalidate another tab or a streaming, waiting or compacting session", () => {
    const { c, revalidateVisibleHistory } = warmSession();
    c.curSessionIdRef.current = "s2";
    revalidateVisibleHistory("s1");
    c.curSessionIdRef.current = "s1";
    c.liveBySessionRef.current.s1 = "live";
    revalidateVisibleHistory("s1");
    c.liveBySessionRef.current.s1 = null;
    c.busyBySessionRef.current.s1 = true;
    revalidateVisibleHistory("s1");
    c.busyBySessionRef.current.s1 = false;
    c.serverRunningRef.current.s1 = true;
    revalidateVisibleHistory("s1");
    c.serverRunningRef.current.s1 = false;
    c.compactionRef.current.s1 = { stage: "writing" } as NonNullable<typeof c.compactionRef.current.s1>;
    revalidateVisibleHistory("s1");
    expect(c.historyRef.current.get("s1")?.pending).toBeUndefined();
  });

  it.each(["active", "switched", "evicted", "new turn", "not found", "server failure"])("bounds failed refresh attempts when %s", async mode => {
    vi.useFakeTimers();
    try {
      const { c, revalidateVisibleHistory } = warmSession();
      c.storeRef.current.s1 = [{ id: "keep", role: "user", blocks: [] }];
      const status = mode === "not found" ? 404 : mode === "server failure" ? 503 : 0;
      getSessionHistoryPage.mockRejectedValue(status
        ? Object.assign(new Error("HTTP"), { ginnoStatus: status }) : new TypeError("connection"));
      revalidateVisibleHistory("s1");
      await c.historyRef.current.get("s1")!.pending;
      if (mode === "switched") c.curSessionIdRef.current = "s2";
      if (mode === "evicted") abortAll(c, "s1");
      if (mode === "new turn") c.liveBySessionRef.current.s1 = "new";
      await vi.advanceTimersByTimeAsync(10000);
      expect(getSessionHistoryPage).toHaveBeenCalledTimes(mode === "active" || mode === "server failure" ? 3 : 1);
      expect(c.storeRef.current.s1[0].id).toBe("keep");
    } finally {
      vi.useRealTimers();
    }
  });

  it("reconciles the human relay envelope with a live copy on reconnect and keeps stale pages closed", async () => {
    const c = ctx();
    const text = '<ginno_worker_question worker="a" qid="origin">Q</ginno_worker_question>';
    const resolution = { worker_sid: "a", source_qid: "origin", subscriber_qid: "copy",
      tool_call_id: "call", outcome: "skipped", resolved_at: 100 };
    const question = { kind: "question", id: "call", qid: "copy", question: "Q", status: "pending",
      options: [], allowFreeText: true } as const;
    c.storeRef.current.s1 = [{ id: "live", role: "assistant", blocks: [{ ...question, options: [] }] }];
    getSessionHistoryPage.mockResolvedValueOnce(response([
      { id: "envelope", role: "user", blocks: [{ kind: "text", text, relay_resolutions: [resolution] }] },
    ])).mockResolvedValueOnce(response([
      { id: "envelope", role: "user", blocks: [{ kind: "text", text }] },
      { id: "stale", role: "assistant", blocks: [question] },
    ]));
    const commit = vi.fn();
    await readHistory(c, "s1", "latest", commit);
    expect(commit.mock.calls[0][1][0].blocks[0]).toMatchObject({ status: "resolved", relayOutcome: "skipped" });
    await readHistory(c, "s1", "latest", commit);
    expect(commit.mock.calls[1][0]).toMatchObject([
      { blocks: [{ relay_resolutions: [resolution] }] },
      { blocks: [{ status: "resolved", relayOutcome: "skipped" }] },
    ]);
  });

  it("drops a late response after sleep/eviction and never commits stale rows", async () => {
    const c = ctx();
    const d = deferred<ReturnType<typeof response>>();
    getSessionHistoryPage.mockReturnValueOnce(d.promise);
    const commit = vi.fn();
    const work = readHistory(c, "s1", "latest", commit);
    await Promise.resolve();
    await Promise.resolve();
    expect(getSessionHistoryPage).toHaveBeenCalledTimes(1);
    abortAll(c, "s1"); // sleep/evict/purge path
    d.resolve(response([{ id: "old", role: "assistant", blocks: [{ kind: "text", text: "stale" }] }]));
    await expect(work).resolves.toBeNull();
    expect(commit).not.toHaveBeenCalled();
    expect(c.historyRef.current.get("s1")?.page).toBeUndefined();
  });

  it("does not let a late older page overwrite a fresh replacement page", async () => {
    const c = ctx();
    const firstDeferred = deferred<ReturnType<typeof response>>();
    const olderDeferred = deferred<ReturnType<typeof response>>();
    getSessionHistoryPage.mockReturnValueOnce(firstDeferred.promise).mockReturnValueOnce(olderDeferred.promise);
    const commits: string[][] = [];
    const first = readHistory(c, "s1", "latest", (rows) => commits.push(rows.map((r) => r.id)));
    await Promise.resolve();
    c.historyRef.current.set("s1", {
      page: { mode: "replace", tail: null, before: "b1", coverage: "c1", revision: "rev0", notice: null, target: null },
    });
    const olderWork = readHistory(c, "s1", "older", (rows) => commits.push(rows.map((r) => r.id)));
    await Promise.resolve();
    abortAll(c, "s1");
    olderDeferred.resolve(response([{ id: "stale-older", role: "assistant", blocks: [] }], "prepend"));
    firstDeferred.resolve(response([{ id: "stale-first", role: "assistant", blocks: [] }]));
    await expect(olderWork).resolves.toBeNull();
    await expect(first).resolves.toBeNull();
    expect(commits.flat()).not.toContain("stale-older");
    expect(commits.flat()).not.toContain("stale-first");

    getSessionHistoryPage.mockResolvedValueOnce(response([{ id: "new", role: "assistant", blocks: [] }]));
    const freshCommit = vi.fn();
    await readHistory(c, "s1", "latest", freshCommit);
    expect(freshCommit).toHaveBeenCalledTimes(1);
    expect(c.noteHistoryCommitted).toHaveBeenCalledWith("s1");
  });

  it("keeps the successor abort controller when an old generation resolves late", async () => {
    const c = ctx();
    const old = deferred<ReturnType<typeof response>>();
    const next = deferred<ReturnType<typeof response>>();
    getSessionHistoryPage.mockReturnValueOnce(old.promise).mockReturnValueOnce(next.promise);
    const commit = vi.fn();
    const first = readHistory(c, "s1", "latest", commit);
    await Promise.resolve();
    abortAll(c, "s1");
    c.historyRef.current.delete("s1");
    const second = readHistory(c, "s1", "latest", commit);
    old.resolve(response([]));
    await first;
    expect(c.readControllersRef.current.s1.size).toBe(1);
    abortAll(c, "s1");
    next.resolve(response([]));
    await second;
    expect(commit).not.toHaveBeenCalled();
  });

  it("keeps one copy of each receipt across ten reconnects and rewritten checkpoint IDs", async () => {
    const c = ctx();
    const ops = createSessionHistoryOps({
      ctx: c, getCurrentCtx: () => c, resources: { isPurged: () => false }, resourcesRef: { current: null },
      missingSessionsRef: { current: new Set() }, appendDevSwapResult: vi.fn(), dropAbsorbedSteers: vi.fn(),
    });
    c.orphanStreamRef.current.s1 = true;
    c.liveBySessionRef.current.s1 = "live";
    const receipts = ["healthy", "watch", "watch", "finished"].map(ev => ({ kind: "task_event" as const, taskId: "t1", ev }));
    const prefix = [{ kind: "text" as const, text: "before" }, ...receipts];
    // The last line deliberately repeats an earlier sentence in a different slot.
    const tail = [{ kind: "text" as const, text: "still streaming", requestId: "r2" },
      { kind: "text" as const, text: "before" }];
    c.storeRef.current.s1 = [{ id: "live", role: "assistant", turnId: "t", blocks: [...receipts, ...tail] }];
    for (let i = 0; i < 10; i++) {
      const id = `keep_${i}`;
      const user = { id: `u${i}`, turnId: "t", role: "user" as const, blocks: [] };
      getSessionHistoryPage.mockResolvedValueOnce(response([user, { id, role: "assistant", blocks: prefix }]));
      ops.refreshSessionHistory("s1");
      await c.historyRef.current.get("s1")?.pending;
      expect(c.liveBySessionRef.current.s1).toBe(id);
      expect(c.storeRef.current.s1).toMatchObject([user, { id, turnId: "t", blocks: [...prefix, ...tail] }]);
    }
  });

  it.each(["persisted", "temporary"])("a late passive refresh keeps one %s live bubble and the unsent row", async id => {
    const c = ctx();
    const request = deferred<ReturnType<typeof response>>();
    getSessionHistoryPage.mockReturnValueOnce(request.promise);
    const { refreshSessionHistory } = createSessionHistoryOps({
      ctx: c, getCurrentCtx: () => c, resources: { isPurged: () => false }, resourcesRef: { current: null },
      missingSessionsRef: { current: new Set() }, appendDevSwapResult: vi.fn(), dropAbsorbedSteers: vi.fn(),
    });
    c.historyRef.current.set("s1", {
      page: { mode: "replace", tail: null, before: null, coverage: null, revision: "r0", notice: null, target: null },
    });
    refreshSessionHistory("s1");
    await Promise.resolve();
    expect(getSessionHistoryPage).toHaveBeenCalledTimes(1);
    c.liveBySessionRef.current.s1 = id;
    c.storeRef.current.s1 = [
      { id: "failed", role: "user", status: "failed", blocks: [] },
      { id, role: "assistant", history: id === "persisted", turnId: "t", blocks: [{ kind: "text", text: "live update" }] },
    ];
    request.resolve(response([
      { id: "t", role: "user", blocks: [{ kind: "text", text: "hello" }] },
      { id: "persisted", role: "assistant", blocks: [{ kind: "text", text: "old prefix" }] },
    ]));
    await c.historyRef.current.get("s1")?.pending;
    const rows = c.storeRef.current.s1;
    expect(rows.filter(row => row.role === "assistant")).toMatchObject([
      { id: c.liveBySessionRef.current.s1, turnId: "t", blocks: [{ kind: "text", text: "live update" }] },
    ]);
    expect(rows.some(row => row.id === "failed" && row.status === "failed")).toBe(true);
  });

  it("releases confirmed turns but keeps failed, sending, live and unmatched rows", () => {
    const user = { id: "u", role: "user" as const, turnId: "t", blocks: [] };
    const reply = { ...user, id: "a", role: "assistant" as const };
    const rows = mergeSettledHistory([user, reply], [
      { ...user, id: "optimistic" }, { ...reply, id: "stream" },
      { ...user, id: "failed", status: "failed" }, { ...user, id: "sending", status: "sending" },
      { ...reply, id: "live" }, { ...reply, id: "unconfirmed", turnId: "next" },
    ], "live");
    expect(rows.map(row => row.id)).toEqual(["u", "a", "failed", "sending", "live", "unconfirmed"]);
  });

  it("reloads a cold anchor outside the tail after eviction, using the server host ID", async () => {
    const c = ctx();
    const sid = "cold-reload";
    const old = [{ id: "m42", role: "assistant" as const, blocks: [] }];
    c.storeRef.current[sid] = old;
    saveReadingAnchor(sid, { messageId: readingMessageId(old, ["key0"], "key0")!, offset: -72 });
    abortAll(c, sid);
    delete c.storeRef.current[sid];
    c.historyRef.current.delete(sid);
    const tail = { id: "m99", role: "assistant" as const, blocks: [] };
    const latest = response([tail]);
    const older = response([{ ...tail, id: "host42" }], "prepend");
    getSessionHistoryPage.mockResolvedValueOnce({ ...latest, page: { ...latest.page, before: "cursor99" } })
      .mockResolvedValueOnce({ ...older, page: { ...older.page, target: { id: "host42", block: 0 } } });
    const commit = (rows: typeof c.storeRef.current[string]) => { c.storeRef.current[sid] = rows; };
    const anchor = getReadingAnchor(sid)!;
    const initial = readHistory(c, sid, "latest", commit);
    const locate = readHistory(c, sid, "target", commit, anchor.messageId);
    await initial;
    const host = await locate;
    expect(getSessionHistoryPage.mock.calls[1][1]).toMatchObject({ before: "cursor99", target: "m42" });
    expect(readingRowKey(c.storeRef.current[sid], ["new0", "new1"], host!.id)).toBe("new0");
    expect(anchor.offset).toBe(-72);
    clearReadingAnchor(sid);
  });

  it("aborts an in-flight request when the external signal fires", async () => {
    const c = ctx();
    const d = deferred<ReturnType<typeof response>>();
    getSessionHistoryPage.mockReturnValueOnce(d.promise);
    const controller = new AbortController();
    const commit = vi.fn();
    const work = readHistory(c, "s1", "latest", commit, undefined, { signal: controller.signal });
    await Promise.resolve();
    controller.abort();
    d.resolve(response([{ id: "late", role: "assistant", blocks: [] }]));
    await expect(work).resolves.toBeNull();
    expect(commit).not.toHaveBeenCalled();
  });
});
