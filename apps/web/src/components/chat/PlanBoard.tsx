"use client";

// PlanBoard — 任务清单卡（subagent-plan-orchestration-design.md §1 前端
// plan board / §8 P3）。数据 = store.plansBySession（打开会话 REST 拉取 +
// plan.updated WS 事件实时刷，watcher 每次落盘推整张快照）。
//
// 渲染：清单级折叠 + 进度计数 + 逐条状态 + 依赖/后端/类型
// 徽标；有条目子会话时点行跳过去。写面只保留用户侧动作：pending_confirm →
// 确认/取消、active → 取消（增删改/重试是主 agent 的 amend_plan 工具面，
// UI 不重复）。终态清单默认折叠，收在底部不抢注意力。

import { openWaitingChild } from "@/components/shell/taskNavigation";
import { Fragment, useId, useLayoutEffect, useMemo, useState } from "react";
import { hasExchange } from "./delivery";
import { useTranslations } from "next-intl";
import { ChevronDown, ChevronRight, ClipboardList, List, Loader2, Network, X } from "lucide-react";
import { DeliveryList } from "./DeliveryList";
import { useGinno } from "@/lib/store";
import { cancelSessionPlan, confirmSessionPlan } from "@/lib/runtime";
import type { Plan, PlanItem } from "@/lib/types";
import { PlanDag } from "@/components/chat/PlanDag";
import { PlanItemStatusLabel, resolvePlanItemStatuses } from "@/components/chat/planItemStatus";

import { newestPlansFirst, planIsTerminal, type SessionWorkTarget } from "./sessionWork";

// as const：值是字面量类型，next-intl 的严格消息键检查才接受（动态拼串不行）。
const PLAN_STATUS_KEY = {
  pending_confirm: "planBoard.statusPendingConfirm",
  active: "planBoard.statusActive",
  completed: "planBoard.statusCompleted",
  cancelled: "planBoard.statusCancelled",
} as const;

// 终态清单的「不再显示」：per-viewer UI 偏好（localStorage），不是共享状态——
// 关掉只是本机不渲染，清单数据仍在（GET /plans、/plan 命令随时可查）。
const DISMISS_KEY = "ginno.planBoard.dismissed";

function loadDismissed(): Set<string> {
  try {
    const raw = localStorage.getItem(DISMISS_KEY);
    return new Set(raw ? (JSON.parse(raw) as string[]) : []);
  } catch {
    return new Set();
  }
}

function saveDismissed(ids: Set<string>) {
  try {
    localStorage.setItem(DISMISS_KEY, JSON.stringify([...ids]));
  } catch {
    /* 隐私模式/配额——仅丢失偏好 */
  }
}

export function PlanBoard({ sessionId, reveal }: { sessionId: string; reveal: SessionWorkTarget | null }) {
  const g = useGinno();
  const [dismissed, setDismissed] = useState<Set<string>>(loadDismissed);
  const plans = useMemo(
    () => newestPlansFirst(g.plansBySession[sessionId] ?? []).filter((plan) => !dismissed.has(plan.plan_id)),
    [g.plansBySession, sessionId, dismissed],
  );
  if (!plans.length) return null;

  const hide = (planId: string) => {
    const next = new Set(dismissed).add(planId);
    setDismissed(next);
    saveDismissed(next);
  };
  return (
    <div className="flex flex-col gap-2">
      {plans.map((plan) => (
        <PlanCard key={plan.plan_id} plan={plan} reveal={reveal?.planId === plan.plan_id ? reveal : null} onHide={hide} />
      ))}
    </div>
  );
}

