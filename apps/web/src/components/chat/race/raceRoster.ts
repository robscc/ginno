import type { SessionMeta } from "@/lib/types";

export const raceStates = ["running", "waiting", "failed", "finished", "idle"] as const;
export type RaceState = typeof raceStates[number];
export interface RaceActivity {
  runningIds: ReadonlySet<string>;
  compactingIds: ReadonlySet<string>;
  blockedGoalIds: ReadonlySet<string>;
  waitingMap: Readonly<Record<string, string>>;
  activityStatus: "loading" | "ready" | "stale";
}
export interface RaceDay {
  key: string;
  start: number;
  end: number;
}
export interface RaceSession {
  session: SessionMeta;
  state: RaceState;
  at: number;
}
export interface RaceRider extends RaceSession {
  number: number;
}
export interface RaceNumbers {
  day: string;
  ids: string[];
}

export function localRaceDay(now: Date): RaceDay {
  const year = now.getFullYear();
  const month = now.getMonth();
  const date = now.getDate();
  const key = `${year}-${String(month + 1).padStart(2, "0")}-${String(date).padStart(2, "0")}`;
  return { key, start: new Date(year, month, date).getTime() / 1000, end: new Date(year, month, date + 1).getTime() / 1000 };
}

export function projectRace(sessions: readonly SessionMeta[], activity: RaceActivity, day: RaceDay): RaceSession[] {
  const rows: RaceSession[] = [];
  for (const session of sessions) {
    // Spawned child sessions ride with their parent (the sidebar nests them the
    // same way): their execution already moves the parent's row, and listing
    // them separately filled the course with task titles.
    if (session.type === "subagent") continue;
    const id = session.id;
    const subagent = session.subagent?.status;
    const waiting = Object.hasOwn(activity.waitingMap, id) || activity.blockedGoalIds.has(id) || subagent === "waiting";
    const running = activity.runningIds.has(id) || activity.compactingIds.has(id) || subagent === "running";
    const failed = Boolean(session.last_error?.message || session.last_error?.turn_id || session.last_error?.at)
      || subagent === "failed" || session.stop_reason === "error" || session.stop_reason === "timeout";
    const finished = Boolean(session.last_finished || session.last_run_at) || subagent === "done" || subagent === "stopped";
    // `updated` also moves on edits to settings or titles. The race follows execution.
    const at = Math.max(session.created, session.last_run_at ?? 0, session.last_finished ?? 0, session.last_error?.at ?? 0);
    if (!waiting && !running && (at < day.start || at >= day.end)) continue;
    const state = waiting ? "waiting" : running ? "running" : failed ? "failed" : finished ? "finished" : "idle";
    rows.push({ session, state, at });
  }
  return rows;
}

export function allocateRaceNumbers(previous: RaceNumbers, day: string, rows: readonly RaceSession[]): RaceNumbers {
  const ids = previous.day === day ? previous.ids : [];
  const assigned = new Set(ids);
  // Keep all previously assigned numbers for the day, including removed sessions.
  const additions = rows.filter(({ session }) => !assigned.has(session.id))
    .sort((a, b) => a.at - b.at || a.session.id.localeCompare(b.session.id))
    .map(({ session }) => session.id);
  if (previous.day === day && additions.length === 0) return previous;
  return { day, ids: [...ids, ...new Set(additions)] };
}

export function numberRaceRiders(rows: readonly RaceSession[], numbers: RaceNumbers): RaceRider[] {
  const byId = new Map(numbers.ids.map((id, index) => [id, index + 1]));
  return rows.map(row => ({ ...row, number: byId.get(row.session.id)! }))
    .sort((a, b) => a.number - b.number);
}
