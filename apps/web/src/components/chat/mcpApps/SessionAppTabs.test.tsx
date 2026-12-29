import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import { SessionAppLauncher, SessionAppTabs } from "./SessionAppTabs";
import { EMPTY, selectTab, type Workspace } from "./workspace";

let current: { sessionId: string | null; workspace: Workspace };
vi.mock("next-intl", () => ({ useTranslations: () => (key: string) => key }));
vi.mock("./McpAppPreviewContext", () => ({ useMcpAppPreview: () => current }));
vi.mock("./useMcpToolsWithUi", () => ({ useMcpToolsWithUi: () => ({}) }));
vi.mock("@/lib/api/mcpApps", () => ({}));
vi.mock("@/lib/api/workspace", () => ({}));

const render = (compact = false) => renderToStaticMarkup(<>
  <SessionAppLauncher compact={compact} /><SessionAppTabs />
</>);

describe("session app entry", () => {
  it("shows a single launcher without an empty strip and keeps its name when compact", () => {
    current = { sessionId: "demo", workspace: EMPTY };
    expect(render()).not.toContain("<nav");
    expect(render()).toContain("<span>add</span>");
    expect(render(true)).toContain('aria-label="add"');
    expect(render(true)).not.toContain("<span>add</span>");
  });

  it("keeps the strip and only one add action while reading chat beside a tab", () => {
    const app = { server: "demo", tool: "mcp_demo_show", resourceUri: "ui://demo/main" };
    const workspace = selectTab(EMPTY, { target: { app, sessionId: "demo" } });
    current = { sessionId: "demo", workspace: { ...workspace, selected: null } };
    const html = render();
    expect(html).toContain('<nav aria-label="tabs"');
    expect(html.match(/aria-label="add"/g)).toHaveLength(1);
    expect(html).toContain('aria-label="pin ');
    expect(html).toContain('aria-label="closeTab ');
  });

  it("keeps ineligible sessions free of launchers", () => {
    current = { sessionId: null, workspace: EMPTY };
    expect(render()).toBe("");
  });
});
