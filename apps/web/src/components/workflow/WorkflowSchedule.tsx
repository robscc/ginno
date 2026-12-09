"use client";

import { useEffect, useState, type ReactNode } from "react";
import Link from "next/link";
import { useLocale, useTranslations } from "next-intl";
import * as api from "@/lib/runtime";
import type { ScheduleConfig, ScheduleTargetWorkflow, ScheduleTask } from "@/lib/types";

type RelatedTask = ScheduleTask & { target: ScheduleTargetWorkflow };

function useWorkflowSchedule(workflowId: string, live = false) {
  const [config, setConfig] = useState<ScheduleConfig | null>();
  useEffect(() => {
    let active = true;
    let sequence = 0;
    async function refresh() {
      const request = ++sequence;
      const result = await api.listSchedule().catch(() => null);
      if (active && request === sequence) setConfig(result);
    }
    void refresh();
    let socket: WebSocket | undefined;
    if (live) {
      try {
        socket = api.openSocket(api.wsScheduleUrl());
        socket.onmessage = ({ data }) => {
          try {
            const { type } = JSON.parse(data);
            if (["snapshot", "task_updated", "run_started", "run_finished", "missed"].includes(type)) void refresh();
          } catch { /* Ignore invalid frames. */ }
        };
      } catch { /* The initial request still provides the current configuration. */ }
    }
    return () => {
      active = false;
      socket?.close();
    };
  }, [live]);
  const tasks = config?.tasks.filter((task): task is RelatedTask =>
    task.target.type === "workflow" && task.target.workflow_id === workflowId,
  ) ?? [];
  return { config, tasks };
}

export function WorkflowScheduleSummary({ workflowId }: { workflowId: string }) {
  const t = useTranslations("wf.schedule");
  const locale = useLocale();
  const { config, tasks } = useWorkflowSchedule(workflowId, true);
  if (config === undefined) return null;
  if (config === null) return <p role="status" className="px-3 py-1.5 text-xs text-muted">{t("unavailable")}</p>;
  if (!tasks.length) return null;

  function nextRun(task: RelatedTask) {
    return config?.enabled && task.enabled ? task.next_run_at : null;
  }
  const ordered = [...tasks].sort((a, b) => (nextRun(a) ?? Infinity) - (nextRun(b) ?? Infinity));
  const next = nextRun(ordered[0]);
  const format = (at: number) => new Date(at * 1000).toLocaleString(locale, { dateStyle: "medium", timeStyle: "short" });

  return (
    <details className="shrink-0 border-b border-line px-3 py-1 text-xs text-muted">
      <summary className="min-h-8 cursor-pointer py-1.5 text-txt max-sm:min-h-11">
        {t("related", { count: tasks.length })} · {next ? t("nextRun", { time: format(next) }) : t("noNextRun")}
      </summary>
      <ul className="max-h-36 space-y-1 overflow-y-auto pb-1">
        {ordered.map((task) => {
          const at = nextRun(task);
          return (
            <li key={task.id} className="flex flex-wrap gap-x-2 gap-y-0.5">
              <span className="min-w-0 break-words font-medium text-txt">{task.name}</span>
              <span>{task.target.workflow_version == null ? t("followLatest") : t("fixedVersion", { version: task.target.workflow_version })}</span>
              <span>{at ? t("nextRun", { time: format(at) }) : t("noNextRun")}</span>
            </li>
          );
        })}
      </ul>
      <Link href="/scheduled" className="inline-flex min-h-8 items-center text-violet max-sm:min-h-11">{t("openSchedules")}</Link>
    </details>
  );
}

export function PublishScheduleImpact({ workflowId, children }: { workflowId: string; children: ReactNode }) {
  const t = useTranslations("wf.schedule");
  const { config, tasks } = useWorkflowSchedule(workflowId);
  const followers = tasks.filter((task) => task.target.workflow_version == null);
  return (
    <>
      {config === undefined ? (
        <p role="status" className="text-xs text-muted">{t("checking")}</p>
      ) : config === null ? (
        <p role="status" className="text-xs text-orange">{t("impactUnavailable")}</p>
      ) : followers.length > 0 ? (
        <div role="status" className="min-w-0 space-y-1 rounded-md border border-orange/40 bg-orange/[0.06] px-2 py-1.5 text-xs text-orange">
          <p>{t("publishImpact", { count: followers.length })}</p>
          <ul className="max-h-24 list-disc overflow-y-auto pl-4">
            {followers.map((task) => <li key={task.id} className="break-words">{task.name}</li>)}
          </ul>
        </div>
      ) : null}
      <fieldset className="contents" disabled={config === undefined}>{children}</fieldset>
    </>
  );
}
