// 首页懒建会话的创建幂等键（agent 方案 v1.3 P02-02「双击与首条重试」）。
//
// 首条消息的创建请求可能「服务端已建、响应没回来」（超时 / 断线）。重试时带
// 同一个键，服务端按键返回同一个会话，而不是再建一个——保证「创建请求 1 次、
// 复用同一 sid」。服务端按**规范化创建意图**（项目、角色、远端、挂载、模型…）
// 校验同键是否同一创建，所以客户端的键必须按「草稿」记，而不是按角色记：
//
// - 同一份草稿（同槽、同目标、同创建载荷、同正文与附件）重试 → 复用原键与原
//   请求（首次未加载角色列表时下发的 agent_id 仍按当时的 null 重放）；
// - 同角色下的**另一份草稿**（正文换过 / 挂载换过 / 换了人）→ 另一次创建，换
//   新键——绝不把新草稿发进旧会话，也不会因意图不同被服务端 409。
//
// 正文只参与**本地**指纹，不随创建请求发送。

export interface CreateKeyMemo {
  key: string;
  /** 首次下发的方式：null = 未指定角色（服务端按默认人落定）。重试原样重放。 */
  agentId: string | null;
  peer: string | null;
}

/** 一份草稿的身份：槽 + 目标 + 创建载荷 + 正文/附件（本地指纹用）。 */
export interface DraftFingerprint {
  /** 草稿槽（HOME_SLOT / draft:<agentId>）——不同人名下的草稿互不相干。 */
  slot: string;
  /** 本次解析出的目标角色；null = 未指定 → 服务端默认人。 */
  agentId: string | null | undefined;
  peer: string | null;
  /** 用户默认角色：显式选中默认人 与 未指定 在服务端是同一结果，指纹归一。 */
  defaultAgentId: string | null | undefined;
  /** 随建会话请求下发的其余载荷（挂载、模型、档位…），键序无关。 */
  request: Record<string, unknown>;
  text: string;
  files: string[];
}

function freshKey(gen: () => string): string {
  // 服务端只接受 [A-Za-z0-9_-]、≤128 字符；uuid 去连字符后 32 位十六进制。
  const raw = gen().replace(/[^A-Za-z0-9_-]/g, "");
  return `web-${raw}`.slice(0, 128);
}

function stable(value: unknown): string {
  if (Array.isArray(value)) return `[${value.map(stable).join(",")}]`;
  if (value && typeof value === "object") {
    const o = value as Record<string, unknown>;
    return `{${Object.keys(o).sort().filter((k) => o[k] !== undefined).map((k) => `${k}:${stable(o[k])}`).join(",")}}`;
  }
  return JSON.stringify(value ?? null);
}

/** 两份草稿是否「同一份」：键序无关、undefined 与缺省等价。 */
export function fingerprintOf(fp: DraftFingerprint): string {
  const aid = fp.agentId && fp.agentId === fp.defaultAgentId ? "" : (fp.agentId ?? "");
  return stable([
    fp.slot, aid, fp.peer ?? null, fp.request, fp.text,
    [...fp.files].sort(),
  ]);
}

/** 返回本次创建应使用的键记忆：同一份草稿 → 复用；否则生成新键。 */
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

// 模块级记忆（页面生命周期内），按草稿指纹各记一条：composer 在创建失败后可能
// 被重挂载（会话列表刷新 / 路由切换），组件内的 ref 会丢——键必须活得比一次
// 挂载长，重试才能复用。同一角色的两份草稿各有各的键。创建成功即作废该条。
const memos = new Map<string, CreateKeyMemo>();
const MEMO_LIMIT = 16;

/** 首页懒创建专用：按草稿指纹取键（同一份草稿复用上次的键与首次下发方式）。 */
export function takeCreateKey(fp: DraftFingerprint): CreateKeyMemo {
  const id = fingerprintOf(fp);
  const memo = memos.get(id);
  if (memo) {
    // LRU：最近用到的留到最后
    memos.delete(id);
    memos.set(id, memo);
    return memo;
  }
  const fresh = { key: freshKey(() => crypto.randomUUID()), agentId: fp.agentId ?? null, peer: fp.peer };
  memos.set(id, fresh);
  while (memos.size > MEMO_LIMIT) memos.delete(memos.keys().next().value as string);
  return fresh;
}

/** 创建成功（或该草稿被放弃）后作废其键：下一条首条消息是另一次创建。
 *  不带参数 = 清空全部（测试复位）。 */
export function forgetCreateKey(fp?: DraftFingerprint): void {
  if (!fp) {
    memos.clear();
    return;
  }
  memos.delete(fingerprintOf(fp));
}

// 服务端对最近一次创建请求回了 409 create_key_conflict（同键、不同创建意图）。
// 一次性信号：api 层只认 HTTP，createAndSend 读一次即清——读到就作废这份草稿的
// 键，下次重试换新键另起创建。
let conflictSignalled = false;

export function noteCreateKeyConflict(): void {
  conflictSignalled = true;
}

export function createKeyConflict(): boolean {
  const v = conflictSignalled;
  conflictSignalled = false;
  return v;
}
