/* P01-03 / P01-04 源码契约（node 无 DOM）：钉住 ⌘K 跨空间搜索与通知去重的接线。 */
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const MODAL = readFileSync(fileURLToPath(new URL("./SessionSearchModal.tsx", import.meta.url)), "utf8");
const SHELL = readFileSync(fileURLToPath(new URL("./AppShell.tsx", import.meta.url)), "utf8");
const SHARED = readFileSync(fileURLToPath(new URL("./searchShared.tsx", import.meta.url)), "utf8");

describe("⌘K 跨空间搜索（P01-03）", () => {
  it("默认个人范围，范围需显式切换；可见性走 scopeHiddenIds", () => {
    expect(MODAL).toContain('useState<SearchScope>(memory?.scope ?? "personal")');
    expect(MODAL).toContain("scopeHiddenIds(g.sessions, scope)");
    expect(MODAL).not.toContain("hiddenSessionIds(");
    expect(MODAL).toContain('role="radiogroup"');
    expect(MODAL).toContain("data-search-scope={key}");
  });

  it("同名结果按来源分组，逐行带空间、角色/远端节点与短 ID，标题全文可达", () => {
    expect(MODAL).toContain("partitionBySource(flat)");
    expect(MODAL).toContain('tr(`search.spaces.${src.space}`)');
    expect(MODAL).toContain("shortSessionId(session.id)");
    expect(SHARED).toContain("title={title}");
    expect(SHARED).toContain("data-session-id={session.id}");
  });

  it("团队结果跳到团队原话题（一次性意图 + /team），其余走 onOpen", () => {
    expect(MODAL).toContain('router.push("/team")');
    expect(MODAL).toContain("...(member ? {} : { view: \"main\" as const })");
    expect(MODAL).toContain("onOpen(sid, messageId)");
  });

  it("返回后再打开：恢复关键词/范围并把焦点落回原结果（只在内存，不新增存储键）", () => {
    expect(SHELL).toContain("searchMemoryRef");
    expect(SHELL).toContain("memory={searchMemoryRef.current}");
    expect(MODAL).toContain('document.querySelector(\'[data-search-hit="true"]\')');
    expect(MODAL).toMatch(/el\.focus\(\)/);
    expect(SHELL).not.toMatch(/localStorage\.setItem\([^)]*search/);
  });
});
