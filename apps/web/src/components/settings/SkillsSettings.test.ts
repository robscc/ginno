import { describe, expect, it, vi } from "vitest";
import { skillImportContext } from "./SkillsSettings";

vi.mock("@/lib/store", () => ({}));
vi.mock("@/lib/runtime", () => ({}));

const roles = [
  { id: "dev", name: "Developer" },
  { id: "research", name: "Research" },
  { id: "old", name: "Old", archived_at: "2026-01-01" },
  { id: "hidden", name: "Hidden", archived: true },
];
const sessions = [
  { id: "one", agent_id: "research" },
  { id: "two", agent_id: "research" },
  { id: "remote", agent_id: "dev", remote_peer: "elsewhere" },
  { id: "archived", agent_id: "old" },
  { id: "unknown", agent_id: null },
];

describe("skillImportContext", () => {
  it("会话绑定优先于草稿，切换同角色的会话也需要重选", () => {
    const first = skillImportContext(roles, sessions, "one", "dev");
    expect(first.current).toEqual(roles[1]);
    expect(first.key).not.toBe(skillImportContext(roles, sessions, "two", "dev").key);
    expect(first.key).not.toBe(skillImportContext(roles, [{ id: "one", agent_id: "dev" }], "one", null).key);
  });

  it.each(["missing", "remote", "archived", "unknown"])("%s 会话不沿用草稿或首个角色", (id) => {
    const context = skillImportContext(roles, sessions, id, "dev");
    expect(context.current).toBeUndefined();
    expect(context.available).toEqual(roles.slice(0, 2));
  });

  it("无会话只接受明确的可用草稿角色", () => {
    expect(skillImportContext(roles, [], null, "research").current).toEqual(roles[1]);
    expect(skillImportContext(roles, [], null, null).current).toBeUndefined();
    expect(skillImportContext(roles.slice(2), [], null, "old").available).toEqual([]);
  });
});
