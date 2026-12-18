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
    expect(SRC).toMatch(/g\.newSession\(agentId \?\? undefined, \{/);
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