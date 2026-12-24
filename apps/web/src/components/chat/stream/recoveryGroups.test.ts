import { describe, expect, it } from "vitest";
import type { ChatMsg } from "../streamCore";
import { recoveryGroups } from "./recoveryGroups";

const first: ChatMsg = { role: "assistant", id: "a", agentId: "dev", blocks: [] };
const resume: ChatMsg = {
  ...first, id: "b", turnId: "lw-123",
  blocks: [{ kind: "task_event", ev: "lastwords", taskId: "lastwords-test" }],
};
const echo: ChatMsg = { role: "user", id: "e", turnId: resume.turnId,
  blocks: [{ kind: "text", text: "[lastwords] restart" }] };

describe("recovery groups", () => {
  it("preserves indices across live and compacted continuations", () => {
    const rows = [first, echo, { ...resume, blocks: [] }, { ...resume, turnId: "keep_old", blocks: [{ kind: "task_event" as const,
      ev: "lastwords", taskId: "lastwords-test", legacyResume: true }] }];
    expect(recoveryGroups(rows, [0, 1, 2, 3])).toEqual([[
      { index: 0 }, { index: 2, echo: 1, receipt: false }, { index: 3, receipt: true },
    ]]);
    expect(recoveryGroups(rows, [1, 2])).toHaveLength(2);
    expect(recoveryGroups(rows, [0, 3])).toHaveLength(2);
  });
  it("keeps notifications, handoffs and unrelated user messages separate", () => {
    for (const changed of [{ agentId: "other" }, { turnId: "lastwords-notify" },
      { turnId: undefined }, { turnId: "keep_notify" }, { blocks: [] }]) {
      expect(recoveryGroups([first, { ...resume, ...changed }], [0, 1])).toHaveLength(2);
    }
    expect(recoveryGroups([first, { ...echo, turnId: "other" }, resume], [0, 1, 2])).toHaveLength(3);
  });
});
