// actions.retryFromCheckpoint 断线窗兜底（R3 巡检 Q3，2026-11-22）。
// 修复前「删卡」先于 socket 检查：断线窗口内点重试会静默删掉错误卡且
// 什么都不发生；send 抛错同样丢卡。这里直接调纯函数 + 假 ctx 断言：
// 断线保卡+可见提示、60s 内重连自动补发、超时保卡+错误反馈可重试、
// send 抛错保卡、正常路径帧发出后才删卡置忙。

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { pushNotice } = vi.hoisted(() => ({ pushNotice: vi.fn() }));
vi.mock("@/lib/notice", () => ({ pushNotice }));
vi.mock("@/i18n/uiText", () => ({ uiText: (k: string) => k }));
vi.mock("@/lib/runtime", () => ({
  subagentPlanCancelFrame: vi.fn(),
  subagentPlanConfirmFrame: vi.fn(),
}));

import { payloadFromBlocks } from "../streamCore";
import { editResend, retryError, retryFromCheckpoint } from "./actions";
import type { EngineCtx } from "./ctx";
import type { ChatMsg } from "../streamCore";

function mkCard(id = "card1"): ChatMsg {
  return {
    id,
    role: "assistant",
    blocks: [{ kind: "text", text: "boom" }],
    turnId: "t1",
    error: true,
    sendPayload: { text: "hi", images: [], files: [], mentions: [], agentId: null },
  } as unknown as ChatMsg;
}

function mkCtx(card: ChatMsg, sock: unknown = undefined) {
  const ctx = {
    curSessionIdRef: { current: "s1" },
    busyBySessionRef: { current: {} as Record<string, boolean> },
    compactionRef: { current: {} },
    storeRef: { current: { s1: [card] } as Record<string, ChatMsg[]> },
    socketsRef: { current: { s1: sock } as Record<string, WebSocket> },
    syncDisplay: vi.fn(),
  };
  return ctx as unknown as EngineCtx;
}

describe("editResend deferred focus", () => {
  it.each(["selected", "edited", "switched", "unchanged"])("respects a newer composer action: %s", mode => {
    const ctx = mkCtx({ ...mkCard(), role: "user", status: "failed" });
    let next!: () => void;
    vi.stubGlobal("requestAnimationFrame", (fn: () => void) => { next = fn; });
    const el = { value: "hi", focus: vi.fn(), setSelectionRange: vi.fn(),
      ownerDocument: { activeElement: null as unknown } };
    Object.assign(ctx, {
      textareaRef: { current: el }, mentionsRef: { current: {} }, setInput: vi.fn(),
      setAttachments: vi.fn(), setFileAttachments: vi.fn(), setTarget: vi.fn(), recomputeMenu: vi.fn(),
    });
    editResend(ctx, "card1");
    if (mode === "selected") el.ownerDocument.activeElement = el;
    if (mode === "edited") el.value = "draft";
    if (mode === "switched") ctx.curSessionIdRef.current = "other";
    next();
    if (mode === "unchanged") expect(el.setSelectionRange).toHaveBeenCalledWith(2, 2);
    else expect(el.setSelectionRange).not.toHaveBeenCalled();
  });
});

const OPEN = 1;

