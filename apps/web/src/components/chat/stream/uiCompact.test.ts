// 紧凑桌面「聊天与输入」（docs/design/ui-style.md）源码契约 + 纯函数。
//
// vitest 为 node 环境无 DOM（见 vitest.config.ts「分工」）：这里钉住 Composer /
// 工具记录的结构契约与尺寸 token 的回退值，真实 Chromium 的窄窗、键盘与
// 发送/停止回归由 packages/runtime/tests/e2e/test_packaged_ui_compact_chat.py 覆盖。

import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

import enChat from "../../../../messages/en/chat.json";
import zhChat from "../../../../messages/zh-CN/chat.json";

import { ACTION_BTN, ACTION_H, COMPOSER_NARROW_PX, isNarrowWidth } from "./uiCompact";

const read = (name: string) => readFileSync(fileURLToPath(new URL(name, import.meta.url)), "utf8");
const COMPOSER = read("./Composer.tsx");
const OVERFLOW = read("./ComposerOverflow.tsx");
const PICKER = read("./Picker.tsx");
const TOOL_ROW = read("../blocks/ToolRow.tsx");
const TOOL_BLOCKS = read("../blocks/toolBlocks.tsx");
const FOLD = read("../blocks/ProcessFold.tsx");

describe("尺寸 token：带回退值，触控目标 44px", () => {
  it("小工具 28px 视觉高度，coarse 指针落到 44px", () => {
    expect(ACTION_H).toContain("h-[length:var(--ui-action-h,28px)]");
    expect(ACTION_H).toContain("[@media(pointer:coarse)]:h-11");
    expect(ACTION_BTN).toContain("w-[length:var(--ui-action-h,28px)]");
    expect(ACTION_BTN).toContain("[@media(pointer:coarse)]:w-11");
  });

  it("选择器 chip 与输入区图标按钮同高，同一行才对齐", () => {
    expect(PICKER).toContain("export const pickerStyle = `flex ${ACTION_H} max-w-full");
    expect(COMPOSER).not.toMatch(/\bh-8 w-8\b/);
  });

  it("输入外框 12px 圆角 + 面板内边距 token", () => {
    expect(COMPOSER).toContain("relative rounded-[12px] border bg-card p-[length:var(--ui-panel-pad,12px)]");
    // 手动调高时 textarea 高度 = 外框高 - 56：内边距 12×2 + 工具行 28 + 4，
    // 与旧值（10×2 + 32 + 4）一致，拖拽刻度不变。
    expect(COMPOSER).toContain("height: composerH - 56");
  });
});

