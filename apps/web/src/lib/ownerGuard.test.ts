import { describe, expect, it } from "vitest";
import { OwnerGuard } from "./ownerGuard";

/**
 * P12：切换管理对象时异步回包不得串人（规则列表、策略保存回包）。
 *
 * 复现顺序（纯逻辑版）：对 A 发请求 → 切到 B → A 的回包到达。守卫必须判定
 * A 的回包已过期，B 的回包有效；没有管理对象时任何回包都不写状态。
 */
describe("OwnerGuard（管理对象作用域）", () => {
  it("未切换：发起时的对象 = 当前对象 → 回包有效", () => {
    const g = new OwnerGuard();
    g.bind("dev");
    const live = g.scope();
    expect(live()).toBe(true);
    expect(g.current).toBe("dev");
  });

  it("A 在途时切到 B：A 的迟到回包过期，B 的有效", () => {
    const g = new OwnerGuard();
    g.bind("dev");
    const forDev = g.scope();
    g.bind("research");
    const forResearch = g.scope();
    expect(forDev()).toBe(false);
    expect(forResearch()).toBe(true);
  });

  it("保存回包同理：A 的策略保存回包不能写进 B 的界面", () => {
    const g = new OwnerGuard();
    g.bind("dev");
    const savedFor = g.scope();
    g.bind("research");
    let shown = { learn: true };
    if (savedFor()) shown = { learn: false }; // 模拟 setPolicy(saved)
    expect(shown).toEqual({ learn: true });
  });

  it("切走再切回（A→B→A）：A 第一轮的旧回包仍过期（代数不同）", () => {
    const g = new OwnerGuard();
    g.bind("dev");
    const firstRound = g.scope();
    g.bind("research");
    g.bind("dev");
    const secondRound = g.scope();
    expect(firstRound()).toBe(false);
    expect(secondRound()).toBe(true);
  });

  it("同一对象重复绑定不递增代数（渲染期 bind 是幂等的）", () => {
    const g = new OwnerGuard();
    g.bind("dev");
    const live = g.scope();
    g.bind("dev");
    g.bind("dev");
    expect(live()).toBe(true);
  });

  it("没有管理对象（空串）：任何回包都丢弃", () => {
    const g = new OwnerGuard();
    g.bind("");
    expect(g.scope()()).toBe(false);
    const before = g.scope();
    g.bind("dev");
    expect(before()).toBe(false);
    expect(g.scope()()).toBe(true);
  });

  it("undefined/null 当作空，不会误判为有效", () => {
    const g = new OwnerGuard();
    g.bind(undefined as unknown as string);
    expect(g.scope()()).toBe(false);
    g.bind("dev");
    g.bind(null as unknown as string);
    expect(g.current).toBe("");
    expect(g.scope()()).toBe(false);
  });
});
