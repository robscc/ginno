/* LinkedSessionsChip 的纯逻辑：状态语义（stale ≠ missing）、关系行原因、
 * 停止任务结果判定、摘要计数。渲染交互由 packaged UI e2e 覆盖。 */
import enShell from "../../messages/en/shell.json";
import zhShell from "../../messages/zh-CN/shell.json";
import { describe, expect, it } from "vitest";
import type { SessionRelation, SessionSubscription } from "./api/sessions";
import {
  DOT, isLive, modeKey, ownerIsLocked, rowReason, stopOutcome, subscribable,
  summarize, toLiveStatus, wantsOf,
} from "./linkedRelations";

function row(p: Partial<SessionRelation> = {}): SessionRelation {
  return {
    id: "peer-0001", title: "Peer", type: "subagent", live_status: "idle", updated: 1, terminal: false,
    watching: false, watching_me: false, assigned: false, assigned_me: false,
    incoming_subscriptions: [], subscriptions: [], state: "available", stale_watch: false,
    readonly: false, actions: [], ...p,
  };
}

describe("live_status 收敛", () => {
  it("后端 stale（执行器失联）保留为独立状态，不落到 missing/unknown", () => {
    expect(toLiveStatus("stale")).toBe("stale");
  });
  it("未知枚举收敛到 unknown，而不是已丢失", () => {
    expect(toLiveStatus("paused")).toBe("unknown");
    expect(toLiveStatus(undefined)).toBe("unknown");
  });
  it("每个状态都有状态点颜色；stale 用等待色而不是终态/丢失色", () => {
    for (const s of ["working", "waiting", "idle", "done", "failed", "stopped", "stale", "unknown", "missing"] as const) {
      expect(DOT[s]).toMatch(/^var\(--st-/);
    }
    expect(DOT.stale).toBe("var(--st-missed)");
    expect(DOT.stale).not.toBe(DOT.missing);
  });
  it("stale 不算运行中（徽标不亮），但也不算终态", () => {
    expect(isLive("stale")).toBe(false);
    expect(isLive("working")).toBe(true);
  });
  it("状态文案键双语齐全：stale 不复用 missing 的「已丢失」", () => {
    for (const msgs of [enShell, zhShell]) {
      const st = (msgs.shell as unknown as { links: { status: Record<string, string> } }).links.status;
      for (const s of ["working", "waiting", "idle", "done", "failed", "stopped", "stale", "unknown", "missing"]) expect(st[s]).toBeTruthy();
      expect(st.stale).not.toBe(st.missing);
      expect(st.stale).not.toMatch(/丢失|missing/i);
    }
  });
});

describe("摘要", () => {
  it("总数 / 订阅数 / 运行数 / 失效标记分开计，stale_watch 不计入订阅", () => {
    const s = summarize([
      row({ watching: true, live_status: "working" }),
      row({ id: "b", watching: false, stale_watch: true, actions: ["watching"] }),
      row({ id: "c", watching: true, live_status: "stale" }),
    ]);
    expect(s).toEqual({ total: 3, subscribed: 2, live: 1, stale: 1, orphan: 0 });
  });
});

describe("关系行原因", () => {
  const me = "me";
  it("无法核实时不给任何操作并说明", () => {
    expect(rowReason(row({ state: "unavailable" }), me)).toBe("unverified");
  });
  it("当前会话只读（所有行被锁且无渠道行）", () => {
    const rows = [row({ readonly: true }), row({ id: "b", readonly: true })];
    expect(ownerIsLocked(rows)).toBe(true);
    expect(rowReason(rows[0], me, true)).toBe("ownerReadonly");
  });
  it("渠道行只读 → 渠道原因；同步只读副本 → 只读副本原因", () => {
    expect(rowReason(row({ type: "channel", readonly: true, watching_me: true, actions: ["watching_me"] }), me)).toBe("channel");
    expect(rowReason(row({ readonly: true, watching_me: true, actions: ["watching_me"] }), me)).toBe("readonly");
    // 渠道行存在时不把整面板误判成「当前会话只读」
    expect(ownerIsLocked([row({ type: "channel", readonly: true, watching_me: true, actions: ["watching_me"] })])).toBe(false);
  });
  it("失效记录：允许 orphan 时提示可清理，否则提示暂不能清理", () => {
    expect(rowReason(row({ state: "missing", live_status: "missing", actions: ["orphan"] }), me)).toBe("orphan");
    expect(rowReason(row({ state: "missing", live_status: "missing" }), me)).toBe("missing");
  });
  it("actions 为空且无可解除方向 → 没有可解除的关联", () => {
    expect(rowReason(row({ actions: ["assigned"], assigned: true }), me)).toBeNull();
    expect(rowReason(row({ watching: true }), me)).toBe("noActions");
  });
  it("订阅对象：排除自己与渠道会话", () => {
    expect(subscribable({ id: me }, me)).toBe(false);
    expect(subscribable({ id: "x", type: "channel" }, me)).toBe(false);
    expect(subscribable({ id: "x", type: "subagent" }, me)).toBe(true);
  });
});

describe("停止任务结果：不凭 stopped:true 报成功", () => {
  const idle = { live_status: "idle" as const };
  it("idle 会话：后端 mode=idle 且刷新后仍未运行 → 明说没有任务可停", () => {
    expect(stopOutcome({ stopped: true, mode: "idle" }, idle)).toBe("idle");
  });
  it("刷新后已停止/完成 → 成功", () => {
    expect(stopOutcome({ stopped: true, mode: "running" }, { live_status: "stopped" })).toBe("settled");
    expect(stopOutcome({ stopped: true, mode: "waiting" }, { live_status: "failed" })).toBe("settled");
  });
  it("失联收尾（mode=stale）：后端清掉了标记才算完成，清不掉 = 无法确认", () => {
    expect(stopOutcome({ stopped: true, mode: "stale", cleared: ["peer-0001"] }, { live_status: "unknown" })).toBe("cleared");
    expect(stopOutcome({ stopped: true, mode: "stale", cleared: [] }, { live_status: "stale" })).toBe("unverified");
    expect(stopOutcome({ stopped: true, mode: "stale" }, null)).toBe("unverified");
  });
  it("刷新后仍在运行/失联 → 只说已发出请求", () => {
    expect(stopOutcome({ stopped: true, mode: "running" }, { live_status: "working" })).toBe("requested");
    expect(stopOutcome({ stopped: true, mode: "running" }, { live_status: "stale" })).toBe("requested");
  });
  it("刷新后仍 idle 但后端称执行了停止 → 不冒充已验证的终态", () => {
    expect(stopOutcome({ stopped: true, mode: "running" }, idle)).toBe("requested");
  });
  it("没有刷新快照 / 状态未知 → 按后端 mode 给出受理或无法确认", () => {
    expect(stopOutcome({ stopped: true, mode: "running" }, null)).toBe("requested");
    expect(stopOutcome({ stopped: true, mode: "idle" }, null)).toBe("unverified");
    expect(stopOutcome({ stopped: true }, { live_status: "unknown" })).toBe("unverified");
  });
  it("请求未被受理（stopped:false / 无返回）→ 失败", () => {
    expect(stopOutcome({ stopped: false }, idle)).toBe("refused");
    expect(stopOutcome(null, idle)).toBe("refused");
  });
});

describe("订阅回传方式", () => {
  it("回传方式键与撤销时恢复的模式列表", () => {
    expect(modeKey("digest")).toBe("links.mode.digest");
    expect(modeKey("terminal")).toBe("links.mode.terminal");
    expect(wantsOf([{ want: "terminal", since: 1 }, { want: "digest", since: 2 }] as SessionSubscription[])).toEqual(["digest", "terminal"]);
    expect(wantsOf([])).toEqual([]);
  });
});
