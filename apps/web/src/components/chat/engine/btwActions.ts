// engine/btwActions — 侧问的上行动作。侧问走独立 WS 帧（`btw` / `btw.cancel`），
// **不经过 useComposerSend / enqueueSteer**：运行中的普通输入是 steer（注入
// 主回合上下文），侧问必须与之分流，否则会被当成 steering 排进主回合。
// 这里不建消息占位气泡、不动 busyBySessionRef——侧问不是 turn。

import type { EngineCtx } from "./ctx";
import { btwStart } from "@/components/chat/btwStore";

let seq = 0;

export function newBtwId(): string {
  seq = (seq + 1) % 1_000_000;
  return `btw-${Date.now().toString(36)}-${seq.toString(36)}`;
}

/** 发起一个侧问。返回 btw_id（卡片据此关联后续 btw.* 事件）。 */
export function sendBtw(ctx: EngineCtx, sid: string, text: string): string | null {
  const question = text.trim();
  if (!sid || !question) return null;
  const sock = ctx.socketsRef.current[sid];
  if (!sock || sock.readyState !== WebSocket.OPEN) return null;
  const btwId = newBtwId();
  try {
    sock.send(JSON.stringify({ type: "btw", btw_id: btwId, message: question }));
  } catch {
    return null; // socket gone — nothing was sent, the draft stays in the composer
  }
  // 乐观起始：卡片立刻出现，服务端 btw.start（同 id）幂等合并；被拒绝时
  // btw.end{rejected} 撤掉它并给出原因。
  btwStart(sid, { btw_id: btwId, question });
  return btwId;
}

/** 取消进行中的侧问（只取消侧问，绝不触碰主回合的 stop）。幂等。 */
export function cancelBtw(ctx: EngineCtx, sid: string, btwId: string) {
  const sock = ctx.socketsRef.current[sid];
  if (!sock) return;
  try {
    sock.send(JSON.stringify({ type: "btw.cancel", btw_id: btwId }));
  } catch {
    /* socket gone — the card ends via the server's own lifecycle */
  }
}
