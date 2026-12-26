// 运行中侧问——store reducer 与上行动作（side-question-design.md §1/§6）。
// 重点钉住与 steering 的分流：侧问帧走 `btw`，绝不进 steer 队列 / 消息 store。

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  btwActive,
  btwCards,
  btwDelta,
  btwDismiss,
  btwEnd,
  btwStart,
  btwTool,
  BTW_MAX_KEPT,
  resetBtwStore,
} from "@/components/chat/btwStore";
import { cancelBtw, sendBtw } from "./btwActions";
import type { EngineCtx } from "./ctx";

const SID = "s-btw";
const OTHER = "s-other";

function makeCtx(sock: { send: ReturnType<typeof vi.fn>; readyState: number } | undefined) {
  const sendSpy = vi.fn();
  const ctx = {
    socketsRef: { current: sock ? { [SID]: sock } : {} },
    steerQ: { handleEvent: sendSpy, itemsFor: vi.fn(() => []), clear: vi.fn() },
    storeRef: { current: {} as Record<string, unknown[]> },
    liveBySessionRef: { current: {} as Record<string, string | null> },
    busyBySessionRef: { current: {} as Record<string, boolean> },
  } as unknown as EngineCtx;
  return { ctx, steerSpy: sendSpy };
}

const OPEN = 1; // WebSocket.OPEN

// CI 的 Node 没有全局 WebSocket（本地新版 Node 自带）：与 actions.test.ts 同一桩。
beforeEach(() => {
  vi.stubGlobal("WebSocket", { OPEN: 1 });
  resetBtwStore();
});
afterEach(() => resetBtwStore());

describe("btwStore reducer", () => {
  it("start → delta → end：一张卡片走完，答案是增量的拼接", () => {
    btwStart(SID, { btw_id: "b1", question: "为什么慢？" });
    btwDelta(SID, { btw_id: "b1", content: "因为" });
    btwDelta(SID, { btw_id: "b1", content: "在跑测试" });
    expect(btwCards(SID)).toEqual([
      { btwId: "b1", question: "为什么慢？", status: "running", answer: "因为在跑测试", tools: [] },
    ]);
    expect(btwActive(SID)?.btwId).toBe("b1");
    expect(btwEnd(SID, { btw_id: "b1", status: "completed" })).toBe("ended");
    expect(btwCards(SID)[0].status).toBe("completed");
    expect(btwActive(SID)).toBeNull();
  });

  it("同一 btw_id 的 start 幂等（乐观起始 + 服务端回执不产生第二张）", () => {
    btwStart(SID, { btw_id: "b1", question: "q" });
    btwStart(SID, { btw_id: "b1", question: "q", main_turn_id: "t1" });
    expect(btwCards(SID)).toHaveLength(1);
  });

  it("被拒绝的侧问撤掉卡片并回报 rejected（原因供提示条使用）", () => {
    btwStart(SID, { btw_id: "b1", question: "q" });
    expect(btwEnd(SID, { btw_id: "b1", status: "rejected", i18n_key: "stream.btw_busy" })).toBe("rejected");
    expect(btwCards(SID)).toEqual([]);
  });

  it("终态之后的帧一律忽略（迟到的 delta 不改已结束的答案）", () => {
    btwStart(SID, { btw_id: "b1", question: "q" });
    btwEnd(SID, { btw_id: "b1", status: "stopped" });
    btwDelta(SID, { btw_id: "b1", content: "late" });
    expect(btwEnd(SID, { btw_id: "b1", status: "completed" })).toBe("ignored");
    expect(btwEnd(SID, { btw_id: "b1", status: "rejected" })).toBe("ignored");
    expect(btwCards(SID)[0]).toMatchObject({ status: "stopped", answer: "" });
  });

  it("工具行按调用 id 更新，结束后保留在卡片上", () => {
    btwStart(SID, { btw_id: "b1", question: "q" });
    btwTool(SID, { btw_id: "b1", id: "c1", name: "read_file", status: "running" });
    btwTool(SID, { btw_id: "b1", id: "c1", name: "read_file", status: "done" });
    btwTool(SID, { btw_id: "b1", id: "c2", name: "write_file", status: "blocked" });
    expect(btwCards(SID)[0].tools).toEqual([
      { id: "c1", name: "read_file", status: "done" },
      { id: "c2", name: "write_file", status: "blocked" },
    ]);
  });

  it("每会话独立，已结束卡片截断到 BTW_MAX_KEPT", () => {
    for (let i = 0; i < BTW_MAX_KEPT + 3; i++) {
      btwStart(SID, { btw_id: `b${i}`, question: `q${i}` });
      btwEnd(SID, { btw_id: `b${i}`, status: "completed" });
    }
    btwStart(OTHER, { btw_id: "x1", question: "别的会话" });
    expect(btwCards(SID)).toHaveLength(BTW_MAX_KEPT);
    expect(btwCards(SID)[0].btwId).toBe(`b${BTW_MAX_KEPT + 2}`);
    expect(btwCards(OTHER).map((c) => c.btwId)).toEqual(["x1"]);
    btwDismiss(SID, btwCards(SID)[0].btwId);
    expect(btwCards(SID)).toHaveLength(BTW_MAX_KEPT - 1);
    expect(btwCards(OTHER)).toHaveLength(1);
  });
});

describe("sendBtw / cancelBtw", () => {
  it("侧问发独立的 btw 帧：不进 steer 队列、不建消息占位、不动 busy", () => {
    const sock = { send: vi.fn(), readyState: OPEN };
    const { ctx, steerSpy } = makeCtx(sock);
    const id = sendBtw(ctx, SID, "  顺便问一下  ");
    expect(id).toMatch(/^btw-/);
    expect(sock.send).toHaveBeenCalledTimes(1);
    const frame = JSON.parse(sock.send.mock.calls[0][0] as string);
    expect(frame).toEqual({ type: "btw", btw_id: id, message: "顺便问一下" });
    expect(steerSpy).not.toHaveBeenCalled();
    expect(ctx.storeRef.current[SID]).toBeUndefined();
    expect(ctx.liveBySessionRef.current[SID]).toBeUndefined();
    expect(ctx.busyBySessionRef.current[SID]).toBeUndefined();
    // 乐观起始：卡片立刻可见，且标记为进行中（入口据此禁用第二个侧问）
    expect(btwActive(SID)?.btwId).toBe(id);
  });

  it("空文本 / socket 未就绪：不发帧、不起卡", () => {
    const sock = { send: vi.fn(), readyState: OPEN };
    expect(sendBtw(makeCtx(sock).ctx, SID, "   ")).toBeNull();
    expect(sendBtw(makeCtx({ ...sock, readyState: 0 }).ctx, SID, "q")).toBeNull();
    expect(sendBtw(makeCtx(undefined).ctx, SID, "q")).toBeNull();
    expect(sock.send).not.toHaveBeenCalled();
    expect(btwCards(SID)).toEqual([]);
  });

  it("cancel 只发 btw.cancel 帧（不是 stop——不会停掉主回合）", () => {
    const sock = { send: vi.fn(), readyState: OPEN };
    const { ctx, steerSpy } = makeCtx(sock);
    cancelBtw(ctx, SID, "b1");
    expect(JSON.parse(sock.send.mock.calls[0][0] as string)).toEqual({ type: "btw.cancel", btw_id: "b1" });
    expect(steerSpy).not.toHaveBeenCalled();
  });
});
