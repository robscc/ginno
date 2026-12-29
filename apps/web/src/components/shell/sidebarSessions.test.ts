import { describe, expect, it } from "vitest";
import type { SessionMeta } from "@/lib/types";
import { sidebarEmptyState, sidebarMatches, splitSidebarTitle } from "./sidebarSessions";
import { computeSessionGrouping } from "./useSessionGrouping";

const prefix = "退货与差异对账 · 2026 年 12 月华南区 · ";
const sessions = [
  { id: "a", title: prefix + "汇总表", agent_id: "dev" },
  { id: "b", title: prefix + "明细表", agent_id: "writer", archived: true },
  { id: "team", title: "Team", type: "team" },
  { id: "child", title: "private", parent_session_id: "team" },
] as SessionMeta[];

describe("sidebar filters", () => {
  it("distinguishes initial, keyword, agent and combined empty states", () => {
    expect(sidebarEmptyState(0, true, "dev")).toBe("noSessions");
    expect(sidebarEmptyState(5, true, null)).toBe("keyword");
    expect(sidebarEmptyState(5, false, "peer:server")).toBe("agent");
    expect(sidebarEmptyState(5, true, "dev")).toBe("combined");
  });

  it("preserves the original array without a query and excludes hidden descendants before matching", () => {
    expect(sidebarMatches(sessions, "").sessions).toBe(sessions);
    expect(sidebarMatches(sessions, "private")).toEqual({ sessions: [], total: 2 });
    expect(sidebarMatches(sessions, "HZB").sessions).toEqual([sessions[0]]);
  });

  it("clears either condition independently in project groups, including archived matches", () => {
    const grouped = (query: string, agentFilter: string | null) => computeSessionGrouping({
      sessions: sidebarMatches(sessions, query).sessions, agentFilter, groupView: "project",
      workflowRuns: [], agents: [], selected: new Set(), folders: [], ungroupedLabel: "Other",
    });
    expect(grouped("明细", "dev").visibleSessions).toEqual([]);
    expect(grouped("", "dev").projectGroups).toEqual([["Other", [sessions[0]]]]);
    expect(grouped("明细", null).archivedSessions).toEqual([sessions[1]]);
  });
});

it("keeps distinct endings without dropping text or splitting graphemes", () => {
  for (const end of ["汇总表", "明细表", "Summary", "Details"]) {
    expect(splitSidebarTitle(prefix + end)).toEqual([prefix, end]);
  }
  expect(splitSidebarTitle(prefix + "👩‍💻表")).toEqual([prefix, "👩‍💻表"]);
  expect(splitSidebarTitle("Report\n  Details")).toEqual(["Report ", "Details"]);
  expect(splitSidebarTitle("短标题")).toBeNull();
});
