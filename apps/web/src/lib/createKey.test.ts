import { describe, expect, it } from "vitest";
import {
  createKeyConflict,
  createKeyFor,
  fingerprintOf,
  forgetCreateKey,
  noteCreateKeyConflict,
  takeCreateKey,
  type DraftFingerprint,
} from "./createKey";

const gen = () => "aaaa-bbbb-cccc-dddd";

const draft = (over: Partial<DraftFingerprint> = {}): DraftFingerprint => ({
  slot: "__home__",
  agentId: "dev",
  peer: null,
  defaultAgentId: "dev",
  request: {},
  text: "第一稿",
  files: [],
  ...over,
});

describe("createKeyFor（P02-02 创建幂等键）", () => {
  it("首次生成；同目标重试复用同一键", () => {
    const first = createKeyFor(null, "research", null, gen);
    expect(first.key).toBe("web-aaaa-bbbb-cccc-dddd");
    expect(createKeyFor(first, "research", null, gen)).toBe(first);
  });

  it("换了目标人或远端节点才是另一次创建", () => {
    const base = createKeyFor(null, "research", null, gen);
    expect(createKeyFor(base, "writer", null, gen)).not.toBe(base);
    expect(createKeyFor(base, null, "vps", gen)).not.toBe(base);
  });

  it("键只含服务端接受的字符且不超过 128", () => {
    const k = createKeyFor(null, "dev", null, () => "安全 key!").key;
    expect(k).toMatch(/^[A-Za-z0-9_-]*$/);
    expect(k.length).toBeLessThanOrEqual(128);
  });
});

describe("takeCreateKey（按草稿记的模块级记忆）", () => {
  it("同一份草稿重试（组件重挂载后再次调用）拿到同一键与首次下发方式；成功作废后才是新键", () => {
    forgetCreateKey();
    const k1 = takeCreateKey(draft()).key;
    expect(takeCreateKey(draft()).key).toBe(k1);
    forgetCreateKey(draft());
    expect(takeCreateKey(draft()).key).not.toBe(k1);
  });

  it("首次角色列表未加载（null → 服务端默认人），重试解析出默认人：仍复用同键与原下发方式", () => {
    forgetCreateKey();
    const k1 = takeCreateKey(draft({ agentId: null })).key;
    const memo = takeCreateKey(draft({ agentId: "dev", defaultAgentId: "dev" }));
    expect(memo.key).toBe(k1);
    expect(memo.agentId).toBeNull();
    // 解析出的不是默认人 = 用户换了目标 → 另一份草稿
    expect(takeCreateKey(draft({ agentId: "writer", defaultAgentId: "dev" })).key).not.toBe(k1);
  });

  it("同角色下另一份草稿（正文 / 附件 / 挂载 / 草稿槽任一不同）换新键，不会被发进旧会话", () => {
    forgetCreateKey();
    const base = takeCreateKey(draft()).key;
    expect(takeCreateKey(draft({ text: "另一份草稿" })).key).not.toBe(base);
    expect(takeCreateKey(draft({ files: ["file:a.pdf"] })).key).not.toBe(base);
    expect(takeCreateKey(draft({ request: { context_folders: ["f1"] } })).key).not.toBe(base);
    expect(takeCreateKey(draft({ slot: "draft:writer" })).key).not.toBe(base);
    // 原草稿仍在：两份草稿各记各的键，互不顶替
    expect(takeCreateKey(draft()).key).toBe(base);
    // 只作废其中一份，另一份不受影响
    forgetCreateKey(draft({ text: "另一份草稿" }));
    expect(takeCreateKey(draft()).key).toBe(base);
    expect(takeCreateKey(draft({ text: "另一份草稿" })).key).not.toBe(base);
  });

  it("创建载荷的指纹与键序、undefined 无关：同一意图的不同写法复用同键", () => {
    forgetCreateKey();
    const a = takeCreateKey(draft({ request: { model: "m2", provider: "p", context_folders: undefined } })).key;
    const b = takeCreateKey(draft({ request: { provider: "p", model: "m2" } })).key;
    expect(b).toBe(a);
    expect(fingerprintOf(draft({ files: ["b", "a"] }))).toBe(fingerprintOf(draft({ files: ["a", "b"] })));
    expect(fingerprintOf(draft({ files: ["a", "a"] }))).not.toBe(fingerprintOf(draft({ files: ["a"] })));
  });
});

describe("createKeyConflict（服务端 409 create_key_conflict 的一次性信号）", () => {
  it("默认 false；标记后读一次即清", () => {
    expect(createKeyConflict()).toBe(false);
    noteCreateKeyConflict();
    expect(createKeyConflict()).toBe(true);
    expect(createKeyConflict()).toBe(false);
  });
});
