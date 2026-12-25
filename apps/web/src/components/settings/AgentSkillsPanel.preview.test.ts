import { describe, expect, it } from "vitest";
import type { AgentSkillItem, AgentSkillsView, SkillPolicy, SkillRef } from "@/lib/api/agentSkills";
import { previewSkills } from "./AgentSkillsPanel.preview";

const globalRef: SkillRef = { name: "echo", scope: "global", source_id: "" };
const projectRef: SkillRef = { ...globalRef, scope: "project", source_id: "demo" };
const inherit: SkillPolicy = { mode: "inherit", refs: [], deny: [] };
const row: AgentSkillItem = {
  ...globalRef, status: "shadowed", reason: "shadowed", version: "2", description: "", trigger: "",
  tools: [], sticky: false, digest: "", builtin: false, selected: false, user_invocable: true,
  model_invocable: true, gaps: [],
};
const view: AgentSkillsView = {
  agent: { id: "demo", name: "demo", revision: 0, tools_allow: [] }, policy: inherit,
  exclusive: [], exclusive_dir: "", stale_refs: [],
  loaded: { visible: ["echo", "core"], optional: ["echo"], exempt: ["core"], hidden: { browser: "platform_disabled" } },
  items: [row, { ...row, ...projectRef, status: "visible", reason: null },
    { ...row, name: "core", scope: "builtin", status: "exempt", reason: null },
    { ...row, name: "browser", scope: "builtin", status: "hidden", reason: "platform_disabled" }],
};
const selected = (...refs: SkillRef[]) => previewSkills(view, { ...inherit, mode: "selected", refs });

describe("技能策略草稿预览", () => {
  it("改选同名来源并切回继承，按名称计数，保留平台限制与豁免", () => {
    const result = selected(globalRef, { scope: "builtin", source_id: "", name: "browser" });
    expect(result.items.map(i => i.status)).toEqual(["visible", "shadowed", "exempt", "hidden"]);
    expect(result.items[3].reason).toBe("platform_disabled");
    expect(result).toMatchObject({ visibleCount: 2, hiddenCount: 1 });
    const restored = previewSkills({ ...view, items: result.items }, inherit);
    expect(restored.items.map(i => i.status)).toEqual(["shadowed", "visible", "exempt", "hidden"]);
  });
  it("关闭、拒绝、取消勾选和多重绑定各有独立原因", () => {
    for (const [result, reason] of [
      [previewSkills(view, { ...inherit, mode: "none" }), "agent_none"],
      [previewSkills(view, { ...inherit, deny: ["echo"] }), "agent_deny"],
      [selected(), "not_selected"], [selected(projectRef, globalRef), "ambiguous"],
    ] as const) {
      expect(result.items.map(i => i.reason)).toEqual([reason, reason, null, "platform_disabled"]);
      expect(result).toMatchObject({ visibleCount: 1, hiddenCount: 2 });
    }
  });
  it("来源失效不回退，重绑或删除后立即清除提示", () => {
    const ref = { ...projectRef, source_id: "gone" };
    expect(selected(ref).items[0].reason).toBe("missing");
    const stale = selected({ ...globalRef, version: "1" });
    expect(stale.items[0].reason).toBe("version");
    expect(stale.stale[0].current).toBe("2");
    for (const refs of [[globalRef], []]) {
      expect(previewSkills({ ...view, stale_refs: stale.stale }, { ...inherit, mode: "selected", refs }).stale).toEqual([]);
    }
  });
});
