import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import type { SessionMeta } from "@/lib/types";
import {
  clearableSubsessions,
  isFinishedSubsession,
} from "./subsessionClear";

const sub = (id: string, extra: Record<string, unknown> = {}): SessionMeta => ({
  id,
  title: id,
  type: "subagent",
  subagent: { status: "done" },
  ...extra,
}) as unknown as SessionMeta;

const mapOf = (entries: Array<[string, SessionMeta[]]>) => new Map(entries);

describe("isFinishedSubsession", () => {
  it("subagent：done / failed / stopped 是已结束，running / waiting / summarizing 不是", () => {
    for (const status of ["done", "failed", "stopped"]) {
      expect(isFinishedSubsession(sub("a", { subagent: { status } })), status).toBe(true);
    }
    for (const status of ["running", "waiting", "summarizing", "", undefined]) {
      expect(isFinishedSubsession(sub("a", { subagent: { status } })), String(status)).toBe(false);
    }
  });

  it("delegation：stop_reason success / error / timeout 已结束，running / 空未结束", () => {
    for (const stop_reason of ["success", "error", "timeout"]) {
      expect(isFinishedSubsession(sub("d", { type: "delegation", stop_reason })), stop_reason).toBe(true);
    }
    for (const stop_reason of ["running", "", undefined]) {
      expect(
        isFinishedSubsession(sub("d", { type: "delegation", stop_reason })),
        String(stop_reason),
      ).toBe(false);
    }
  });

  it("普通会话 / 渠道会话不算子会话", () => {
    expect(isFinishedSubsession(sub("m", { type: "main", subagent: undefined }))).toBe(false);
    expect(isFinishedSubsession(sub("m", { type: undefined, subagent: undefined }))).toBe(false);
  });
});

describe("clearableSubsessions", () => {
  it("成功 / 失败 / 停止 / 委托终态一起列入；运行中 / 等待中与仍有运行中后代的保留", () => {
    const done = sub("done");
    const failed = sub("failed", { subagent: { status: "failed" } });
    const stopped = sub("stopped", { subagent: { status: "stopped" } });
    const running = sub("running", { subagent: { status: "running" } });
    const waiting = sub("waiting", { subagent: { status: "waiting" } });
    const deleg = sub("deleg", { type: "delegation", subagent: undefined, stop_reason: "error" });
    const delegRunning = sub("deleg-running", {
      type: "delegation", subagent: undefined, stop_reason: "running",
    });
    const doneLiveKid = sub("done-live-kid");
    const kidRunning = sub("kid-running", { subagent: { status: "running" } });
    const doneDoneKid = sub("done-done-kid");
    const kidDone = sub("kid-done", { subagent: { status: "failed" } });

    const childrenOf = mapOf([
      ["done-live-kid", [kidRunning]],
      ["done-done-kid", [kidDone]],
    ]);
    const direct = [
      done, failed, stopped, running, waiting,
      deleg, delegRunning, doneLiveKid, doneDoneKid,
    ];
    const r = clearableSubsessions(direct, childrenOf);
    expect(r.ids).toEqual(["done", "failed", "stopped", "deleg", "done-done-kid"]);
    expect(r.kept).toBe(4);
  });

  it("多层后代全部已结束才算可清；孙代运行中则整支保留", () => {
    const root = sub("root");
    const mid = sub("mid");
    const leafOk = sub("leaf-ok");
    const rootLive = sub("root-live");
    const midLive = sub("mid-live");
    const leafRunning = sub("leaf-running", { subagent: { status: "waiting" } });
    const childrenOf = mapOf([
      ["root", [mid]],
      ["mid", [leafOk]],
      ["root-live", [midLive]],
      ["mid-live", [leafRunning]],
    ]);
    const r = clearableSubsessions([root, rootLive], childrenOf);
    expect(r.ids).toEqual(["root"]);
    expect(r.kept).toBe(1);
  });

  it("空子会话列表 → 无候选、无保留", () => {
    expect(clearableSubsessions([], mapOf([]))).toEqual({ ids: [], kept: 0 });
  });

  it("畸形父子环不会死循环", () => {
    const a = sub("a");
    const b = sub("b");
    const r = clearableSubsessions([a], mapOf([["a", [b]], ["b", [a]]]));
    expect(r.ids).toEqual(["a"]);
  });
});

describe("接线守卫（node 环境无 DOM，做源码断言）", () => {
  const read = (rel: string) =>
    readFileSync(fileURLToPath(new URL(rel, import.meta.url)), "utf8");

  it("SidebarSessionRow：按 clearableSubsessions 计算并渲染清除按钮 / 菜单项", () => {
    const ROW = read("./SidebarSessionRow.tsx");
    expect(ROW).toContain("clearableSubsessions(childRows, childrenOf)");
    expect(ROW).toContain('t("session.clearFinished", { count: clearInfo.ids.length })');
    expect(ROW).toContain("onClearSubsessions(s, clearInfo.ids, clearInfo.kept)");
    expect(ROW).toContain("clearSubs={clearInfo?.ids.length ?? 0}");
  });

  it("AppShell：确认后调 clearSubSessions，活跃子会话被清时回父会话", () => {
    const SHELL = [read("./AppShell.tsx"), read("./useSidebarRowRenderers.tsx")].join("\n");
    expect(SHELL).toContain("clearSubSessions(target.parent.id, target.ids)");
    expect(SHELL).toContain("r.cleared.includes(activeId)");
    expect(SHELL).toContain("openSession(target.parent.id)");
    expect(SHELL).toContain("onClearSubsessions={requestClearSubs}");
    expect(SHELL).toContain("clearSubsTarget={clearSubsTarget}");
  });

  it("SidebarConfirmModals：确认弹窗带数量与保留提示、明确不可撤销", () => {
    const MODALS = read("./SidebarConfirmModals.tsx");
    expect(MODALS).toContain('t("session.clearFinishedTitle", { count: clearSubsTarget.ids.length })');
    expect(MODALS).toContain('t("session.clearFinishedMessage")');
    expect(MODALS).toContain('t("session.clearFinishedKept", { kept: clearSubsTarget.kept })');
  });

  it("useSessions：乐观移除提交项及本地后代；失败或 skipped 时 reload 拉回，绝不静默吞错", () => {
    const STORE = read("../../lib/store/useSessions.ts");
    expect(STORE).toContain("api.clearSubsessions(parentId, ids)");
    expect(STORE).toContain("const doomed = new Set(ids)");
    expect(STORE).toContain("dropLocalSessions(doomed)");
    expect(STORE).toContain("if (skipped.length) await reloadSessions()");
    expect(STORE).toContain("if (!r || r.ok !== true)");
  });

  it("useRowActions：清除动作图标 ListX + 危险色，并在 RowFanMenu 支持 8 叶布局", () => {
    const ACTIONS = read("./rowActions.tsx");
    expect(ACTIONS).toContain('key: "clearSubs"');
    expect(ACTIONS).toContain("<ListX className=");
    const FAN = read("./RowFanMenu.tsx");
    expect(FAN).toContain("const ANGLES_8");
    expect(FAN).toContain("const RADIUS_8");
    expect(FAN).toMatch(/items\.length >= 8\s*\?\s*ANGLES_8/);
  });
});
