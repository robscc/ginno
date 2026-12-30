// Composer 空输入 Backspace 两段式删附件（2026-12-30 用户定稿）——node 环境
// 源码契约测试。
//
// 语义：按两下删一个——第一下只把最后一个附件标成「已选中」（色块垫在
// 背后），第二下才删；按住连发不算第二下；有文字时 Backspace 只退格文本。
// 行为真实性（真实键盘、选中态 DOM、两次删完两张图）由 packaged UI e2e
// test_packaged_ui_composer_backspace_attachments.py 覆盖；这里钉住判定
// 顺序、守卫与两段式状态机。

import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const read = (rel: string) =>
  readFileSync(fileURLToPath(new URL(rel, import.meta.url)), "utf8");
const COMPOSER = read("./Composer.tsx");
const ROWS = read("./ComposerAttachmentRows.tsx");

describe("Composer：空输入 Backspace 两段式删除附件", () => {
  const keydown = COMPOSER.slice(
    COMPOSER.indexOf("onKeyDown={(e) => {", COMPOSER.indexOf("<textarea")),
    COMPOSER.indexOf("rows={appMode"),
  );
  const attachmentBranch = keydown.slice(
    keydown.indexOf("空输入退格 = 两段式删附件"),
    keydown.indexOf("if (!input && !e.currentTarget.value && session && steerItems.length"),
  );

  it("第一下只选中不删除，第二下才删，且每次删末尾一个", () => {
    expect(attachmentBranch).toContain("if (e.repeat) return;");
    expect(attachmentBranch).toContain(
      'const target: "image" | "file" = fileAttachments.length > 0 ? "file" : "image";',
    );
    expect(attachmentBranch).toContain("if (armedAttachment === target)");
    expect(attachmentBranch).toContain("setArmedAttachment(null);");
    expect(attachmentBranch).toContain("setArmedAttachment(target);");
    // 先删文件（文件行在下、更近光标），再删图片，均删末尾一个
    expect(attachmentBranch).toContain("setFileAttachments((l) => l.slice(0, -1));");
    expect(attachmentBranch).toContain("setAttachments((l) => l.slice(0, -1));");
    expect(attachmentBranch.indexOf("setFileAttachments")).toBeLessThan(
      attachmentBranch.indexOf("setAttachments"),
    );
    // 外层选中分支（最后一个 else，即 setArmedAttachment(target) 那段）不得顺手删除
    const elseIdx = attachmentBranch.lastIndexOf("} else {");
    expect(elseIdx).toBeGreaterThan(-1);
    const elseBlock = attachmentBranch.slice(elseIdx);
    expect(elseBlock).toContain("setArmedAttachment(target);");
    expect(elseBlock).not.toContain("slice(0, -1)");
  });

  it("空输入 + 有附件 + 无修饰键才进分支；有文字/修饰键不抢", () => {
    expect(attachmentBranch).toContain("!input && !e.currentTarget.value");
    expect(attachmentBranch).toContain(
      "(fileAttachments.length > 0 || attachments.length > 0)",
    );
    expect(attachmentBranch).toContain(
      "!e.ctrlKey && !e.metaKey && !e.altKey && !e.shiftKey",
    );
  });

  it("选中态在输入/切会话/附件变化/失焦/指针按下时清掉", () => {
    expect(COMPOSER).toContain(
      'const [armedAttachment, setArmedAttachment] = useState<"image" | "file" | null>(null);',
    );
    expect(COMPOSER).toContain(
      "setArmedAttachment(null);\n  }, [session?.id, input, attachments.length, fileAttachments.length]);",
    );
    expect(COMPOSER).toContain("onPointerDown={() => { backspaceAt.current = null; setArmedAttachment(null); }}");
    expect(COMPOSER).toContain("setArmedAttachment(null); }}");
  });

  it("选中下标传给附件行渲染（只标最后一个，色块垫在背后）", () => {
    expect(COMPOSER).toContain(
      'selectedImageIndex={armedAttachment === "image" ? attachments.length - 1 : null}',
    );
    expect(COMPOSER).toContain(
      'selectedFileIndex={armedAttachment === "file" ? fileAttachments.length - 1 : null}',
    );
    // 图片：色块 absolute 垫在背后 + 缩略图相对定位压在上面
    expect(ROWS).toContain('data-attachment-selected={selected ? "true" : undefined}');
    expect(ROWS).toContain('data-testid="attachment-selected-block"');
    expect(ROWS).toContain("pointer-events-none absolute -inset-1.5 rounded-xl bg-violet/30");
    expect(ROWS).toContain('className={`relative h-14 w-14 rounded-lg border object-cover');
    // 文件芯片：选中的整块底改为 violet 色块
    expect(ROWS).toContain('selected ? "border-violet bg-violet/25 ring-2 ring-violet/60" : "border-line bg-card2"');
  });

  it("优先级高于 steer 召回：附件清空后才可能双按召回", () => {
    expect(keydown.indexOf("空输入退格 = 两段式删附件")).toBeGreaterThan(-1);
    expect(keydown.indexOf("空输入退格 = 两段式删附件")).toBeLessThan(
      keydown.indexOf("if (!input && !e.currentTarget.value && session && steerItems.length"),
    );
  });
});
