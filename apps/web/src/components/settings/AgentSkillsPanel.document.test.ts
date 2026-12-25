import { expect, it } from "vitest";
import { restoreNewlines } from "./AgentSkillsPanel.document";

it.each(["\n", "\r\n"])("保留原始 YAML、换行和末尾空白 %j", eol => {
  const raw = ["---", "# comments", "metadata: {key: value}", "---", "", "draft  "].join(eol);
  const value = raw.replaceAll("\r\n", "\n");
  expect(restoreNewlines(raw, value)).toBe(raw);
  expect(restoreNewlines(raw, value + "\nnext")).toBe(raw + eol + "next");
});

it("混合换行修改正文时保留 frontmatter 行尾", () => {
  const raw = "---\r\nname: mine\n---\r\nold\n";
  expect(restoreNewlines(raw, "---\nname: mine\n---\nnew\n")).toBe(raw.replace("old", "new"));
});
