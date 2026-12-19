import { beforeEach, describe, expect, it } from "vitest";
import { clearNotices, inboxEntries, markNoticeRead, markSessionTodosResolved, pushNotice } from "./notice";
import { bellTotal } from "./noticeBell";

// P01-04「旧菜单与通知」：已读只消除未读，处理后才清待办；两个视图不重复计数。
describe("bellTotal 去重", () => {
  it("同一会话既有徽标通知又有会话未读 → 只计一次", () => {
    const entries = [
      { readAt: null, countInBadge: true, actionMeta: { kind: "session", id: "s1" } },
      { readAt: null, countInBadge: true, actionMeta: { kind: "session", id: "s2" } },
    ];
    expect(bellTotal(2, ["s1", "s2", "s3"], entries)).toBe(3); // 不是 5
    expect(bellTotal(2, [], entries)).toBe(2);
  });

  it("不计徽标的会话投影条目（countInBadge:false）不吞掉会话未读", () => {
    const entries = [{ readAt: null, countInBadge: false, actionMeta: { kind: "session", id: "s1" } }];
    expect(bellTotal(0, ["s1"], entries)).toBe(1);
  });

  it("已读的徽标通知不再覆盖会话未读", () => {
    const entries = [{ readAt: 1, countInBadge: true, actionMeta: { kind: "session", id: "s1" } }];
    expect(bellTotal(0, ["s1"], entries)).toBe(1);
  });
});

describe("待办：已读不清，处理才清", () => {
  beforeEach(() => clearNotices());

  it("待确认问题通知：单纯已读（点开条目）只清未读、条目与待办语义保留", () => {
    pushNotice("info", "研发群有个问题等你确认", {
      dedupeKey: "worker.pending_questions-q1", kind: "session",
      actionMeta: { kind: "session", id: "s1" },
    });
    const todo = () => inboxEntries().find((e) => e.dedupeKey === "worker.pending_questions-q1");
    expect(todo()?.readAt).toBeNull();
    // 已读（打开通知面板点一下）不等于处理
    markNoticeRead(todo()!.id);
    expect(todo()?.readAt).not.toBeNull();
    expect(inboxEntries().some((e) => e.dedupeKey === "worker.pending_questions-q1")).toBe(true);
  });

  it("其它会话的待办不受影响；重复处理幂等", () => {
    pushNotice("info", "A", { dedupeKey: "worker.pending_questions-qa", actionMeta: { kind: "session", id: "sa" } });
    pushNotice("info", "B", { dedupeKey: "worker.pending_questions-qb", actionMeta: { kind: "session", id: "sb" } });
    pushNotice("info", "C（普通通知）", { actionMeta: { kind: "session", id: "sa" } });
    markSessionTodosResolved("sa");
    markSessionTodosResolved("sa");
    const by = (k: string) => inboxEntries().find((e) => e.dedupeKey === k);
    expect(by("worker.pending_questions-qa")?.readAt).not.toBeNull();
    expect(by("worker.pending_questions-qb")?.readAt).toBeNull();
    expect(inboxEntries().find((e) => e.text === "C（普通通知）")?.readAt).toBeNull();
  });
});
