import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { notifyTaskActivity } from "./taskActivity";
import { __resetTasksCountsHubForTests, refreshTasksCounts, subscribeTasksCounts, tasksCountsSnapshot } from "./tasksCounts";
import { __resetTasksOverviewHubForTests, normalizeTasksOverview, refreshTasksOverview, subscribeTasksOverview, tasksOverviewSnapshot } from "./tasksOverview";

function snapshot(ids: string[]) {
  return {
    turns: ids.map(id => ({ id, phase: "waiting", waiting_kind: "user_question", stoppable: false })),
    counts: { turns: ids.length, phases: { waiting: ids.length, running: 0, scheduled: 0 } },
  };
}

const data = (ids: string[]) => new Response(JSON.stringify(snapshot(ids)));

describe("task activity refresh", () => {
  beforeEach(() => { vi.useFakeTimers(); });
  afterEach(() => {
    __resetTasksCountsHubForTests();
    __resetTasksOverviewHubForTests();
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it("coalesces changes, keeps other waiting sessions and only loads visible detail", async () => {
    let ids = ["one", "two"];
    const fetch = vi.fn(async () => data(ids));
    vi.stubGlobal("fetch", fetch);
    const closeBadge = subscribeTasksCounts(() => {});
    const closePanel = subscribeTasksOverview(() => {});
    await Promise.all([refreshTasksCounts(), refreshTasksOverview()]);
    expect(tasksCountsSnapshot().counts.phases?.waiting).toBe(2);
    ids = ["two"];
    for (let i = 0; i < 10; i++) notifyTaskActivity();
    await vi.advanceTimersByTimeAsync(150);
    expect(fetch).toHaveBeenCalledTimes(4);
    expect(tasksCountsSnapshot().counts.phases?.waiting).toBe(1);
    expect(tasksOverviewSnapshot().data.turns.map(t => t.id)).toEqual(["two"]);
    closePanel();
    ids = [];
    notifyTaskActivity();
    await vi.advanceTimersByTimeAsync(150);
    expect(fetch).toHaveBeenCalledTimes(5);
    expect(tasksCountsSnapshot().counts.total).toBe(0);
    closeBadge();
    notifyTaskActivity();
    await vi.advanceTimersByTimeAsync(1000);
    expect(fetch).toHaveBeenCalledTimes(5);
  });

  it("ignores stale replies and follows a slow read exactly once for each view", async () => {
    const pending: Array<(r: Response) => void> = [];
    const fetch = vi.fn(() => new Promise<Response>(resolve => pending.push(resolve)));
    vi.stubGlobal("fetch", fetch);
    subscribeTasksCounts(() => {});
    subscribeTasksOverview(() => {});
    const first = Promise.all([refreshTasksCounts(), refreshTasksOverview()]);
    notifyTaskActivity();
    await vi.advanceTimersByTimeAsync(200);
    expect(fetch).toHaveBeenCalledTimes(2);
    for (const resolve of pending.splice(0)) resolve(data(["already-answered"]));
    await first;
    expect(tasksOverviewSnapshot().data.turns).toHaveLength(0);
    expect(tasksCountsSnapshot().counts.total).toBe(0);
    await vi.advanceTimersByTimeAsync(200);
    expect(fetch).toHaveBeenCalledTimes(4);
    for (const resolve of pending.splice(0)) resolve(data(["another-question"]));
    await vi.advanceTimersByTimeAsync(250);
    expect(tasksOverviewSnapshot().data.turns[0]?.id).toBe("another-question");
    expect(tasksCountsSnapshot().counts.total).toBe(1);
    expect(fetch).toHaveBeenCalledTimes(4);
  });

  it("keeps the last successful data on failure and accepts a new interrupt kind for the same session", async () => {
    const raw = snapshot(["one"]);
    const fetch = vi.fn(async () => new Response(JSON.stringify(raw)));
    vi.stubGlobal("fetch", fetch);
    subscribeTasksOverview(() => {});
    await refreshTasksOverview();
    fetch.mockRejectedValueOnce(new Error("offline"));
    notifyTaskActivity();
    await vi.advanceTimersByTimeAsync(150);
    expect(tasksOverviewSnapshot().ok).toBe(false);
    expect(tasksOverviewSnapshot().data.turns[0].waiting_kind).toBe("user_question");
    raw.turns[0].waiting_kind = "permission_request";
    notifyTaskActivity();
    await vi.advanceTimersByTimeAsync(150);
    expect(tasksOverviewSnapshot().data.turns[0].waiting_kind).toBe("permission_request");
    raw.turns[0].waiting_kind = "version_propose";
    notifyTaskActivity();
    await vi.advanceTimersByTimeAsync(150);
    expect(tasksOverviewSnapshot().data.turns[0].waiting_kind).toBe("version_propose");
    expect(normalizeTasksOverview({ turns: [{ id: "legacy", stoppable: false }] }).turns[0].waiting_kind).toBeUndefined();
  });
});
