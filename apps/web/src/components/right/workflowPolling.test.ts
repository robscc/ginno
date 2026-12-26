import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { expect, it, vi } from "vitest";
import { useWorkflows } from "@/lib/store/useWorkflows";
import { listWorkflowRuns } from "@/lib/runtime";
import { notifyRunTransitions } from "@/lib/store/notifications";
import { usePanelPoll } from "./panelPolling";

// Node SSR 不提交 effect，收集后按子组件（面板）先于父组件（store）的顺序执行。
const effects = vi.hoisted(() => [] as Array<() => void | (() => void)>);
vi.mock("react", async (original) => ({
  ...await original<typeof import("react")>(),
  useEffect: (effect: () => void | (() => void)) => effects.push(effect),
}));
vi.mock("@/lib/runtime", () => ({ listWorkflowRuns: vi.fn() }));
vi.mock("@/lib/store/notifications", () => ({ notifyRunTransitions: vi.fn() }));

it("30s 同刻面板和全局兜底共用一次读取，主动或 WS 刷新覆盖旧响应且仅通知最新结果", async () => {
  vi.useFakeTimers();
  const read = vi.mocked(listWorkflowRuns).mockResolvedValue([]);
  let reload!: ReturnType<typeof useWorkflows>["reloadWorkflowRuns"];
  let panelEffectCount = 0;
  function Probe() {
    reload = useWorkflows({ activateRightTab: vi.fn(), setRightPanelOpen: vi.fn() }).reloadWorkflowRuns;
    const parent = effects.splice(0);
    usePanelPoll(true, true, reload);
    panelEffectCount = effects.length;
    effects.push(...parent);
    return null;
  }
  const cleanup: Array<void | (() => void)> = [];
  try {
    renderToStaticMarkup(createElement(Probe));
    for (const effect of effects.splice(0)) {
      cleanup.push(effect());
    }
    await vi.advanceTimersByTimeAsync(28500);
    expect(read).toHaveBeenCalledTimes(20); // 打开补读一次 + 19 次面板轮询
    vi.clearAllMocks();
    let finish!: () => void;
    read.mockImplementationOnce(() => new Promise((resolve) => { finish = () => resolve([]); }));
    vi.advanceTimersByTime(1500);
    expect(read).toHaveBeenCalledTimes(1);
    const pending = reload("poll");
    await reload();
    expect(read).toHaveBeenCalledTimes(2);
    expect(notifyRunTransitions).toHaveBeenCalledTimes(1);
    finish();
    await pending;
    expect(notifyRunTransitions).toHaveBeenCalledTimes(1);

    // 停掉面板后必须仍有全局兜底，避免删掉慢轮询也能通过合并断言。
    cleanup.splice(0, panelEffectCount).forEach((dispose) => dispose?.());
    vi.clearAllMocks();
    await vi.advanceTimersByTimeAsync(29999);
    expect(read).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(1);
    expect(read).toHaveBeenCalledTimes(1);
    expect(notifyRunTransitions).toHaveBeenCalledTimes(1);
  } finally {
    cleanup.forEach((dispose) => dispose?.());
    vi.useRealTimers();
  }
});
