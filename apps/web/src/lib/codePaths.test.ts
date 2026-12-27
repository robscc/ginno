import { describe, expect, it } from "vitest";
import {
  folderToMountFor,
  markdownLinkBase,
  parseMarkdownFileTarget,
  resolveRelativeFilePath,
} from "./codePaths";

describe("folderToMountFor（design §3.2：根外文件的「加为工作区」目标目录）", () => {
  it("提供文件所在目录", () => {
    expect(folderToMountFor("/Volumes/ext2/evidence/run.log")).toBe("/Volumes/ext2/evidence");
    expect(folderToMountFor("/Users/x/proj/a/b.py")).toBe("/Users/x/proj/a");
  });

  it("过宽的目录不给一键挂载", () => {
    for (const file of [
      "/a.log",
      "/Users/x",
      "/tmp/a.log",
      "/private/tmp/a.log",
      "/var/a.log",
      "/private/var/a.log",
      "/Volumes/x",
      "/Users/Shared/x",
    ]) {
      expect(folderToMountFor(file)).toBeNull();
    }
  });

  it("相对路径与目录路径不提供", () => {
    expect(folderToMountFor("relative/a.py")).toBeNull();
    expect(folderToMountFor("/Users/x/proj/")).toBeNull();
  });
});

describe("parseMarkdownFileTarget（聊天里的本地文件引用）", () => {
  it("绝对路径、行号、file:// 与工作区相对路径都认", () => {
    expect(parseMarkdownFileTarget("/Users/x/proj/a.py")).toEqual({ path: "/Users/x/proj/a.py" });
    expect(parseMarkdownFileTarget("/Users/x/proj/a.py:12")).toEqual({
      path: "/Users/x/proj/a.py",
      line: 12,
    });
    expect(parseMarkdownFileTarget("/Users/x/proj/a.py#L9")).toEqual({
      path: "/Users/x/proj/a.py",
      line: 9,
    });
    expect(parseMarkdownFileTarget("file:///Users/x/proj/a.py")).toEqual({
      path: "/Users/x/proj/a.py",
    });
    expect(parseMarkdownFileTarget("integrations/mcp/launchboard/README.md")).toEqual({
      path: "integrations/mcp/launchboard/README.md",
      relative: true,
    });
    expect(parseMarkdownFileTarget("./docs/x.md:3")).toEqual({
      path: "./docs/x.md",
      line: 3,
      relative: true,
    });
  });

  it("中文/空格百分号编码与文档锚点都能解", () => {
    expect(parseMarkdownFileTarget("docs/%E6%8E%A8%E5%B9%BF/%E7%9C%8B%E6%9D%BF.md")).toEqual({
      path: "docs/推广/看板.md",
      relative: true,
    });
    expect(parseMarkdownFileTarget("docs/user-guide.md#mcp-应用")).toEqual({
      path: "docs/user-guide.md",
      relative: true,
    });
    expect(parseMarkdownFileTarget("/Users/x/My Docs/看板.md")).toEqual({
      path: "/Users/x/My Docs/看板.md",
    });
  });

  it("外部/危险链接与纯锚点不当作文件", () => {
    for (const href of [
      "https://example.com/a.md",
      "http://127.0.0.1:8787/api/health",
      "//cdn.example.com/x.js",
      "mailto:a@b.c",
      "javascript:alert(1)",
      "data:text/plain,hi",
      "#section",
      "#wl:某个条目",
      "/api/sessions",
      "/_next/static/x.js",
      "",
      undefined,
    ]) {
      expect(parseMarkdownFileTarget(href), String(href)).toBeNull();
    }
  });
});

describe("resolveRelativeFilePath（相对引用落到主挂载目录/会话工作区）", () => {
  it("拼接并归一 . 与 ..", () => {
    expect(resolveRelativeFilePath("/Users/x/proj", "docs/a.md")).toBe("/Users/x/proj/docs/a.md");
    expect(resolveRelativeFilePath("/Users/x/proj", "./docs/./a.md")).toBe("/Users/x/proj/docs/a.md");
    expect(resolveRelativeFilePath("/Users/x/proj/sub", "../README.md")).toBe("/Users/x/proj/README.md");
    expect(resolveRelativeFilePath("/Users/x/proj/", "a.md")).toBe("/Users/x/proj/a.md");
  });

  it("越出根的 .. 或非绝对基目录返回 null", () => {
    expect(resolveRelativeFilePath("/Users", "../../etc/passwd")).toBeNull();
    expect(resolveRelativeFilePath("relative/base", "a.md")).toBeNull();
  });

  it("基目录取 primary 挂载，退回 session 工作区", () => {
    const roots = [
      { id: "b", name: "b", path: "/Users/x/proj", access: "rw" as const, missing: false, is_repo: true, branch: null },
      { id: "session", name: "Session workspace", path: "/Users/x/.ginno/ws", access: "rw" as const, missing: false, is_repo: false, branch: null },
    ];
    expect(markdownLinkBase(roots, "b")).toBe("/Users/x/proj");
    expect(markdownLinkBase(roots, "missing-id")).toBe("/Users/x/.ginno/ws");
    expect(markdownLinkBase(roots, null)).toBe("/Users/x/.ginno/ws");
  });
});
