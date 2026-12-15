import { describe, expect, it } from "vitest";
import type { SessionMeta } from "../types";
import { fillSubagentModel } from "./subagentModel";

const row: SessionMeta = {
  id: "child", type: "subagent", provider: "", model: "", agent_id: null,
  title: "child", icon: "boxes", created: 1, updated: 1,
};
const frame = { session_id: row.id, parent_session_id: "parent", goal: "test", provider: "custom" };

describe("live child model", () => {
  it.each(["codex/gpt-6.3-astra", "override"])('shows resolved %s immediately', (model) => {
    expect(fillSubagentModel(row, { ...frame, model, thinking_effort: "high" }))
      .toMatchObject({ model, provider: "custom", thinking_effort: "high" });
  });
  it("fills a legacy placeholder even with unchanged status and preserves a subsequent selection", () => {
    expect(fillSubagentModel(row, frame)).toBe(row);
    const selected = fillSubagentModel(row, { ...row, provider: "p", model: "new" });
    expect(selected.model).toBe("new");
    expect(fillSubagentModel(selected, { ...frame, model: "old" })).toBe(selected);
  });
  it("keeps remote peer identity and leaves delegation rows alone", () => {
    const remote = { ...frame, model: "local", remote_peer: "peer" };
    expect(fillSubagentModel(row, remote).remote_peer).toBe("peer");
    const delegation = { ...row, type: "delegation" as const };
    expect(fillSubagentModel(delegation, remote)).toBe(delegation);
  });
});
