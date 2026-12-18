import { describe, expect, it } from "vitest";
import type { AgentConfig } from "../types";
import { identityDraftOf } from "./agentDirectory";
import {
  agentIdError,
  buildSavePayload,
  cloneRequestBody,
  draftPermissions,
  decodeSubBinding,
  dropAgent,
  encodeSubBinding,
  filterAgents,
  identityDirty,
  moveAgent,
  pickDefaultAgent,
  revisionDiff,
  savedToSubDraft,
  subDraftToMap,
} from "./agentDirectory";

const agent = (o: Partial<AgentConfig>): AgentConfig => ({
  id: "a",
  name: "A",
  icon: "terminal",
  color: "blue",
  system_prompt: "",
  provider: "custom",
  model: "",
  tools_allow: ["*"],
  memory_scope: "agent",
  status: "idle",
  ...o,
});

describe("agentIdError", () => {
  it("接受 slug，拒绝空 / 保留字 / 路径", () => {
    expect(agentIdError("qa-helper")).toBeNull();
    expect(agentIdError("")).toBe("empty");
    expect(agentIdError("subagents")).toBe("reserved");
    expect(agentIdError("../etc")).toBe("invalid");
  });
});

describe("pickDefaultAgent / filterAgents", () => {
  it("P04-02 默认与排序解耦：显式 is_default 优先，缺失回退首位", () => {
    const list = [agent({ id: "x" }), agent({ id: "y", is_default: true })];
    expect(pickDefaultAgent(list)?.id).toBe("y");
    expect(pickDefaultAgent([agent({ id: "x" })])?.id).toBe("x");
    expect(pickDefaultAgent([])).toBeNull();
  });
  it("按名称 / id / 职责搜索", () => {
    const list = [agent({ id: "dev", name: "开发", description: "写代码" }), agent({ id: "research", name: "Research" })];
    expect(filterAgents(list, "RESEA").map((a) => a.id)).toEqual(["research"]);
    expect(filterAgents(list, "写代码").map((a) => a.id)).toEqual(["dev"]);
    expect(filterAgents(list, "  ")).toHaveLength(2);
  });
});

describe("排序", () => {
  it("键盘移动与拖拽落点", () => {
    expect(moveAgent(["a", "b", "c"], 0, 2)).toEqual(["b", "c", "a"]);
    expect(moveAgent(["a", "b", "c"], 2, 0)).toEqual(["c", "a", "b"]);
    expect(moveAgent(["a", "b", "c"], 1, 1)).toEqual(["a", "b", "c"]);
    expect(moveAgent(["a"], 0, 5)).toEqual(["a"]);
    expect(dropAgent(["a", "b", "c"], "c", "a")).toEqual(["c", "a", "b"]);
    expect(dropAgent(["a", "b", "c"], "a", null)).toEqual(["a", "b", "c"]);
  });
});

describe("复制", () => {
  it("P04-03 / P14-08 默认不勾选任何权限与绑定，空 id 由服务端生成", () => {
    const body = cloneRequestBody(agent({ id: "src", name: "源" }), { tools: false, connectors: false, subagentModels: false }, "", "");
    expect(body).toEqual({ name: "源 (copy)", copy_tools: false, copy_connectors: false, copy_subagent_models: false });
    const full = cloneRequestBody(agent({ id: "src", name: "源" }), { tools: true, connectors: true, subagentModels: true }, "copy-1", "副本");
    expect(full).toEqual({ new_id: "copy-1", name: "副本", copy_tools: true, copy_connectors: true, copy_subagent_models: true });
  });
});

describe("子智能体草稿 ↔ 覆盖表", () => {
  it("编码往返，供应商默认（空 model）与继承可区分", () => {
    expect(encodeSubBinding({ provider: "p2", model: "" })).toBe(JSON.stringify(["p2", ""]));
    expect(decodeSubBinding(JSON.stringify(["p2", ""]))).toEqual({ provider: "p2", model: "" });
    expect(decodeSubBinding("")).toBeNull();
    expect(decodeSubBinding("not json")).toBeNull();
  });
  it("P14-02 恢复继承只移除目标项，其余保留；未编辑行回落已保存值", () => {
    const saved = { researcher: { provider: "p2", model: "M3" }, reviewer: { provider: "p2", model: "" } };
    const draft = { ...savedToSubDraft(saved, ["researcher", "reviewer", "implementer"]), researcher: "" };
    expect(subDraftToMap(saved, ["researcher", "reviewer", "implementer"], draft)).toEqual({ reviewer: { provider: "p2", model: "" } });
  });
});

describe("buildSavePayload", () => {
  it("类型表未加载（null）时省略 subagent_models，不用空表覆盖（P14-04）", () => {
    const a = agent({ id: "dev", name: "Dev", revision: 7, subagent_models: { researcher: { provider: "p2", model: "M3" } } });
    const identity = { name: "Dev2", description: "d", icon: "terminal", color: "blue", system_prompt: "p", provider: "custom", model: "", thinking_effort: "" };
    const failed = buildSavePayload({ agent: a, identity, tools: ["*"], connectorsDeny: [], subTypes: null, subDraft: {} });
    expect(failed).not.toHaveProperty("subagent_models");
    expect(failed.expected_revision).toBe(7);
    expect(failed.name).toBe("Dev2");
    const ok = buildSavePayload({ agent: a, identity, tools: ["*"], connectorsDeny: [], subTypes: ["researcher"], subDraft: { researcher: "" } });
    expect(ok.subagent_models).toEqual({}); // 显式恢复继承 → 空表是用户意图
  });
  it("identityDirty 检测职责 / 提示词等改动", () => {
    const a = agent({ id: "dev", name: "Dev", description: "x" });
    const d = { ...identityDraftOf(a), description: "y" };
    expect(identityDirty(a, d)).toBe(true);
    expect(identityDirty(a, { ...d, description: "x" })).toBe(false);
  });
  it("revisionDiff 只列不同字段（P14-06 冲突差异可读）", () => {
    const theirs = agent({ id: "dev", name: "窗口甲", system_prompt: "p" });
    const diff = revisionDiff({ name: "窗口乙", system_prompt: "p", expected_revision: 0 }, theirs);
    expect(diff).toEqual([{ field: "name", mine: "窗口乙", theirs: "窗口甲" }]);
  });
});

// P04-04 描述生成草稿：权限以确认为准
describe("draftPermissions", () => {
  const draft = {
    tools_allow: ["read_file", "glob_files"],
    suggested_tools: [
      { tool: "read_file", write: false },
      { tool: "git_push", write: true },
      { tool: "bash", write: true },
    ],
  };
  it("生成后未勾选任何建议 → 只有只读基线（写权限不自动授予）", () => {
    expect(draftPermissions(draft, {})).toEqual(["read_file", "glob_files"]);
  });
  it("取消写权限、只勾只读项 → 写工具不进 tools_allow，重复项去重", () => {
    expect(draftPermissions(draft, { read_file: true, bash: false })).toEqual(["read_file", "glob_files"]);
  });
  it("显式勾选的写权限按确认为准进入", () => {
    expect(draftPermissions(draft, { git_push: true })).toEqual(["read_file", "glob_files", "git_push"]);
  });
});
