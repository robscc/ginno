// 会话回顾「下一步 · 执行」发送管线（2026-12-31）——node 环境源码契约测试。
//
// 行为：点击下一步的按钮 = 把该步文字填进输入框并发送（走同一条 sendDraft
// 管线）。真实浏览器端到端由 packaged UI e2e test_packaged_ui_recap_step.py
// 覆盖；这里钉住 override 机制、输入回填与闸门接线。

import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const read = (rel: string) =>
  readFileSync(fileURLToPath(new URL(rel, import.meta.url)), "utf8");
const SEND = read("./stream/useComposerSend.ts");
const STREAM = read("./ChatStream.tsx");
const CARD = read("./SessionRecapCard.tsx");

describe("会话回顾下一步 → 输入并发送", () => {
  it("sendDraft 支持 overrideText：同帧 setInput 后不必等状态刷新", () => {
    expect(SEND).toContain("function sendDraft(verified = false, overrideText?: string)");
    expect(SEND).toContain("const rawInput = overrideText !== undefined ? overrideText : input;");
    expect(SEND).toContain("const text = materializeMentions(rawInput.trim(), mentionDisplayMap);");
    expect(SEND).toContain("pruneMentions(mentionsRef.current[sid] ?? [], rawInput)");
  });

  it("runRecapStep：填入输入框后立即发送（被闸门挡时文字留在输入框）", () => {
    expect(SEND).toContain("function runRecapStep(step: string)");
    expect(SEND).toContain("const text = step.trim();");
    const fn = SEND.slice(SEND.indexOf("function runRecapStep"));
    const setIdx = fn.indexOf("setInput(text);");
    const sendIdx = fn.indexOf("sendDraft(false, text);");
    expect(setIdx).toBeGreaterThan(-1);
    expect(sendIdx).toBeGreaterThan(setIdx);
    expect(SEND).toContain("creating, runRecapStep }");
  });

  it("ChatStream 接线：onRunStep + 不可发送态禁用（parked/压缩中/锁定/只读）", () => {
    expect(STREAM).toContain("creating: homeCreating, runRecapStep } = useComposerSend");
    expect(STREAM).toContain("onRunStep={runRecapStep}");
    const card = STREAM.slice(STREAM.indexOf("<SessionRecapCard"));
    expect(card).toContain("parked || compacting || !!inputLockedReason");
    expect(card).toContain("isSyncReadonly(session) || !!session.agent_readonly");
  });

  it("卡片按钮：hover/focus 显形 + 步骤文本作为 aria-label + disabled 支持", () => {
    expect(CARD).toContain("group-hover/step:opacity-100");
    expect(CARD).toContain("group-focus-within/step:opacity-100");
    expect(CARD).toContain("disabled={stepDisabled}");
    expect(CARD).toContain('tc("recap.runStepAria", { step })');
  });
});