function openSock(send: (frame: string) => void = () => {}) {
  return { readyState: OPEN, send: vi.fn(send) } as unknown as WebSocket;
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.useFakeTimers();
  // CI 的 node 环境无全局 WebSocket（源码读 WebSocket.OPEN 常量比对
  // readyState）——stub 出常量即可，行为由假 socket 对象驱动。
  vi.stubGlobal("WebSocket", { OPEN: 1 });
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("retryFromCheckpoint 断线窗兜底（Q3）", () => {
  // module 级 _ckptRetryWaiting 跨用例共享（模拟页面级单例），用例间用
  // 唯一卡 id 互不干扰；需要复点语义的用例在自己体内闭环。
  let CID = "card-0";

  beforeEach(() => {
    CID = `card-${crypto.randomUUID().slice(0, 8)}`;
  });
  it("断线：卡保留 + 可见等待提示 + 不置忙（修复前：卡被静默删掉）", () => {
    const ctx = mkCtx(mkCard(CID), undefined);
    retryFromCheckpoint(ctx, CID);
    expect(ctx.storeRef.current.s1).toHaveLength(1); // 卡还在
    expect(ctx.busyBySessionRef.current.s1).toBeFalsy();
    expect(pushNotice).toHaveBeenCalledWith(
      "warn",
      "net.resumeWaiting",
      expect.objectContaining({ dedupeKey: `ckpt-retry-wait:${CID}` }),
    );
  });

  it("等待期内重连：自动补发 resume 帧（原 turnId），帧发出后才删卡置忙", async () => {
    const ctx = mkCtx(mkCard(CID), undefined);
    retryFromCheckpoint(ctx, CID);
    // 重连成功（socket 替换为 OPEN——模拟自动重连换新 socket）
    const sock = openSock();
    ctx.socketsRef.current.s1 = sock;
    await vi.advanceTimersByTimeAsync(500);
    expect(sock.send).toHaveBeenCalledWith(JSON.stringify({ type: "retry_from_checkpoint", turn_id: "t1" }));
    expect(ctx.storeRef.current.s1).toHaveLength(0); // 帧发出后卡才删
    expect(ctx.busyBySessionRef.current.s1).toBe(true);
    expect(ctx.syncDisplay).toHaveBeenCalled();
  });

  it("重复点击去重：等待期内再点不重复起轮询/补发", async () => {
    const ctx = mkCtx(mkCard(CID), undefined);
    retryFromCheckpoint(ctx, CID);
    retryFromCheckpoint(ctx, CID); // 第二次点击应被忽略
    expect(pushNotice).toHaveBeenCalledTimes(1);
    const sock = openSock();
    ctx.socketsRef.current.s1 = sock;
    await vi.advanceTimersByTimeAsync(500);
    expect(sock.send).toHaveBeenCalledTimes(1);
  });

  it("60s 超时：卡保留 + 可见错误反馈，且可再次点击重新等待（可重试）", async () => {
    const ctx = mkCtx(mkCard(CID), undefined);
    retryFromCheckpoint(ctx, CID);
    await vi.advanceTimersByTimeAsync(61_000);
    expect(pushNotice).toHaveBeenCalledWith(
      "error",
      "net.resumeOffline",
      expect.objectContaining({ dedupeKey: `ckpt-retry-offline:${CID}` }),
    );
    expect(ctx.storeRef.current.s1).toHaveLength(1);
    expect(ctx.busyBySessionRef.current.s1).toBeFalsy();
    // 超时后 waiting 已清——再点能重新进入等待（卡是可重试入口）
    pushNotice.mockClear();
    retryFromCheckpoint(ctx, CID);
    expect(pushNotice).toHaveBeenCalledWith("warn", "net.resumeWaiting", expect.anything());
  });

  it("等待期结束但卡已被移除（刷新/切源）：不补发", async () => {
    const ctx = mkCtx(mkCard(CID), undefined);
    retryFromCheckpoint(ctx, CID);
    ctx.storeRef.current.s1 = []; // 等待期间卡没了
    const sock = openSock();
    ctx.socketsRef.current.s1 = sock;
    await vi.advanceTimersByTimeAsync(500);
    expect(sock.send).not.toHaveBeenCalled();
  });

  it("socket OPEN 但 send 抛错：卡保留，进入等待而非白删", () => {
    const bad = { readyState: OPEN, send: () => { throw new Error("closed"); } } as unknown as WebSocket;
    const ctx = mkCtx(mkCard(CID), bad);
    retryFromCheckpoint(ctx, CID);
    expect(ctx.storeRef.current.s1).toHaveLength(1); // 修复前这里卡已被删
    expect(pushNotice).toHaveBeenCalledWith("warn", "net.resumeWaiting", expect.anything());
  });

  it("正常路径：OPEN + send 成功 → 帧发出、卡删、置忙，无提示", () => {
    const sock = openSock();
    const ctx = mkCtx(mkCard(CID), sock);
    retryFromCheckpoint(ctx, CID);
    expect(sock.send).toHaveBeenCalledWith(JSON.stringify({ type: "retry_from_checkpoint", turn_id: "t1" }));
    expect(ctx.storeRef.current.s1).toHaveLength(0);
    expect(ctx.busyBySessionRef.current.s1).toBe(true);
    expect(pushNotice).not.toHaveBeenCalled();
  });

  it("重试开始即撤下同 turn 旧失败气泡红标，保留半段正文", () => {
    const card = mkCard(CID);
    const failed: ChatMsg = {
      id: "live1", role: "assistant", turnId: "t1", failed: true,
      blocks: [{ kind: "text", text: "半截" }],
    };
    const ctx = mkCtx(card, openSock());
    ctx.storeRef.current.s1 = [failed, card];
    retryFromCheckpoint(ctx, CID);
    expect(ctx.storeRef.current.s1).toEqual([{ ...failed, failed: false }]);
  });

  it("非错误卡 / busy 会话 / 无会话：原守卫不变", () => {
    const ok = { ...mkCard(CID), error: false } as unknown as ChatMsg;
    const ctx = mkCtx(ok, openSock());
    retryFromCheckpoint(ctx, CID);
    expect(ctx.storeRef.current.s1).toHaveLength(1);
    expect(ctx.busyBySessionRef.current.s1).toBeUndefined();

    const busyCtx = mkCtx(mkCard(), openSock());
    busyCtx.busyBySessionRef.current.s1 = true;
    retryFromCheckpoint(busyCtx, CID);
    expect(busyCtx.storeRef.current.s1).toHaveLength(1);
  });
});


describe("history image retry", () => {
  it.each(["ok", "failure", "switched", "draft"])("restores originals without losing the card: %s", async mode => {
    const card = mkCard();
    const path = `/sessions/s1/history/images/${"1".repeat(64)}.${"a".repeat(64)}`;
    card.sendPayload = payloadFromBlocks([
      { kind: "image", url: "data:image/png;base64,YQ==" },
      { kind: "image", historyImage: path },
      { kind: "image", fileId: "display-only" },
      { kind: "image", url: "data:image/png;base64,Yw==" },
    ], null);
    const ctx = mkCtx(card);
    const attemptSend = vi.fn();
    const field = { value: "" };
    Object.assign(ctx, { attemptSend, textareaRef: { current: field }, i18nRef: { current: { tr: (k: string) => k } } });
    const fetchImage = vi.fn(async () => ({
      ok: mode !== "failure", blob: async () => new Blob(["b"], { type: "image/png" }),
    }));
    vi.stubGlobal("fetch", fetchImage);
    vi.stubGlobal("FileReader", class {
      result = "data:image/png;base64,Yg==";
      onload?: () => void;
      readAsDataURL() { this.onload?.(); }
    });
    retryError(ctx, card.id);
    retryError(ctx, card.id);
    if (mode === "switched") ctx.curSessionIdRef.current = "s2";
    if (mode === "draft") field.value = "changed";
    await vi.runAllTimersAsync();
    expect(fetchImage).toHaveBeenCalledTimes(1);
    expect(fetchImage).toHaveBeenCalledWith(expect.stringMatching(/a{64}$/), expect.anything());
    if (mode === "ok") {
      expect(attemptSend).toHaveBeenCalledTimes(1);
      expect(attemptSend.mock.calls[0][1].images.map((im: { data: string }) => im.data)).toEqual(["YQ==", "Yg==", "Yw=="]);
    } else {
      expect(attemptSend).not.toHaveBeenCalled();
      expect(ctx.storeRef.current.s1).toEqual([card]);
      if (mode === "failure") expect(pushNotice).toHaveBeenCalledWith("error", "imageSave.errors.readFailed");
    }
  });
});
