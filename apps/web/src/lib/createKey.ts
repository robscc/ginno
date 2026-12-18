// 首页懒建会话的创建幂等键（agent 方案 v1.3 P02-02「双击与首条重试」）。
//
// 首条消息的创建请求可能「服务端已建、响应没回来」（超时 / 断线）。重试时带
// 同一个键，服务端按键返回同一个会话，而不是再建一个——保证「创建请求 1 次、
// 复用同一 sid」。键按**目标身份**记忆：同一目标的重试复用，换了目标（换了人
// 或远端节点）才是另一次创建，换新键。

export interface CreateKeyMemo {
  key: string;
  agentId: string | null;
  peer: string | null;
}

function freshKey(gen: () => string): string {
  // 服务端只接受 [A-Za-z0-9_-]、≤128 字符；uuid 去连字符后 32 位十六进制。
  const raw = gen().replace(/[^A-Za-z0-9_-]/g, "");
  return `web-${raw}`.slice(0, 128);
}

/** 返回本次创建应使用的键：目标与上次相同 → 复用；否则生成新键。 */
export function createKeyFor(
  memo: CreateKeyMemo | null,
  agentId: string | null | undefined,
  peer: string | null,
  gen: () => string = () => crypto.randomUUID(),
): CreateKeyMemo {
  const aid = agentId ?? null;
  if (memo && memo.agentId === aid && memo.peer === peer) return memo;
  return { key: freshKey(gen), agentId: aid, peer };
}

// 模块级记忆（页面生命周期内）：首页 composer 在创建失败后可能被重挂载（会话
// 列表刷新 / 路由切换），组件内的 ref 会丢——键必须活得比一次挂载长，重试才
// 能复用。成功创建或换了目标才替换。
let lastMemo: CreateKeyMemo | null = null;

/** 首页懒创建专用：按目标取键（同目标复用上次的键）。
 *
 *  目标相同与否按「用户意图」判断：首次发送时角色列表可能还没加载完
 *  （agentId = null，服务端按默认人落定），重试时列表已到、解析出默认人——
 *  这仍是同一次创建，必须复用上次的键与当时的下发方式，否则服务端会再建一个。 */
export function takeCreateKey(
  agentId: string | null | undefined,
  peer: string | null,
  defaultAgentId: string | null = null,
): CreateKeyMemo {
  if (lastMemo && lastMemo.peer === peer && !lastMemo.agentId && agentId && agentId === defaultAgentId) {
    return lastMemo;
  }
  lastMemo = createKeyFor(lastMemo, agentId, peer);
  return lastMemo;
}

/** 创建成功后作废：下一条首条消息是另一次创建。测试亦用其复位。 */
export function forgetCreateKey(): void {
  lastMemo = null;
}
