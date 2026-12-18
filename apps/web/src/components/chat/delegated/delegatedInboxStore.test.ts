/**
 * 代聊收件箱 store（feat/delegated-inbox）：钉住「没有高频轮询」——
 * 刷新只由 首次订阅 / delegated_chat.updated 事件 / 窗口聚焦 触发；用假计时器推进 60 秒，
 * 无事件时请求数不增加。另钉：角标 = bucket=action 的条数；刷新失败保留旧行并报错。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createInboxStore, delegatedInboxBadge, type InboxFetcher } from "./delegatedInboxStore";
import type { DelegatedInboxItem } from "@/lib/api/delegatedChat";

const row = (id: string, bucket: DelegatedInboxItem["bucket"]): DelegatedInboxItem => ({
  id, session_id: "s", instance_id: "mock", account_label: "a", peer_label: "p", goal: "g", phase: "waiting", bucket,
  needs_action: [], has_pending_decision: false, pending_delivery: null, last_message: null, summary: null, created_at: null, degraded: false,
});

function rig(fetcher: InboxFetcher) {
  let focus: (() => void) | null = null;
  let update: ((project: string) => void) | null = null;
  const store = createInboxStore(fetcher, {
    onFocus: (run) => { focus = run; return () => { focus = null; }; },
    onUpdate: (run) => { update = run; return () => { update = null; }; },
  });
  return { store, focus: () => focus?.(), update: (p: string) => update?.(p) };
}

describe("createInboxStore", () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  it("首次订阅后只拉一次；之后 60 秒内无事件不再请求；事件到达再拉一次", async () => {
    const fetcher = vi.fn(async () => ({ items: [row("a", "action")] }));
    const { store, update } = rig(fetcher);
    const unsubscribe = store.subscribe(() => {});
    const first = store.refresh("default");
    await first;
    expect(fetcher).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(60_000);
    expect(fetcher).toHaveBeenCalledTimes(1);
    update("default");
    await vi.advanceTimersByTimeAsync(0);
    expect(fetcher).toHaveBeenCalledTimes(2);
    // 其它项目的事件不触发（没人看的项目不拉）。
    update("other");
    await vi.advanceTimersByTimeAsync(0);
    expect(fetcher).toHaveBeenCalledTimes(2);
    unsubscribe();
    update("default");
    await vi.advanceTimersByTimeAsync(0);
    expect(fetcher).toHaveBeenCalledTimes(2);
  });

  it("窗口聚焦时刷新；角标 = bucket=action 的条数", async () => {
    let phase = 0;
    const fetcher = vi.fn(async () => ({ items: phase++ === 0 ? [row("a", "action"), row("b", "active")] : [row("a", "done"), row("b", "active")] }));
    const { store, focus } = rig(fetcher);
    store.subscribe(() => {});
    await store.refresh("default");
    expect(delegatedInboxBadge(store.get("default").items)).toBe(1);
    focus();
    await vi.advanceTimersByTimeAsync(0);
    expect(delegatedInboxBadge(store.get("default").items)).toBe(0);
  });

  it("刷新失败：保留旧行、loaded=true、error 带消息；再成功一次清掉 error", async () => {
    let fail = false;
    const fetcher: InboxFetcher = async () => { if (fail) throw new Error("boom"); return { items: [row("a", "action")] }; };
    const { store, update } = rig(fetcher);
    store.subscribe(() => {});
    await store.refresh("default");
    fail = true;
    update("default");
    await vi.advanceTimersByTimeAsync(0);
    expect(store.get("default")).toMatchObject({ loaded: true, error: "boom", items: [row("a", "action")] });
    fail = false;
    update("default");
    await vi.advanceTimersByTimeAsync(0);
    expect(store.get("default").error).toBeNull();
  });

  it("在途请求期间到达的事件会在其结束后再拉一次（不吞掉新状态）", async () => {
    let release: (v: { items: DelegatedInboxItem[] }) => void = () => {};
    const fetcher = vi.fn(() => new Promise<{ items: DelegatedInboxItem[] }>((resolve) => { release = resolve; }));
    const { store, update } = rig(fetcher);
    store.subscribe(() => {});
    void store.refresh("default");
    update("default");
    release({ items: [] });
    await vi.advanceTimersByTimeAsync(0);
    expect(fetcher).toHaveBeenCalledTimes(2);
    release({ items: [] });
    await vi.advanceTimersByTimeAsync(0);
    expect(fetcher).toHaveBeenCalledTimes(2);
  });
});
