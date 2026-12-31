/* useComposerSend 远端执行方分流（remote-session-design.md R3）的源码断言
 * 测试——node 无 DOM，照 ConnectorDetail.test.tsx 范式。钉住三条契约：
 * ① 首页选 peer → createSession 带 remote_peer 且本地 agent_id 不下发；
 * ② 本地 agent 懒创建行为逐字不变；③ peer 前缀串绝不漏进会话内发送路径。
 */
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const SRC = readFileSync(
  fileURLToPath(new URL("./useComposerSend.ts", import.meta.url)),
  "utf8",
);

describe("createAndSend：peer 选择 → remote_peer 建会话", () => {
  it("target 经 parsePeerTarget 分流", () => {
    expect(SRC).toContain('import { parsePeerTarget } from "./peerTarget"');
    expect(SRC).toMatch(/const peerSlug = parsePeerTarget\(target\)/);
  });

  it("选了 peer：agentId=null，remote_peer=slug 随 newSession 下发", () => {
    expect(SRC).toMatch(/const agentId = peerSlug\s*\n?\s*\? null/);
    expect(SRC).toMatch(/remote_peer: peerSlug \?\? undefined/);
  });

  it("未选 peer：目标走 P02 优先级（显式 > 入口草稿人 > 用户默认 > 首个）", () => {
    expect(SRC).toMatch(/resolveDraftAgentId\(\{ target, draftAgentId: g\.draftAgentId, agents: g\.agents \}\)/);
    expect(SRC).toMatch(/g\.newSession\(memo\.agentId \?\? undefined, \{/);
    expect(SRC).toContain("...(homeModel ?? {})");
    // 不再以 agents[0] 兜底（排序首位不再隐含默认）
    expect(SRC).not.toContain("g.agents[0]?.id");
  });
});

describe("send()：个人会话身份固定（agent 方案 P03-01/03）", () => {
  it("localTarget 消毒：peer 前缀按未暂选处理", () => {
    expect(SRC).toMatch(/const localTarget = parsePeerTarget\(target\) \? null : target/);
  });

  it("会话内三处 agentId 只认绑定身份，没有默认人兜底、没有换绑 PATCH", () => {
    expect(SRC).not.toContain("setSessionAgent");
    const uses = [...SRC.matchAll(/localTarget \?\? session\.agent_id \?\? null/g)];
    expect(uses.length).toBe(2); // parked / steer
    expect(SRC).toMatch(/const agentId = session\.remote_peer \? null : \(session\.agent_id \?\? null\)/);
    expect(SRC).not.toContain("g.agents[0]?.id");
  });
});
describe("createAndSend：P02-02 双击与首条重试", () => {
  it("创建请求带幂等键：按草稿复用（模块级记忆，组件重挂载不丢）、成功作废、创建中状态可见", () => {
    expect(SRC).toContain('import { createKeyConflict, forgetCreateKey, takeCreateKey } from "@/lib/createKey"');
    // 键按草稿指纹记：槽 / 目标 / 创建载荷 / 正文与附件都参与，正文只进本地指纹
    expect(SRC).toMatch(/const memo = takeCreateKey\(draft\)/);
    expect(SRC).toMatch(/slot: g\.draftAgentId \? draftSlotOf\(g\.draftAgentId\) : HOME_SLOT/);
    expect(SRC).toMatch(/defaultAgentId: resolveDraftAgentId\(\{ target: null, draftAgentId: null, agents: g\.agents \}\)/);
    expect(SRC).toMatch(/text: payload\.text,/);
    // 创建载荷只算一次：newSession 下发的与参与指纹的是同一份 → 重试原样重放
    expect(SRC).toContain("create_key: memo.key,\n        ...createOpts,");
    expect(SRC).toMatch(/request: createOpts,/);
    // 重试按记忆里的目标下发（首次未加载角色列表 = null → 服务端默认人），不另起目标
    expect(SRC).toContain("g.newSession(memo.agentId ?? undefined, {");
    // 创建成功才作废：失败重试沿用同一键 → 服务端返回同一 sid
    expect(SRC).toContain("forgetCreateKey(draft);");
    expect(SRC.indexOf("const memo = takeCreateKey(") < SRC.indexOf("forgetCreateKey(draft);")).toBe(true);
    // 服务端 409（同键不同创建意图）：作废这份草稿的键，下次重试另起创建
    expect(SRC).toMatch(/if \(createKeyConflict\(\)\) forgetCreateKey\(draft\);/);
    expect(SRC).not.toContain("createKeyRef");
    // ref 只挡重复提交，不触发渲染；另给 Composer 一个可见的 creating 状态
    expect(SRC).toContain("if (homeCreatingRef.current) return;");
    expect(SRC).toMatch(/return \{ send, historyFor, inputHistoryRef, creating, runRecapStep \};/);
  });
});
