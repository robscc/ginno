// 17-btw — 运行中侧问事件（docs/design/side-question-design.md §5）。
// btw.* 不碰消息 store / busy / live / steer 队列：全部落 btwStore（按会话
// 的独立卡片状态），所以侧问既不会渲染进主对话气泡，也不会影响 running
// 判定或 steering 队列。归属守卫同 15-mods：frame_session 已在 onmessage
// 统一校验过，这里的 sid 即归属会话。

import type { EngineCtx } from "../ctx";
import type { EventHandler } from "./types";
import { btwDelta, btwEnd, btwStart, btwTool } from "@/components/chat/btwStore";

/** btw.* 帧的宽松形状（字段在 store 内逐个窄化）。 */
type BtwFrame = Record<string, unknown>;

export const onStart: EventHandler = (ctx, sid, ev) => {
  btwStart(sid, ev as BtwFrame);
};

export const onDelta: EventHandler = (ctx, sid, ev) => {
  btwDelta(sid, ev as BtwFrame);
};

export const onTool: EventHandler = (ctx, sid, ev) => {
  btwTool(sid, ev as BtwFrame);
};

export const onEnd: EventHandler = (ctx, sid, ev) => {
  const result = btwEnd(sid, ev as BtwFrame);
  if (result !== "rejected") return;
  // 被拒绝的侧问（主回合已结束 / 已有侧问在跑 / 会话类型不支持）：没有
  // 卡片可承载原因，用输入框上方的提示条说明——与「被拦截的发送」同一出口，
  // 避免用户以为发了没反应。
  const text = ctx.i18nRef.current.evText(ev, String(ev.message ?? ""));
  if (text) ctx.setComposerHint(text);
};
