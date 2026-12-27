/* 新设计 2/5（docs/design/ui-style.md「工作区」）：侧栏紧凑化的源码契约。
 * node 无 DOM，照 agentIdentityContract.test.ts 范式做源码断言；渲染、键盘与
 * 尺寸的真实性由 packaged UI e2e（test_packaged_ui_compact_navigation.py）覆盖。 */
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

import enShell from "../../../messages/en/shell.json";
import zhShell from "../../../messages/zh-CN/shell.json";

const read = (rel: string) => readFileSync(fileURLToPath(new URL(rel, import.meta.url)), "utf8");
const HEADER = read("./SidebarHeader.tsx");
const FOOTER = read("./SidebarFooter.tsx");
const FOOTER_CSS = read("./SidebarFooter.module.css");
const SEARCH_CSS = read("./SidebarSearchRow.module.css");
const TOPBAR = read("./TopBar.tsx");
const SHELL = [read("./AppShell.tsx"), read("./useShellShortcuts.ts")].join("\n");

/** 去掉 JSX 注释后再数：注释里的示例不算入口。 */
const strip = (src: string) => src.replace(/\{\/\*[\s\S]*?\*\/\}/g, "").replace(/\/\*[\s\S]*?\*\//g, "");
const count = (src: string, needle: string) => src.split(needle).length - 1;

describe("页脚：四个高频文字入口，低频收进「更多」", () => {
  it("页脚常驻入口恰好四个：任务｜知识库｜更多｜设置（按此顺序）", () => {
    const body = strip(FOOTER);
    const order = [...body.matchAll(/data-sidebar-entry="(tasks|kb|more|settings)"/g)].map((m) => m[1]);
    expect(order).toEqual(["tasks", "kb", "more", "settings"]);
    expect(FOOTER).toContain('href="/tasks"');
    expect(FOOTER).toContain('href="/kb"');
    expect(FOOTER).toContain('const SETTINGS_HREF = "/settings/connections/model-api";');
    expect(FOOTER).toContain("href={SETTINGS_HREF}");
  });

  it("五个低频入口只在「更多」菜单里：路由一个不少、顺序固定", () => {
    const body = strip(FOOTER);
    const menu = body.slice(body.indexOf("data-sidebar-more-menu"), body.lastIndexOf("</div>\n        </div>"));
    const order = [...menu.matchAll(/data-sidebar-entry="(connectors|scheduled|instincts|workflows)"/g)].map((m) => m[1]);
    expect(order).toEqual(["connectors", "scheduled", "instincts", "workflows"]);
    expect(menu).toContain("<DelegatedInboxNav");
    expect(menu).toContain('href="/connectors"');
    expect(menu).toContain('href="/scheduled"');
    expect(menu).toContain('href="/workflows"');
    expect(menu).toContain("instinctsHref({ agentId: instinctAgentId, onTeam })");
    // 原八条路由合计仍各有且只有一个链接（没有因收进而丢失或重复）
    for (const href of ['href="/connectors"', 'href="/scheduled"', 'href="/tasks"', 'href="/kb"', 'href="/workflows"']) {
      expect(count(strip(FOOTER), href), href).toBe(1);
    }
    expect(count(strip(FOOTER), "<DelegatedInboxNav")).toBe(1);
    expect(count(strip(FOOTER), "instinctsHref({")).toBe(1);
  });

  it("「更多」是带菜单语义的按钮，键盘可开可关，焦点回到按钮", () => {
    expect(FOOTER).toContain('aria-haspopup="menu"');
    expect(FOOTER).toContain("aria-expanded={moreOpen}");
    expect(FOOTER).toContain('role="menu"');
    expect(count(FOOTER, 'role="menuitem"')).toBe(4); // 第五项代聊由 DelegatedInboxNav 渲染
    expect(FOOTER).toContain("<DelegatedInboxNav");
    expect(FOOTER).toContain('e.key === "Escape"');
    expect(FOOTER).toContain("closeMore(true)");
    expect(FOOTER).toContain("moreRef.current?.focus()");
    // 打开后焦点落到菜单第一项；Tab 走出首尾即收起
    expect(FOOTER).toContain('menuRef.current?.querySelector<HTMLElement>("a, button")?.focus()');
    expect(FOOTER).toMatch(/e\.shiftKey && active === first/);
    expect(FOOTER).toMatch(/!e\.shiftKey && active === last/);
    // 点击菜单外、路由变化都收起
    expect(FOOTER).toContain('document.addEventListener("pointerdown", onPointer)');
    expect(FOOTER).toMatch(/useEffect\(\(\) => \{\s*setMoreOpen\(false\);\s*\}, \[pathname\]\)/);
  });

  it("保留徽标与当前页状态：任务运行数、连接器/定时状态点、代聊角标、通知铃", () => {
    expect(FOOTER).toContain("tasksRunning > 0");
    expect(FOOTER).toContain('connectorDot === "error"');
    expect(FOOTER).toContain('scheduleDot === "off"');
    expect(FOOTER).toContain("<UnseenBadge");
    expect(FOOTER).toContain("<NoticeBell />");
    expect(FOOTER).toContain("© 2026 GinnoWork");
    expect(FOOTER).toContain("notifyTaskTransitions(tasks)");
    expect(FOOTER).toContain("setInterval(poll, 5000)");
    for (const flag of ["onTasks", "onKb", "onSettings"]) {
      expect(FOOTER, flag).toContain(`aria-current={${flag} ? "page" : undefined}`);
    }
    // 隐藏页当前打开时，「更多」自己呈现选中态
    expect(FOOTER).toContain("const moreActive = onConnectors || onDelegatedInbox || onScheduled || onInstincts || onWorkflows;");
    expect(FOOTER).toContain('aria-current={moreActive ? "page" : undefined}');
    expect(FOOTER).toContain("useDelegatedInbox(delegatedInboxProject)");
    expect(FOOTER).toContain("Math.max(scheduleUnseen.total, delegatedBadge, 0)");
  });

  it("入口命中范围 44px；窄侧栏折成 2×2 而不是截断文字；不碰全局样式", () => {
    expect(FOOTER_CSS).toMatch(/\.entry\s*\{[^}]*min-height:\s*44px/);
    expect(FOOTER_CSS).toMatch(/\.rowNarrow\s*\{[^}]*repeat\(2, minmax\(0, 1fr\)\)/);
    expect(FOOTER).toContain("const NARROW_WIDTH = 240;");
    expect(FOOTER).toContain("rowWidth <= NARROW_WIDTH ? s.rowNarrow");
    expect(FOOTER_CSS).toContain("var(--ui-panel-pad, 12px)");
    expect(FOOTER_CSS).toContain("var(--ui-control-h, 32px)");
    expect(FOOTER_CSS).toContain("var(--ui-font, 0.8125rem)");
    expect(FOOTER).toContain('className={`nav-item ${onConnectors ? "nav-item-active" : ""}');
    // 没有把页脚做成 CSS 容器（会改变弹层 fixed 定位的包含块）
    expect(FOOTER_CSS).not.toContain("container-type");
    // 菜单内的外链组件（代聊入口带全局 .nav-item）与自绘四项同行高，保证五项等高
    expect(FOOTER_CSS).toMatch(/\.menu :global\(\.nav-item\)\s*\{[^}]*line-height:\s*18px/);
  });
});

describe("搜索行：就地筛选与全局搜索合并到一行", () => {
  it("一行里同时有筛选输入和 ⌘K 全局入口；两个回调都接到 AppShell", () => {
    expect(count(HEADER, "data-sidebar-search")).toBe(1);
    const row = HEADER.slice(HEADER.indexOf("data-sidebar-search"), HEADER.indexOf("</div>", HEADER.indexOf("data-sidebar-search")));
    expect(row).toContain("onChange={(e) => onFilterQueryChange(e.target.value)}");
    expect(row).toContain('if (e.key === "Escape") onFilterQueryChange("")');
    expect(row).toContain("{filteredCount}/{totalCount}");
    expect(row).toContain('aria-label={t("filter.clear")}');
    expect(row).toContain("data-sidebar-global-search");
    expect(row).toContain("onClick={onSearch}");
    expect(row).toContain("⌘K");
    // 旧的两行布局已移除：没有独立的「搜索会话」nav 行
    expect(strip(HEADER)).not.toMatch(/<button onClick=\{onSearch\} className="nav-item"/);
    expect(SHELL).toContain("onSearch={() => setSearchOpen(true)}");
    expect(SHELL).toContain("filterQuery={sidebarFilter}");
  });

  it("窄侧栏收起入口文字但保留可访问名称；输入框 Esc 只清筛选", () => {
    expect(HEADER).toContain("const SEARCH_NARROW_WIDTH = 236;");
    expect(HEADER).toContain('<span className={searchNarrow ? "sr-only" : s.globalLabel}>');
    expect(HEADER).toContain('aria-label={t("nav.searchSessions")}');
    expect(SEARCH_CSS).toMatch(/\.global\s*\{[^}]*min-height:\s*var\(--ui-action-h, 28px\)/);
    expect(SEARCH_CSS).toMatch(/@media \(pointer: coarse\)\s*\{\s*\.global\s*\{[^}]*min-height:\s*44px/);
    expect(SEARCH_CSS).toContain("var(--ui-control-h, 32px)");
  });

  it("⌘K / ⌘N 全局快捷键仍由 AppShell 接管", () => {
    expect(SHELL).toContain('} else if (k === "k") {');
    expect(SHELL).toContain("setSearchOpen(true)");
  });
});

describe("左栏字号层级（2026-12-22 字体方案）", () => {
  const ROW = strip(read("./SidebarSessionRow.tsx"));
  const RUN_ROW = strip(read("./SidebarRunRow.tsx"));

  it("会话行与运行行显式声明 body 档，不继承 .nav-item 的 14px", () => {
    // `.nav-item` 是 text-sm（14px，与对话正文同档）。左栏是导航区，列表主文本应为
    // body 13px——与底部导航（menuItem 用 --ui-font）和右栏文件名同档，且低于对话正文，
    // 保持「侧栏 < 阅读区」的层级。不改 .nav-item 本身：它被 5 处共用。
    expect(ROW).toMatch(/className=\{`nav-item group \$\{styles\.row\} text-body /);
    expect(RUN_ROW).toMatch(/className=\{`nav-item group text-body /);
  });

  it("头部「新建会话」入口同档，不比会话行大", () => {
    expect(strip(HEADER)).toMatch(/className="nav-item text-body" title=\{t\("nav\.newSessionHint"\)\}/);
  });
});

describe("标题栏与词典", () => {
  it("会话标题栏单行基准 48px，不再强制 56px", () => {
    expect(TOPBAR).toContain('style={{ minHeight: "var(--ui-titlebar-h, 48px)" }}');
    expect(TOPBAR).not.toContain("min-h-14");
  });

  it("新增文案双语齐备且占位符一致", () => {
    for (const key of ["more", "moreHint", "morePending", "tasksShort", "kbShort"]) {
      expect(zhShell.shell.nav[key as keyof typeof zhShell.shell.nav], key).toBeTruthy();
      expect(enShell.shell.nav[key as keyof typeof enShell.shell.nav], key).toBeTruthy();
    }
    expect(zhShell.shell.nav.morePending).toContain("{n}");
    expect(enShell.shell.nav.morePending).toContain("{n}");
    // 短标签必须能放进 288px 侧栏的四分之一格（实测 Knowledge 在 en 下被截断，改用 Library）
    for (const label of [zhShell.shell.nav.tasksShort, zhShell.shell.nav.kbShort, enShell.shell.nav.tasksShort, enShell.shell.nav.kbShort, enShell.shell.nav.more, enShell.shell.nav.settings]) {
      expect(label.length, label).toBeLessThanOrEqual(8);
    }
    for (const [lang, cat] of [["zh-CN", zhShell], ["en", enShell]] as const) {
      for (const key of ["connectors", "scheduled", "tasks", "kb", "instincts", "workflows", "settings", "searchSessions", "delegatedInbox"]) {
        expect(cat.shell.nav[key as keyof typeof cat.shell.nav], `${lang}:${key}`).toBeTruthy();
      }
    }
  });
});
