import type { Plan, SessionMeta } from "@/lib/types";

export interface SessionWorkTarget {
  sessionId: string;
  planId?: string;
}

export function planIsTerminal(plan: Plan) {
  return plan.status === "completed" || plan.status === "cancelled";
}

export function newestPlansFirst(plans: Plan[]) {
  // `updated` changes on every snapshot. Creation order keeps existing cards in place.
  return [...plans].sort((a, b) => (b.created ?? 0) - (a.created ?? 0) || a.plan_id.localeCompare(b.plan_id));
}

export function sessionSubagents(sessions: SessionMeta[], sessionId: string, plans: Plan[]) {
  const planChildren = new Set(plans.flatMap((plan) => plan.items.map((item) => item.child_session_id)));
  return sessions.filter((session) =>
    (session.type === "subagent" || session.type === "delegation") &&
    session.parent_session_id === sessionId && !planChildren.has(session.id),
  ).sort((a, b) => (b.created ?? 0) - (a.created ?? 0));
}
