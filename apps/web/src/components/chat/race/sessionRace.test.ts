import { describe, expect, it } from "vitest";
import type { SessionMeta } from "@/lib/types";
import { allocateRaceNumbers, localRaceDay, numberRaceRiders, projectRace, type RaceActivity } from "./raceRoster";
import { bikesOverlap, lineUp, RIDERS_PER_PAGE, stepRace, trackPoint } from "./raceTrack";

const day = localRaceDay(new Date(2026, 11, 11, 23, 59));
const activity: RaceActivity = {
  runningIds: new Set(), compactingIds: new Set(), blockedGoalIds: new Set(), waitingMap: {}, activityStatus: "ready",
};
function session(id: string, patch: Partial<SessionMeta> = {}): SessionMeta {
  return { id, title: id, icon: "", agent_id: null, provider: "", model: "", created: day.start - 10, updated: day.start + 10, ...patch };
}

describe("today’s local session race", () => {
  it("uses execution timestamps rather than title updates, carries active sessions across midnight, and prioritizes attention", () => {
    expect(day.key).toBe("2026-12-11");
    const entries = projectRace([
      session("renamed"), session("running"), session("waiting"), session("blocked"), session("compacting"),
      session("stopped", { last_run_at: day.start }), session("ended", { last_finished: day.end - 1 }),
      session("tomorrow", { created: day.end }), session("new", { created: day.start }),
      session("failed", { last_error: { message: "Failed", at: day.start + 1 } }),
      session("clear after retry", { last_error: {}, last_finished: day.start + 2 }),
    ], {
      ...activity, runningIds: new Set(["running", "waiting"]), waitingMap: { waiting: "user_question" },
      blockedGoalIds: new Set(["blocked"]), compactingIds: new Set(["compacting"]),
    }, day);
    expect(Object.fromEntries(entries.map(({ session, state }) => [session.id, state]))).toEqual({
      running: "running", waiting: "waiting", blocked: "waiting", compacting: "running", stopped: "finished",
      ended: "finished", new: "idle", failed: "failed", "clear after retry": "finished",
    });
  });

  it("keeps spawned child sessions off the course without touching other session types", () => {
    const parent = session("parent", { last_run_at: day.start + 5 });
    const child = session("child", {
      type: "subagent", parent_session_id: "parent", created: day.start,
      subagent: { goal: "ship it", constraints: "", acceptance: "", origin: "agent", status: "running", result_summary: "" },
    });
    const orphan = session("orphan child", { type: "subagent", parent_session_id: "gone", last_run_at: day.start + 1 });
    const delegated = session("delegated", { type: "delegation", parent_session_id: "parent", last_run_at: day.start + 6 });
    const shadow = session("shadow", { type: "scheduled", last_run_at: day.start + 7 });
    const rows = projectRace([child, parent, orphan, delegated, shadow], { ...activity, runningIds: new Set(["child", "orphan child"]) }, day);
    expect(rows.map(({ session: { id } }) => id)).toEqual(["parent", "delegated", "shadow"]);
    // Filtered before numbers are handed out, so children never take a bib.
    const numbers = allocateRaceNumbers({ day: "", ids: [] }, day.key, rows);
    expect(numberRaceRiders(rows, numbers).map(rider => [rider.session.id, rider.number])).toEqual([
      ["parent", 1], ["delegated", 2], ["shadow", 3],
    ]);
  });

  it("leaves bibs stable when a child session was numbered before the filter", () => {
    const parent = session("parent", { last_run_at: day.start + 5 });
    const rows = projectRace([session("child", { type: "subagent", last_run_at: day.start }), parent], activity, day);
    const remembered = { day: day.key, ids: ["child", "parent"] };
    expect(numberRaceRiders(rows, allocateRaceNumbers(remembered, day.key, rows)).map(rider => [rider.session.id, rider.number]))
      .toEqual([["parent", 2]]);
  });

  it("preserves a rider’s number through state changes and new entries, and starts a new set on the next day", () => {
    const row = session("existing", { last_run_at: day.start + 600 });
    const running = projectRace([row], { ...activity, runningIds: new Set([row.id]) }, day);
    const numbers = allocateRaceNumbers({ day: "", ids: [] }, day.key, running);
    const settled = projectRace([session("newly discovered", { created: day.start }), row], activity, day);
    const next = allocateRaceNumbers(numbers, day.key, settled);
    expect(numberRaceRiders(settled, next).map(rider => [rider.session.id, rider.number, rider.state])).toEqual([
      ["existing", 1, "finished"], ["newly discovered", 2, "idle"],
    ]);
    expect(allocateRaceNumbers(next, day.key, settled)).toBe(next);
    expect(allocateRaceNumbers(next, "2026-12-12", [])).toEqual({ day: "2026-12-12", ids: [] });
  });
});

describe("three-lane course", () => {
  it("starts each full page with independent space for moving and parked riders", () => {
    for (let running = 0; running <= RIDERS_PER_PAGE; running += 1) {
      for (let waiting = 0; waiting <= RIDERS_PER_PAGE - running; waiting += 1) {
        const bikes = lineUp(Array.from({ length: RIDERS_PER_PAGE }, (_, index) => ({
          id: String(index), state: index < running ? "running" : index < running + waiting ? "waiting" : "finished",
        })));
        const collision = bikes.some((a, i) => bikes.slice(i + 1).some(b => bikesOverlap(a.pose, b.pose, a.scale)));
        expect(collision, `${running} running, ${waiting} waiting`).toBe(false);
      }
    }
  });

  it("lets a faster rider take an open lane while parked riders stay still", () => {
    const bikes = lineUp([{ id: "faster", state: "running" }, { id: "slower", state: "running" }, { id: "parked", state: "waiting" }]);
    const [fast, slow, parked] = bikes;
    const parkedPosition = parked.pose;
    Object.assign(fast, { angle: .25, lane: 1, target: 1, pose: trackPoint(.25, 1), speed: .38 });
    Object.assign(slow, { angle: .80, lane: 1, target: 1, pose: trackPoint(.80, 1), speed: .19 });
    for (let i = 0; i < 1200; i += 1) {
      stepRace(bikes, 1 / 120);
      expect(bikesOverlap(fast.pose, slow.pose, fast.scale)).toBe(false);
    }
    expect(fast.lane).not.toBe(1);
    expect(parked.pose).toBe(parkedPosition);
  });
});
