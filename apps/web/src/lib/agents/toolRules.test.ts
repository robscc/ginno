import { expect, it } from "vitest";
import { addToolRules, matchingRule, toolMatches } from "./toolRules";

it("uses the runtime's unrestricted empty list and explicit wildcard semantics", () => {
  expect(matchingRule("read_file", [])).toBe("*");
  expect(matchingRule("read_file", ["*"])).toBe("*");
  expect(matchingRule("read_file", ["mcp_*", "read_*"])).toBe("read_*");
  expect(matchingRule("bash", ["read_*"])).toBeUndefined();
});

it("narrows a lone wildcard, splits pasted rules, and removes duplicates", () => {
  expect(addToolRules(["*"], " read_file，grep_*\nread_file, mcp_* ")).toEqual(["read_file", "grep_*", "mcp_*"]);
  expect(addToolRules(["read_file"], " , ")).toEqual(["read_file"]);
  expect(addToolRules(["read_file"], "*")).toEqual(["*"]);
});

it("matches whole names, repeated stars, character classes and literal punctuation", () => {
  expect(toolMatches("mcp_docs_read", "mcp_*_*ad")).toBe(true);
  expect(toolMatches("mcp_docs_read_more", "mcp_*_read")).toBe(false);
  expect(toolMatches("a5", "?[0-9]")).toBe(true);
  expect(toolMatches("ab", "?[!a-z]")).toBe(false);
  expect(toolMatches("read_file", "read.file")).toBe(false);
  expect(toolMatches("read[", "read[")).toBe(true);
  expect(toolMatches("abc", "*abc*abc")).toBe(false);
});
