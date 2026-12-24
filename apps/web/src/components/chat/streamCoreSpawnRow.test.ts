// streamCore 的 spawn-only system 行隐藏判定（spawnOnlySystemRow）。
//
// 2026-12-24 代码评审修复：useTranscriptWindow 原先内联
// `row.blocks.every(b => b.kind === "subagent_spawn")` —— 空数组的
// every() 恒为 true，导致 blocks 为空的 system 行（context chip 占位、
// 恢复占位等）被静默从转录里过滤掉。判据必须显式要求 blocks 非空。

import { describe, expect, it } from "vitest";
import { spawnOnlySystemRow } from "@/components/chat/streamCore";
import type { Block } from "@/components/chat/blocks";
import type { ChatMsg } from "@/components/chat/streamCore";

const spawn = { kind: "subagent_spawn", sessionId: "s1", goal: "g" } as Block;
const text = { kind: "text", text: "hello" } as Block;

const row = (
  role: ChatMsg["role"],
  blocks: Block[],
): Pick<ChatMsg, "role" | "blocks"> => ({ role, blocks });

describe("spawnOnlySystemRow", () => {
  it("system + 非空且全为 subagent_spawn → 隐藏", () => {
    expect(spawnOnlySystemRow(row("system", [spawn, spawn]))).toBe(true);
  });

  it("空 blocks 的 system 行不隐藏（修复：every() 空数组真空为真）", () => {
    expect(spawnOnlySystemRow(row("system", []))).toBe(false);
  });

  it("混入其他 block 的 system 行不隐藏", () => {
    expect(spawnOnlySystemRow(row("system", [spawn, text]))).toBe(false);
  });

  it("非 system 角色即使只有 spawn 块也不受此规则影响", () => {
    expect(spawnOnlySystemRow(row("assistant", [spawn]))).toBe(false);
    expect(spawnOnlySystemRow(row("user", [spawn]))).toBe(false);
  });
});
