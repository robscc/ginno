import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { pollDetail, startPanelCatchup, startPanelTimer } from "./panelPolling";
import { pollingReload } from "@/lib/store/pollingReload";

function deferred<T>() {
  let resolve!: (v: T) => void;
  const promise = new Promise<T>((r) => { resolve = r; });
  return { promise, resolve };
}

describe("隐藏面板轮询（PERF-10B）", () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => { vi.restoreAllMocks(); vi.useRealTimers(); });

  it("可见详情按 1.5s 轮询；隐藏无请求/定时器；切回单次同步；卸载清理", async () => {
    const reload = vi.fn(async () => {});
    const stopTimer = startPanelTimer(true, true, reload);
    startPanelCatchup(true, reload);
    expect(reload).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(3000);
    expect(reload).toHaveBeenCalledTimes(3);
    stopTimer();
    startPanelCatchup(false, reload);
    await vi.advanceTimersByTimeAsync(10_000);
    expect(reload).toHaveBeenCalledTimes(3);
    const restored = startPanelTimer(true, true, reload);
    startPanelCatchup(true, reload);
    expect(reload).toHaveBeenCalledTimes(4);
    await vi.advanceTimersByTimeAsync(1500);
    expect(reload).toHaveBeenCalledTimes(5);
    restored();
    await vi.advanceTimersByTimeAsync(5000);
    expect(reload).toHaveBeenCalledTimes(5);
  });

  it("非活动详情不挂定时器，但重新可见仍单次同步", async () => {
    const reload = vi.fn(async () => {});
    const stop = startPanelTimer(true, false, reload);
    startPanelCatchup(true, reload);
    expect(reload).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(5000);
    expect(reload).toHaveBeenCalledTimes(1);
    stop();
  });

  it("抽屉不并发、不重复定时；输出后停止；隐藏/切换/卸载丢弃迟到结果", async () => {
    let pending = deferred<{ ok: boolean; case: { output?: object } }>();
    const read = vi.fn(() => pending.promise);
    const publish = vi.fn((r) => Boolean(r.case.output));
    let dispose = pollDetail(read, publish);
    await vi.advanceTimersByTimeAsync(0);
    expect(read).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(3000);
    expect(read).toHaveBeenCalledTimes(1); // in-flight, no duplicate timer
    dispose(); // 隐藏/卸载
    pending.resolve({ ok: true, case: {} });
    await vi.advanceTimersByTimeAsync(3000);
    expect(publish).not.toHaveBeenCalled();
    expect(read).toHaveBeenCalledTimes(1);

    pending = deferred<{ ok: boolean; case: { output?: object } }>();
    dispose = pollDetail(read, publish);
    await vi.advanceTimersByTimeAsync(0);
    expect(read).toHaveBeenCalledTimes(2);
    pending.resolve({ ok: true, case: {} });
    await vi.advanceTimersByTimeAsync(0);
    expect(publish).toHaveBeenCalledTimes(1);
    pending = deferred<{ ok: boolean; case: { output?: object } }>();
    await vi.advanceTimersByTimeAsync(1500);
    expect(read).toHaveBeenCalledTimes(3);
    await vi.advanceTimersByTimeAsync(5000);
    expect(read).toHaveBeenCalledTimes(3); // 仍等同一响应，不叠加定时器
    pending.resolve({ ok: true, case: { output: {} } });
    await vi.advanceTimersByTimeAsync(0);
    expect(publish).toHaveBeenCalledTimes(2);
    await vi.advanceTimersByTimeAsync(5000);
    expect(read).toHaveBeenCalledTimes(3);
    dispose();
  });

  it("后台与详情共享在途 poll；手动/WS 更新取代旧响应，迟到 poll 不覆盖新状态", async () => {
    const a = deferred<string>();
    const b = deferred<string>();
    const read = vi.fn().mockReturnValueOnce(a.promise).mockReturnValueOnce(b.promise);
    const apply = vi.fn();
    const reload = pollingReload(read, apply);
    const poll = reload("poll");
    expect(reload("poll")).toBe(poll);
    expect(read).toHaveBeenCalledTimes(1);
    const fresh = reload();
    expect(read).toHaveBeenCalledTimes(2);
    b.resolve("new");
    await fresh;
    expect(apply).toHaveBeenLastCalledWith("new");
    a.resolve("stale");
    await poll;
    expect(apply).toHaveBeenCalledTimes(1);
    expect(apply).not.toHaveBeenCalledWith("stale");
  });
});
