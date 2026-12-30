import { describe, expect, it } from "vitest";
import type { SessionMeta } from "@/lib/types";
import type { ChatMsg } from "./streamCore";
import { isLongAssistantTurn, shouldAutoRecapOnOpen, visibleTextTurnCount } from "./recapTrigger";

function msg(role: ChatMsg["role"], blocks: ChatMsg["blocks"], extra: Partial<ChatMsg> = {}): ChatMsg {
  return { id: `${role}-${Math.random()}`, role, blocks, ...extra };
}

describe("session recap triggers", () => {
  it("counts distinct visible text turns only", () => {
    const messages: ChatMsg[] = [
      msg("user", [{ kind: "text", text: "你好" }], { turnId: "t1" }),
      msg("assistant", [{ kind: "text", text: "在" }], { turnId: "t1" }),
      msg("assistant", [{ kind: "tool", id: "1", name: "bash", content: "x", pending: false }], { turnId: "t2" }),
      msg("user", [{ kind: "text", text: "   " }], { turnId: "t3" }),
      msg("system", [{ kind: "context", text: "ctx" }], { turnId: "t4" }),
      msg("user", [{ kind: "text", text: "继续" }], { turnId: "t5" }),
    ];
    expect(visibleTextTurnCount(messages)).toBe(2);
  });

  it("detects long turns by tool count, blocks or text length", () => {
    const tool = { kind: "tool" as const, id: "1", name: "bash", content: "ok", pending: false };
    expect(isLongAssistantTurn(msg("assistant", [tool, tool, tool]))).toBe(false);
    expect(isLongAssistantTurn(msg("assistant", [tool, tool, tool, tool]))).toBe(true);
    const visibles = Array.from({ length: 8 }, () => ({ kind: "text" as const, text: "x" }));
    expect(isLongAssistantTurn(msg("assistant", visibles))).toBe(true);
    expect(isLongAssistantTurn(msg("assistant", [{ kind: "text", text: "x".repeat(3000) }]))).toBe(true);
    expect(
      isLongAssistantTurn(msg("assistant", [{ kind: "text", text: "短" }, { kind: "thinking", text: "x".repeat(9000) }])),
    ).toBe(false);
    expect(isLongAssistantTurn(msg("user", [tool, tool, tool, tool]))).toBe(false);
    expect(isLongAssistantTurn(undefined)).toBe(false);
    expect(isLongAssistantTurn(null)).toBe(false);
  });

  it("auto-recaps on reopen: next day, or old session without a recap", () => {
    const now = new Date(2026, 11, 30, 9, 0, 0);
    const todayStart = new Date(2026, 11, 30, 0, 0, 0).getTime() / 1000;
    const messages: ChatMsg[] = [
      msg("user", [{ kind: "text", text: "一" }], { turnId: "t1" }),
      msg("assistant", [{ kind: "text", text: "二" }], { turnId: "t1" }),
      msg("user", [{ kind: "text", text: "三" }], { turnId: "t2" }),
    ];
    const session = { id: "s1", updated: todayStart - 3600 } as SessionMeta;
    const recapToday = { summary: "s", next_steps: [], generated_at: todayStart + 60, trigger: "manual" as const };
    const recapYesterday = { ...recapToday, generated_at: todayStart - 60 };

    expect(shouldAutoRecapOnOpen(recapToday, session, messages, now)).toBe(false);
    expect(shouldAutoRecapOnOpen(recapYesterday, session, messages, now)).toBe(true);
    // no cached recap: auto only when the session's last activity is from before today
    expect(shouldAutoRecapOnOpen(null, session, messages, now)).toBe(true);
    expect(shouldAutoRecapOnOpen(null, { ...session, updated: todayStart + 60 }, messages, now)).toBe(false);
    // not enough visible turns
    expect(shouldAutoRecapOnOpen(recapYesterday, session, messages.slice(0, 1), now)).toBe(false);
    expect(shouldAutoRecapOnOpen(recapYesterday, null, messages, now)).toBe(false);
  });
});
