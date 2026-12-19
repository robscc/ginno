/**
 * McpServerCard ⋮ 菜单语义（静态渲染契约）。
 *
 * 此前触发钮 aria-label 直接用服务器名（读屏听到两个同名按钮），无 haspopup /
 * expanded。钉住：可读名称 menuMore、aria-haspopup=menu、aria-expanded，
 * 以及卡片不再写死 py-3 而走 --ui-panel-pad。焦点进出与 Esc 由 e2e 实测。
 */
import { describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";

vi.mock("next-intl", () => ({ useTranslations: () => (k: string) => k }));
vi.mock("@/components/ui/Toggle", () => ({ Toggle: () => null }));
import { McpServerCard } from "./McpServerCard";

const s = { name: "fs", connected: false, tools: 0, enabled: true, error: "" } as never;
const entry = { transport: "stdio", command: "npx", args: [], env: {} } as never;

describe("McpServerCard 菜单触发钮", () => {
  it("带可读名称与 menu 语义", () => {
    const html = renderToStaticMarkup(
      <McpServerCard s={s} entry={entry} switchOn={true} switchPending={false} restarting={false}
        onOpen={() => {}} onAction={() => {}} onToggle={() => {}} onOAuthAuthorize={async () => ({ ok: true })} onOAuthComplete={async () => ({ ok: true })} onOAuthReset={async () => ({ ok: true })} />,
    );
    const btn = html.match(/<button[^>]*data-mcp-menu="fs"[^>]*>/)?.[0] ?? "";
    expect(btn).toContain('aria-haspopup="menu"');
    expect(btn).toContain('aria-expanded="false"');
    expect(btn).toContain("aria-label=\"menuMore\"");
    expect(html).toContain("var(--ui-panel-pad)");
  });
});
