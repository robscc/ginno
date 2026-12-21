/* 右栏紧凑化（ui-style.md「右侧面板」）的源码断言测试——node 无 DOM，照
 * TasksOverviewPanel.test.tsx 范式；真实键盘/焦点/窄宽栏由 Chromium e2e 覆盖。
 * 不弱化 TasksOverviewPanel.test.tsx 的既有断言，这里只钉新契约。 */
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

import enRightAll from "../../../messages/en/right.json";
import zhRightAll from "../../../messages/zh-CN/right.json";

const zhRight = zhRightAll.right;
const enRight = enRightAll.right;
const src = (name: string) =>
  readFileSync(fileURLToPath(new URL(`./${name}`, import.meta.url)), "utf8");
const HEADER = src("PanelHeader.tsx");
const TASKS = src("TasksOverviewPanel.tsx");
const ARTIFACTS = src("ArtifactsPanel.tsx");
const RESOURCES = src("SessionResources.tsx");
const RIGHT_PANEL = src("RightPanel.tsx");
const SECTION = (text: string, from: string, to: string) => {
  const i = text.indexOf(from);
  const j = text.indexOf(to, i);
  expect(i).toBeGreaterThan(-1);
  expect(j).toBeGreaterThan(i);
  return text.slice(i, j);
};

const PAD = "var(--ui-panel-pad,12px)";
const TOUCH = "[@media(hover:none)]:opacity-100";

describe("PanelHeader：主要面板头共用左右边距与高度", () => {
  it("边距 / 头高 / 字号只读全局变量并带回退（12px / 控件高+4 / 0.8125rem）", () => {
    expect(HEADER).toContain('export const PANEL_PAD_X = "px-[var(--ui-panel-pad,12px)]"');
    expect(HEADER).toContain('"calc(var(--ui-control-h, 32px) + 4px)"');
    expect(HEADER).toContain('"var(--ui-font, 0.8125rem)"');
    expect(HEADER).toContain("${PANEL_PAD_X}");
    expect(HEADER).toContain("minHeight: PANEL_HEAD_MIN");
    expect(HEADER).toContain("fontSize: UI_FONT");
  });

  it("运行 / 产物面板头走 PanelHeader；记忆 / 工作流 / 总结 / 会话工作共用同一组常量", () => {
    for (const text of [TASKS, ARTIFACTS]) {
      expect(text).toContain('from "./PanelHeader"');
      expect(text).toContain("<PanelHeader");
    }
    for (const name of ["MemoryPanel.tsx", "WorkflowPanel.tsx", "SynthesisPanel.tsx", "SessionWorkSection.tsx"]) {
      const text = src(name);
      expect(text).toContain("${PANEL_PAD_X}");
      expect(text).toContain("minHeight: PANEL_HEAD_MIN");
      expect(text).toContain("fontSize: UI_FONT");
      // 旧的 16px 头部左右边距与固定 14px 标题不得残留
      expect(text).not.toContain('className="flex items-center px-4 pb-2 pt-4"');
      expect(text).not.toContain('text-sm font-semibold text-txt');
    }
  });

  it("面板正文 / 横幅与头部对齐：不再写死 px-4 / mx-4", () => {
    expect(TASKS).not.toMatch(/\b(mx|px)-4\b/);
    expect(ARTIFACTS).not.toMatch(/\b(mx|px)-4\b/);
    expect(RESOURCES).toContain("${PANEL_PAD_X}");
    expect(RESOURCES).not.toContain("px-4 py-2");
  });
});

describe("任务列表：行无边框，停止直达且保留确认", () => {
  it("任务行去掉 border/bg-card 卡片壳，只保留悬停底色", () => {
    const row = TASKS.match(/<div\s+key=\{handleKey\(h\)\}[\s\S]*?data-handle-id=\{h\.id\}[^>]*>/)![0];
    expect(row).toContain("hover:bg-card/60");
    expect(row).not.toMatch(/\bborder\b/);
    expect(row).not.toContain("bg-card ");
    expect(row).not.toContain("onClick");
  });

  it("停止按钮常态无边框、始终渲染、不可停止时置灰，点击前仍走 ConfirmModal", () => {
    const stop = SECTION(TASKS, "{/* stoppable=false", "</button>");
    expect(stop).not.toMatch(/\bborder(-[a-z0-9/]+)?\b/);
    expect(stop).not.toMatch(/opacity-0|invisible/);
    expect(stop).toContain("text-muted hover:bg-red/10 hover:text-red");
    expect(stop).toContain('min-h-[var(--ui-action-h,28px)]');
    expect(stop).toContain("focus-visible:outline-violet");
    // 可读名称来自按钮文字 + title（不额外加 aria-label，避免与标题导航按钮同名）。
    expect(stop).toContain("title={stopDisabled ? stopHint : t(`stopBtn.${grp.kind}`)}");
    expect(TASKS).toMatch(/if \(!stopDisabled\) setConfirmTarget\(h\)/);
    expect(TASKS).toMatch(/disabled=\{stopDisabled\}/);
    expect(TASKS).toContain("<ConfirmModal");
    expect(TASKS).toContain('stopConfirmVariant(confirmTarget.kind) === "pause"');
  });

  it("标题仍是导航按钮，DOM 序在停止之前，可键盘到达", () => {
    const title = SECTION(TASKS, "{jump ? (\n                                <button", "</button>");
    expect(title).toContain('type="button"');
    expect(title).toContain("focus-visible:outline-blue");
    expect(TASKS.indexOf('t("openTitle"')).toBeLessThan(TASKS.indexOf("tasks-overview-stop-${h.kind}"));
  });
});

