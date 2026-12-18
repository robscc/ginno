import { describe, expect, it } from "vitest";
import { createKeyFor, forgetCreateKey, takeCreateKey } from "./createKey";

const gen = () => "aaaa-bbbb-cccc-dddd";

describe("createKeyFor（P02-02 创建幂等键）", () => {
  it("首次生成；同目标重试复用同一键（双击/失败重试 → 创建请求幂等）", () => {
    const first = createKeyFor(null, "research", null, gen);
    expect(first.key).toBe("web-aaaa-bbbb-cccc-dddd");
    expect(createKeyFor(first, "research", null, gen)).toBe(first);
    expect(createKeyFor(first, "research", null, gen).key).toBe(first.key);
  });

  it("换了目标人或远端节点才是另一次创建", () => {
    const base = createKeyFor(null, "research", null, gen);
    expect(createKeyFor(base, "writer", null, gen)).not.toBe(base);
    expect(createKeyFor(base, null, "vps", gen)).not.toBe(base);
    expect(createKeyFor(base, undefined, null, gen)).not.toBe(base);
    expect(createKeyFor(base, undefined, null, gen).agentId).toBeNull();
  });

  it("键只含服务端接受的字符且不超过 128", () => {
    const k = createKeyFor(null, "dev", null, () => "安全 key!").key;
    expect(k).toMatch(/^[A-Za-z0-9_-]*$/);
    expect(k.length).toBeLessThanOrEqual(128);
  });
});

describe("takeCreateKey（首页懒创建的模块级记忆）", () => {
  it("重试（组件重挂载后再次调用）拿到同一键；成功作废后才是新键", () => {
    forgetCreateKey();
    const k1 = takeCreateKey("dev", null).key;
    expect(takeCreateKey("dev", null).key).toBe(k1);
    forgetCreateKey();
    expect(takeCreateKey("dev", null).key).not.toBe(k1);
  });

  it("首次角色列表未加载（null → 服务端默认人），重试解析出默认人：仍复用同键与原下发方式", () => {
    forgetCreateKey();
    const k1 = takeCreateKey(null, null, "dev").key;
    const memo = takeCreateKey("dev", null, "dev");
    expect(memo.key).toBe(k1);
    expect(memo.agentId).toBeNull();
    // 解析出的不是默认人 = 用户换了目标 → 另一次创建
    expect(takeCreateKey("writer", null, "dev").key).not.toBe(k1);
  });
});
