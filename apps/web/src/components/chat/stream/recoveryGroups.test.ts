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
      { index: 0 }, { index: 2, echo: 1, receipt: 0 }, { index: 3, receipt: 1 },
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


const before = { ...first, turnId: "origin" };
const link = { recoveryId: "r1", sourceTurnId: "origin", resumeTurnId: "lw-123" };
const noticeBlock = {
  kind: "task_event" as const, ev: "lastwords", taskId: "lastwords-test",
  recovery: { recoveryId: "r1", sourceTurnId: "origin" },
};
const notice: ChatMsg = { id: "notice", role: "user", blocks: [noticeBlock] };
const live = { ...resume, blocks: [], recovery: link };
const receipt = { ...noticeBlock, recovery: link };
const replay = { ...resume, blocks: [noticeBlock, receipt, { kind: "text" as const, text: "Continued" }] };

describe("lastwords recovery chain", () => {
  it("keeps a matched notification and live echo in one bubble, including repeated recovery", () => {
    const next = { ...live, id: "c", turnId: "lw-456", recovery: { ...link, sourceTurnId: "lw-123", resumeTurnId: "lw-456" } };
    const rows = [before, notice, echo, live, { ...echo, turnId: next.turnId }, next];
    const groups = recoveryGroups(rows, [0, 1, 2, 3, 4, 5]);
    expect(groups).toHaveLength(1);
    expect(groups[0].map(r => r.index)).toEqual([0, 3, 5]);
    expect(groups[0][1]).toMatchObject({ notice: 1, echo: 2 });
    expect(recoveryGroups([before, notice, live], [0, 1, 2])).toHaveLength(1);
    expect(recoveryGroups(rows, [0, 2, 3])).toHaveLength(3);
  });
  it("consumes only matching leading receipts and never a real message or an unrelated task", () => {
    expect(recoveryGroups([before, replay], [0, 1])[0][1]).toMatchObject({ receipt: 2 });
    for (const changed of [{ sourceTurnId: "wrong" }, { resumeTurnId: "lw-wrong" }, { backgroundOnly: true }]) {
      expect(recoveryGroups([before, echo, { ...live, recovery: { ...link, ...changed } }], [0, 1, 2])).toHaveLength(3);
    }
    expect(recoveryGroups([before, notice], [0, 1])).toHaveLength(2);
    for (const boundary of [{ ...before, error: true }, { ...before, agentId: "another" },
      { ...before, turnId: "earlier" }]) {
      expect(recoveryGroups([boundary, notice, echo, live], [0, 1, 2, 3])).toHaveLength(4);
    }
    for (const block of [{ ...noticeBlock, ev: "finished" },
      { ...noticeBlock, recovery: { ...noticeBlock.recovery, recoveryId: "unrelated" } }]) {
      expect(recoveryGroups([before, { ...notice, blocks: [block] }, echo, live], [0, 1, 2, 3])).toHaveLength(4);
      expect(recoveryGroups([before, { ...replay, blocks: [block, receipt] }], [0, 1])).toHaveLength(2);
    }
    expect(recoveryGroups([before, { ...echo, turnId: "human" }, live], [0, 1, 2])).toHaveLength(3);
  });
});
