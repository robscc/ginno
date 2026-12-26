import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const src = (path: string) => readFileSync(fileURLToPath(new URL(path, import.meta.url)), "utf8");
describe("PERF-10B 可见性接线", () => {
  it("AppShell 保留挂载，RightPanel 合并面板可见与 document.hidden 并通过 context 下发", () => {
    const shell = src("../shell/AppShell.tsx");
    expect(shell).toContain("visible={showRight && onWorkspace}");
    const panel = src("./RightPanel.tsx");
    expect(panel).toContain("const panelVisible = visible && pageVisible");
    expect(panel).toContain("const runningVisible = panelVisible && tab === \"running\"");
    expect(panel).toContain("<PanelVisible.Provider value={panelVisible}>");
    expect(panel).toContain("runningVisible ? TASKS_COUNTS_OPEN_PANEL_POLL_MS");
    expect(panel).toContain("if (runningVisible) void refreshTasksCounts()");
  });
  it("面板详情、计数、抽屉与工作流计时均受可见性控制；后台全局慢轮询保留", () => {
    expect(src("./WorkflowPanel.tsx")).toContain("usePanelPoll(visible, active, g.reloadWorkflowRuns)");
    expect(src("./WorkflowPanel.tsx")).toContain("tickEnabled={visible}");
    expect(src("./SynthesisPanel.tsx")).toContain("usePanelPoll(useContext(PanelVisible), active, reload)");
    expect(src("./SynthesisCaseDrawer.tsx")).toContain("if (!visible) return;");
    expect(src("./TasksOverviewPanel.tsx")).toContain("if (visible) return subscribeTasksOverview(setSnap)");
    expect(src("./TasksOverviewPanel.tsx")).toContain("undoRemaining > 0");
  });
});