describe("窄容器收纳", () => {
  it("按输入框自身宽度判定（阈值 460，非视口）", () => {
    expect(COMPOSER_NARROW_PX).toBe(460);
    expect(isNarrowWidth(459)).toBe(true);
    expect(isNarrowWidth(460)).toBe(false);
    expect(isNarrowWidth(396)).toBe(true); // 1100 宽窗口 + 右栏 380
    expect(isNarrowWidth(544)).toBe(false); // 1280 宽窗口 + 右栏 380
    expect(isNarrowWidth(1280)).toBe(false);
  });

  it("低频入口（斜杠 / 工具策略）窄时进「更多」；带状态的项（挂载 / 思考 / 服务档位）留在栏上", () => {
    expect(COMPOSER).toContain("const narrow = useComposerNarrow(composerBoxRef, COMPOSER_NARROW_PX);");
    expect(COMPOSER).toContain("{narrow ? null : slashButton}");
    expect(COMPOSER).toContain("{session && !narrow && policyEntry}");
    const overflow = COMPOSER.slice(COMPOSER.indexOf("{narrow && ("), COMPOSER.indexOf("</ComposerOverflow>"));
    expect(overflow).toContain("<OverflowRow label={tc(\"composer.slashAria\")}>{slashButton}</OverflowRow>");
    expect(overflow).toContain("{policyEntry && <OverflowRow label={ctp(\"title\")}>{policyEntry}</OverflowRow>}");
    // 既有 packaged UI 用例钉着这三项在 390 宽仍可见，不收
    expect(overflow).not.toContain("ContextFoldersChip");
    expect(overflow).not.toContain("thinkingButton");
    expect(overflow).not.toContain("serviceTierButton");
    expect(COMPOSER).toContain("{showThinking && thinkingButton}");
    expect(COMPOSER).toContain("{serviceTiers.length > 0 && serviceTierButton}");
  });

  it("发送 / 停止同一固定位：右侧组不换行，停止在前、发送在后互斥渲染", () => {
    expect(COMPOSER).toContain('ml-auto flex min-w-0 max-w-full flex-nowrap items-center justify-end gap-1.5');
    const stop = COMPOSER.indexOf("aria-label={tc(\"composer.stopAria\")}");
    const send = COMPOSER.indexOf("aria-label={tc(\"composer.sendAria\")}");
    expect(stop).toBeGreaterThan(0);
    expect(send).toBeGreaterThan(stop);
    expect(COMPOSER.slice(COMPOSER.indexOf("{running && session && !parked ? ("), COMPOSER.indexOf("{running && session && !parked ? (") + 1600)).toContain(") : (");
  });

  it("「更多」有键盘入口与打开状态：aria-expanded / aria-controls / ↓ 打开 / Esc 关闭回焦", () => {
    expect(OVERFLOW).toContain("aria-expanded={open}");
    expect(OVERFLOW).toContain("aria-controls={open ? picker.id : undefined}");
    expect(OVERFLOW).toContain('if (event.key === "ArrowDown" && !open)');
    expect(OVERFLOW).toContain("usePicker(open, () => setOpen(false))");
    expect(OVERFLOW).toContain('data-testid="composer-more"');
    expect(OVERFLOW).not.toContain("attention");
  });

  it("嵌套浮层不被外层「更多」误关", () => {
    expect(PICKER).toContain('target.closest("[data-nested-popup]")');
    expect(PICKER).toContain("data-nested-popup=\"\"");
    expect(read("./ToolPolicyPopover.tsx")).toContain('data-nested-popup=""');
  });

  it("双语词典都有「更多」文案", () => {
    for (const dict of [enChat, zhChat]) {
      const c = dict.chat.composer;
      expect(c.moreAria.length).toBeGreaterThan(0);
      expect(c.moreTitle.length).toBeGreaterThan(0);
      expect(c.moreHint.length).toBeGreaterThan(0);
    }
  });
});

describe("工具记录减重", () => {
  it("每个工具块常驻细边框；成功态也带全局状态边（2026-12-22 替代「去行边框」）", () => {
    expect(TOOL_ROW).toContain("data-tool-row=\"\"");
    expect(TOOL_ROW).not.toContain("bg-emerald-500/50");
    // 常驻边框：展开后的输出 / diff 与正文有明确边界；失败用红框 + 底色。
    expect(TOOL_ROW).toMatch(/rounded-lg border py-0\.5/);
    expect(TOOL_ROW).toContain('state === "failed" ? "border-red-500/40 bg-red-500/[0.04]" : "border-line/80"');
    // 所有状态都带 data-operation-state，成功态映射到 completed 让全局左条可见。
    expect(TOOL_ROW).toContain('data-operation-state={state === "success" ? "completed" : state}');
    // 各块自带边框后不再画相邻记录间的分隔线（会变成双线）。
    expect(TOOL_ROW).not.toContain("[data-block-idx]+[data-block-idx]>&)]:border-t");
  });

  it("执行中的单行预览与终态同款边框", () => {
    expect(TOOL_BLOCKS).toMatch(/data-operation-state="running"\s+className="[^"]*rounded-lg border border-line\/80/);
    expect(TOOL_BLOCKS).not.toContain("[data-block-idx]+[data-block-idx]>&)]:border-t");
  });

  it("折叠组去掉外边框，失败 / 等待计数与统计文案保留", () => {
    expect(FOLD).toContain('"my-2 min-w-0 rounded-lg bg-card2/50"');
    expect(FOLD).toContain("data-process-stats");
    expect(FOLD).toContain("tc(\"process.failedCount\", { count: attention.failed })");
    expect(FOLD).toContain("tc(\"process.waitingCount\", { count: attention.waiting })");
  });

  it("用户与助手正文保持 14px（text-sm）", () => {
    expect(read("../streamCards.tsx")).toMatch(/data-message-bubble=\{grouped \? undefined : "assistant"\}[^\n]+ text-sm leading-relaxed/);
    expect(read("./TranscriptList.tsx")).toContain('data-message-bubble="assistant" data-recovery-group');
    expect(read("./TranscriptList.tsx")).toContain("data-message-bubble=\"user\"");
    expect(read("./TranscriptList.tsx")).toContain("max-w-[78%] rounded-xl rounded-tr-md border px-3.5 py-2 text-sm");
  });
});