function PlanCard({ plan, reveal, onHide }: { plan: Plan; reveal: SessionWorkTarget | null; onHide: (id: string) => void }) {
  const g = useGinno();
  const t = useTranslations("chat");
  const terminal = planIsTerminal(plan);
  const [fold, setFold] = useState(terminal);
  const [viewOverride, setViewOverride] = useState<"list" | "dag">();
  const [busy, setBusy] = useState<"confirm" | "cancel">();
  const [selected, setSelected] = useState<string>();
  const detailsId = useId();
  useLayoutEffect(() => {
    if (reveal) setFold(false);
  }, [reveal]);

  const done = plan.items.filter((item) => item.status === "done").length;
  const failed = plan.items.filter((item) => item.status === "failed").length;
  const stopped = plan.items.filter((item) => item.status === "stopped").length;
  const anyRunning = plan.items.some((item) => item.status === "running");
  const dismissable = terminal || ((failed + stopped > 0) && !anyRunning);
  const hasDeps = plan.items.some((item) => item.depends_on?.length);
  const view = viewOverride ?? (hasDeps ? "dag" : "list");
  const items = useMemo(() => resolvePlanItemStatuses(plan.items), [plan.items]);
  const selectedItem = items.find((item) => item.item_id === selected);
  const toggleItem = (id: string) => setSelected((previous) => previous === id ? undefined : id);
  const chooseView = (next: "list" | "dag") => {
    setViewOverride(next);
    setFold(false);
  };

  const act = async (action: "confirm" | "cancel") => {
    if (busy) return;
    setBusy(action);
    try {
      const reply = action === "confirm"
        ? await confirmSessionPlan(plan.session_id, plan.plan_id)
        : await cancelSessionPlan(plan.session_id, plan.plan_id);
      if (reply?.plan) g.notifyPlanUpdated(reply.plan);
      else await g.loadPlans(plan.session_id);
    } catch {
      /* sidecar down：保持原状，plan.updated 会追平 */
    } finally {
      setBusy(undefined);
    }
  };
  const dismiss = () => {
    if (!terminal) void act("cancel");
    onHide(plan.plan_id);
  };

  return (
    <div
      data-plan-id={plan.plan_id}
      className={`rounded-lg border px-3 py-2 text-xs ${
        plan.status === "pending_confirm"
          ? "border-amber/40 bg-amber/[0.05]"
          : terminal
            ? "border-line bg-card/40 opacity-80"
            : "border-violet/30 bg-violet/[0.04]"
      }`}
    >
      {/* 窄会话框（2026-11-04 用户反馈）：允许换行，标题 truncate 收缩，
          状态 chip 不缩不断行，避免挤压重叠。 */}
      <div className="flex flex-wrap items-center gap-x-1.5 gap-y-1">
        <button
          onClick={() => setFold(!fold)}
          aria-expanded={!fold}
          className="flex min-w-0 flex-1 items-center gap-1.5 text-left"
          title={fold ? t("planBoard.expand") : t("planBoard.collapse")}
        >
          {fold ? (
            <ChevronRight className="h-3.5 w-3.5 shrink-0 text-faint" />
          ) : (
            <ChevronDown className="h-3.5 w-3.5 shrink-0 text-faint" />
          )}
          <ClipboardList className="h-3.5 w-3.5 shrink-0 text-violet" />
          <span className="min-w-0 flex-1 truncate text-left font-medium text-txt" title={plan.title}>
            {plan.title}
          </span>
        </button>
        <div className="flex shrink-0 items-center rounded-md border border-line2 bg-card2/40 p-px">
          <button
            onClick={() => chooseView("list")}
            title={t("planBoard.viewList")}
            aria-pressed={view === "list"}
            className={`rounded p-0.5 transition-colors ${
              view === "list" ? "bg-violet/15 text-violet" : "text-faint hover:text-muted"
            }`}
          >
            <List className="h-3 w-3" />
          </button>
          <button
            onClick={() => chooseView("dag")}
            title={t("planBoard.viewDag")}
            aria-pressed={view === "dag"}
            className={`rounded p-0.5 transition-colors ${
              view === "dag" ? "bg-violet/15 text-violet" : "text-faint hover:text-muted"
            }`}
          >
            <Network className="h-3 w-3" />
          </button>
        </div>
        <span className="shrink-0 whitespace-nowrap tabular-nums text-faint">
          {t("planBoard.progress", { done, total: plan.items.length })}
          {failed > 0 && <span className="text-red">{t("planBoard.failedCount", { count: failed })}</span>}
          {stopped > 0 && t("planBoard.stoppedCount", { count: stopped })}
        </span>
        <span className="shrink-0 whitespace-nowrap rounded-md border border-line2 bg-card2/60 px-1.5 py-0.5 text-[10px] text-muted">
          {t(PLAN_STATUS_KEY[plan.status ?? "active"])}
        </span>
        {dismissable && (
          <button
            onClick={dismiss}
            className="shrink-0 rounded p-0.5 text-faint transition-colors hover:bg-card2 hover:text-muted"
            title={t("planBoard.dismiss")}
          >
            <X className="h-3 w-3" />
          </button>
        )}
      </div>

      {!fold && (
        <div className="mt-2">
          {view === "dag" ? (
            <PlanDag items={items} selected={selectedItem?.item_id} detailsId={detailsId} onSelect={toggleItem} />
          ) : (
            <div className="flex flex-col gap-1.5">
              {items.map((item) => (
                <Fragment key={item.item_id}>
                <PlanItemRow item={item} selected={selectedItem === item} detailsId={detailsId} onSelect={toggleItem} />
                {selectedItem === item && <PlanItemDetails plan={plan} id={detailsId} item={item} />}
              </Fragment>
              ))}
            </div>
          )}
          {view === "dag" && selectedItem && <PlanItemDetails plan={plan} id={detailsId} item={selectedItem} />}
        </div>
      )}

      {plan.status === "pending_confirm" ? (
        <div className="mt-2 flex items-center gap-2 border-t border-line/60 pt-1.5">
          <button
            onClick={() => void act("confirm")}
            disabled={!!busy}
            className="flex items-center gap-1 rounded-md bg-violet px-2 py-1 text-[11px] font-medium text-white transition-opacity hover:opacity-90 disabled:opacity-40"
          >
            {busy === "confirm" && <Loader2 className="h-3 w-3 animate-spin" />}
            {t("planBoard.confirm", { count: plan.items.length })}
          </button>
          <button
            onClick={() => void act("cancel")}
            disabled={!!busy}
            className="rounded-md border border-line2 px-2 py-1 text-[11px] text-muted transition-colors hover:border-red/40 hover:text-red disabled:opacity-50"
          >
            {busy === "cancel" && <Loader2 className="h-3 w-3 animate-spin" />}
            {t("planBoard.cancel")}
          </button>
          <span className="ml-auto text-[10px] text-faint">{t("planBoard.pendingHint")}</span>
        </div>
      ) : plan.status === "active" ? (
        <div className="mt-2 flex items-center gap-2 border-t border-line/60 pt-1.5">
          <button
            onClick={() => void act("cancel")}
            disabled={!!busy}
            className="rounded-md border border-line2 px-2 py-1 text-[11px] text-muted transition-colors hover:border-red/40 hover:text-red disabled:opacity-50"
          >
            {busy === "cancel" && <Loader2 className="h-3 w-3 animate-spin" />}
            {t("planBoard.cancel")}
          </button>
          <span className="ml-auto text-[10px] text-faint">{t("planBoard.amendHint")}</span>
        </div>
      ) : null}
    </div>
  );
}