describe("产物：文件名是独立键盘入口，悬停操作可聚焦、触屏可见", () => {
  const row = SECTION(ARTIFACTS, "const renderRow = (a: Artifact)", "const renderFoldedRow");

  it("文件名渲染为原生 button（aria-label 走词典），Enter/Space 直接预览", () => {
    const name = SECTION(row, "{clickable ? (\n          <button", "</button>");
    expect(name).toContain('data-testid="artifact-preview"');
    expect(name).toContain('type="button"');
    expect(name).toContain('aria-label={t("previewName", { name: a.name })}');
    expect(name).toContain("void openArtifact(a)");
    expect(name).toContain("e.stopPropagation()");
    expect(name).toContain("focus-visible:outline-violet");
    expect(name).toContain('min-h-[var(--ui-action-h,28px)]');
  });

  it("行内操作不再用 invisible（不可聚焦）：悬停 / 焦点 / 触屏三条路径都能显示", () => {
    expect(row).not.toContain("invisible");
    const buttons = row.match(/<button[\s\S]*?<\/button>/g)!.filter((b) => b.includes('h-7 w-7'));
    expect(buttons.length).toBe(5);
    for (const b of buttons) {
      expect(b).toContain("group-hover:opacity-100");
      expect(b).toContain("focus-visible:opacity-100");
      expect(b).toContain("focus-visible:outline-violet");
      expect(b).toContain(TOUCH);
      expect(b).toMatch(/aria-label=\{[^}]+\}/); // 图标按钮都有可读名称
    }
    for (const id of ["artifact-open-external", "artifact-reveal", "artifact-download", "artifact-delete"]) {
      expect(row).toContain(`data-testid="${id}"`);
    }
    expect(row).toContain('data-testid="artifact-preview"');
    expect(row).toContain('data-artifact-row={a.id}');
  });

  it("长路径不撑横向滚动：名称与路径都可收缩并截断", () => {
    expect(row).toContain('className={`${rowStyles.row} group flex min-w-0 items-center');
    expect(row).toContain('className={`${rowStyles.path} min-w-0 truncate text-xs text-faint`} title={a.ref}');
  });

  it("文件名显式声明字号：不继承浏览器默认 16px（2026-12-22 右栏字号回归）", () => {
    // 右栏是信息浏览区，文件名与辅助信息同为 meta 档。可点 button 与不可点 span
    // 两个分支都要带 text-meta，否则 16px 标题对 11px 辅助字落差过大。
    const preview = SECTION(row, "{clickable ? (", "</button>");
    expect(preview).toMatch(/\btext-meta\b/);
    const plain = SECTION(row, '<span className="min-w-0 truncate', "{a.name}");
    expect(plain).toMatch(/\btext-meta\b/);
  });
});

describe("会话资源：摘要可展开，释放动作仍经确认", () => {
  it("aria-expanded + aria-controls 开关，默认展开，偏好写入 localStorage", () => {
    expect(RESOURCES).toContain('aria-expanded={expanded}');
    expect(RESOURCES).toContain("aria-controls={`session-resources-list-${sessionId}`}");
    expect(RESOURCES).toContain('data-testid="session-resources-toggle"');
    expect(RESOURCES).toContain('localStorage.getItem(EXPAND_KEY) !== "0"');
    expect(RESOURCES).toContain("focus-visible:outline-violet");
    expect(RESOURCES).toContain("{expanded && rows.length > 0 &&");
    expect(RESOURCES).toContain("data-resource-state={row.state}");
    expect(RESOURCES).toContain("<ConfirmModal");
    expect(RESOURCES).toContain('data-session-resources={sessionId}');
  });

  it("资源卡去掉边框，资源标识可断行", () => {
    expect(RESOURCES).toContain('className="rounded-md bg-card/50 p-2 leading-5"');
    expect(RESOURCES).toContain('className="break-all"');
  });
});

describe("页签条未动：自定义顺序 / 当前选中 / 运行计数 / 未读保留", () => {
  it("RightPanel 仍按 visibleRightTabs 渲染并带 aria-selected、运行徽标与未读", () => {
    expect(RIGHT_PANEL).toContain("g.visibleRightTabs");
    expect(RIGHT_PANEL).toContain("aria-selected={inOverflow ? undefined : tab === meta.id}");
    expect(RIGHT_PANEL).toContain("g.setRightTab(meta.id, { manual: true })");
    expect(RIGHT_PANEL).toContain("showRunningBadge = runningTotal > 0");
    expect(RIGHT_PANEL).toContain("const showNoticeUnread = meta.id === \"notice\" && noticeUnread > 0");
    expect(RIGHT_PANEL).toContain("moreOpen");
    expect(RIGHT_PANEL).toContain('t("moreTabs")');
  });
});

describe("双语词典", () => {
  it("新增键中英一致且占位符一致", () => {
    expect(zhRight.tasksOverview.totalLabel).toContain("{n}");
    expect(enRight.tasksOverview.totalLabel).toContain("{n}");
    expect(zhRight.artifacts.previewName).toContain("{name}");
    expect(enRight.artifacts.previewName).toContain("{name}");
    expect(zhRight.resources.summary).toContain("{n}");
    expect(enRight.resources.summary).toContain("{n}");
    expect(RESOURCES).toContain('useTranslations("right.resources")');
  });
});