function PlanItemRow({ item, selected, detailsId, onSelect }: {
  item: PlanItem;
  selected: boolean;
  detailsId: string;
  onSelect: (id: string) => void;
}) {
  const t = useTranslations("chat");
  return (
    <button
      type="button"
      onClick={() => onSelect(item.item_id)}
      aria-expanded={selected}
      aria-controls={selected ? detailsId : undefined}
      className="w-full rounded-md border border-line bg-card px-2.5 py-1.5 text-left hover:border-violet/40 focus-visible:outline focus-visible:outline-violet aria-expanded:border-violet"
    >
      <div className="flex flex-wrap items-center gap-1.5">
        <span className="max-w-full truncate rounded bg-violet/10 px-1 py-px font-medium text-violet">{item.item_id}</span>
        <PlanItemStatusLabel status={item.status} />
        <span className="min-w-[4rem] flex-1 truncate text-left text-muted" title={item.goal}>
          {item.goal}
        </span>
        {(item.depends_on?.length ?? 0) > 0 && (
          <span className="max-w-full truncate text-[10px] text-faint" title={t("planBoard.dependsTitle", { ids: item.depends_on!.join(", ") })}>
            ⇐ {item.depends_on!.join(", ")}
          </span>
        )}
        {item.backend && item.backend !== "ginno" && (
          <span className="shrink-0 rounded bg-amber/10 px-1 py-px text-[10px] text-amber">{item.backend}</span>
        )}
        {(item.attempts ?? 0) > 1 && (
          <span className="shrink-0 text-[10px] text-faint">{hasExchange(item) ? t("planBoard.retried") : t("planBoard.attempts", { n: item.attempts! })}</span>
        )}
      </div>
    </button>
  );
}

function PlanItemDetails({ id, item, plan }: { id: string; item: PlanItem; plan: Plan }) {
  const g = useGinno();
  const t = useTranslations("chat");
  return (
    <section id={id} data-testid="plan-item-details" aria-label={t("planBoard.itemDetails", { id: item.item_id })}
      className="mt-2 space-y-1.5 break-words rounded-md border border-line bg-card p-2 text-muted [overflow-wrap:anywhere]">
      <div className="flex flex-wrap items-center gap-2">
        <strong className="text-txt">{item.item_id}</strong>
        <PlanItemStatusLabel status={item.status} />
      </div>
      <p className="whitespace-pre-wrap text-txt">{item.goal}</p>
      {!!item.depends_on?.length && <p>{t("planBoard.dependsTitle", { ids: item.depends_on.join(", ") })}</p>}
      {item.constraints && <p className="whitespace-pre-wrap">{item.constraints}</p>}
      {item.acceptance && <p className="whitespace-pre-wrap">{item.acceptance}</p>}
      <DeliveryList parentId={plan.session_id} project={plan.project_slug} task={item}
        scope={`plan-${plan.plan_id}/item-${item.item_id}`} retryId={plan.status !== "cancelled" ? item.item_id : undefined} />
      {item.result_summary && <p className="whitespace-pre-wrap">{item.result_summary}</p>}
      {item.child_session_id && (
        <button type="button" data-task-child={item.child_session_id}
          onClick={() => g.sessions.find(s => s.id === item.child_session_id)?.subagent?.status === "waiting"
            ? openWaitingChild(item.child_session_id!) : g.setActiveSession(item.child_session_id!)}
          className="rounded text-violet hover:underline focus-visible:outline focus-visible:outline-violet">
          {t("planBoard.openChild")}
        </button>
      )}
    </section>
  );
}
