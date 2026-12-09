"use client";

// 任务编辑模态（scheduled-tasks-design.md §3.2）。交互对齐 GoalEditor：
// 目标类型分段控件 [💬 Prompt | ⚡ Workflow] → 对应字段；计划四选一分段控件。
// workflow 输入表单直接复用 ContextEditor（按配方 context.schema 渲染、
// initial 预填），保存值落 target.context_override；必填缺失不可保存。
// 间隔下限 5 分钟（§10 决议 2，前端侧校验；API 侧再校）。

import { useEffect, useMemo, useState } from "react";
import { useTranslations } from "next-intl";
import { useGinno } from "@/lib/store";
import * as api from "@/lib/runtime";
import type { SchedulePlan, ScheduleTask, ScheduleTarget } from "@/lib/types";
import { ContextEditor } from "@/components/workflow/ContextEditor";
import { WEEKDAY_KEYS, weeklyDays } from "./shared";

type ScheduleKind = SchedulePlan["kind"];

const pad = (n: number) => String(n).padStart(2, "0");

/** 现在往后的默认单次时间（明天同一时刻），datetime-local 需要本地 "YYYY-MM-DDTHH:mm"。 */
function defaultOnce(): string {
  const d = new Date(Date.now() + 86400000);
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

export function TaskEditor({
  initial,
  onClose,
  onSaved,
}: {
  /** null = 新建。 */
  initial: ScheduleTask | null;
  onClose: () => void;
  onSaved: () => void;
}) {
  const g = useGinno();
  const tr = useTranslations("sched");
  const [name, setName] = useState(initial?.name ?? "");
  const [targetType, setTargetType] = useState<"prompt" | "workflow">(initial?.target.type ?? "prompt");
  const [prompt, setPrompt] = useState(
    initial?.target.type === "prompt" ? initial.target.prompt : "",
  );
  const [agentId, setAgentId] = useState(
    initial?.target.type === "prompt" ? initial.target.agent_id ?? g.agents[0]?.id ?? "" : g.agents[0]?.id ?? "",
  );
  // 无项目列表接口（runtime 只用 "default"）——文本输入，默认当前项目。
  const [projectSlug, setProjectSlug] = useState(
    initial?.target.type === "prompt" ? initial.target.project_slug ?? "default" : "default",
  );
  const [workflowId, setWorkflowId] = useState(
    initial?.target.type === "workflow" ? initial.target.workflow_id : "",
  );
  const [version, setVersion] = useState(
    initial?.target.type === "workflow" ? initial.target.workflow_version ?? null : null,
  );
  const [history, setHistory] = useState<{ id: string; versions: number[] | null }>();
  const [snapshot, setSnapshot] = useState<{
    id: string; version: number; dsl: Record<string, unknown> | null;
  }>();
  const [invalidInputs, setInvalidInputs] = useState<string[]>([]);
  const [contextOverride, setContextOverride] = useState<Record<string, unknown>>(
    initial?.target.type === "workflow" ? initial.target.context_override ?? {} : {},
  );

  // ---- 计划 ----
  const [inputSeed, setInputSeed] = useState(contextOverride);
  const [kind, setKind] = useState<ScheduleKind>(initial?.schedule.kind ?? "daily");
  const [intervalMinutes, setIntervalMinutes] = useState(
    initial?.schedule.kind === "interval" ? initial.schedule.minutes : 30,
  );
  // 间隔的显示单位（分钟/小时）；intervalMinutes 始终是分钟真值。
  const [intervalUnit, setIntervalUnit] = useState<"m" | "h">(
    initial?.schedule.kind === "interval" && initial.schedule.minutes % 60 === 0 ? "h" : "m",
  );
  const [dailyAt, setDailyAt] = useState(initial?.schedule.kind === "daily" ? initial.schedule.at : "09:30");
  // weekly 多选（0=周日，契约同后端）；新建默认周一。
  const [weeklyWeekdays, setWeeklyWeekdays] = useState<number[]>(
    initial?.schedule.kind === "weekly" ? weeklyDays(initial.schedule) : [1],
  );
  const [weeklyAt, setWeeklyAt] = useState(initial?.schedule.kind === "weekly" ? initial.schedule.at : "18:00");
  const [onceAt, setOnceAt] = useState(
    initial?.schedule.kind === "once" ? initial.schedule.at.slice(0, 16) : defaultOnce(),
  );

  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // ---- 任务级模型覆盖（仅 prompt 目标；""=跟随 agent/全局默认）----
  // 选择值编码为 "pid::model"，避免与模型名里的分隔符歧义。
  const [modelPick, setModelPick] = useState(
    initial?.model ? `${initial.model.provider}::${initial.model.model}` : "",
  );
  // 任务级思考档位覆盖（thinking-effort-design §9 P1）：拉起的影子会话用该
  // 档位创建；""/auto = 跟随 agent 默认链。仅 prompt 目标生效。
  const [effortPick, setEffortPick] = useState(
    initial?.thinking_effort && initial.thinking_effort !== "auto"
      ? initial.thinking_effort
      : "",
  );
  // 与 AgentsSettings/chat 模型 chip 同一套枚举：enabled provider × models[]
  //（缺省回落 default_model）。
  const modelGroups = useMemo(
    () =>
      Object.entries(g.providers)
        .filter(([, p]) => p.enabled)
        .map(([pid, p]) => ({
          pid,
          name: p.name || pid,
          models: (
            Array.isArray(p.models) && p.models.length
              ? p.models
              : [p.default_model || p.model || ""]
          ).filter((m): m is string => !!m),
        })),
    [g.providers],
  );
  // 已存模型不在当前列表（provider 禁用/模型改名）→ 合成 option，不静默重置。
  const knownModelValues = new Set(modelGroups.flatMap((grp) => grp.models.map((m) => `${grp.pid}::${m}`)));
  const staleModel =
    initial?.model && !knownModelValues.has(`${initial.model.provider}::${initial.model.model}`)
      ? initial.model
      : null;

  const wf = g.workflows.find((w) => w.id === workflowId) ?? null;
  // 编辑中的任务原指向的配方 id（判别联合先拆开，回调里要用）。
  const initialWfId = initial?.target.type === "workflow" ? initial.target.workflow_id : null;
  useEffect(() => {
    if (targetType !== "workflow" || !workflowId) return;
    const id = workflowId;
    let active = true;
    api.listWorkflowVersions(id).then(
      (result) => {
        if (active) setHistory({ id, versions: result.ok ? result.versions.map((item) => item.version).reverse() : null });
      },
      () => { if (active) setHistory({ id, versions: null }); },
    );
    return () => { active = false; };
  }, [targetType, workflowId, wf?.version]);

  useEffect(() => {
    if (targetType !== "workflow" || !workflowId || version === null) return;
    let active = true;
    api.getWorkflowVersion(workflowId, version).then(
      ({ dsl }) => { if (active) setSnapshot({ id: workflowId, version, dsl }); },
      () => { if (active) setSnapshot({ id: workflowId, version, dsl: null }); },
    );
    return () => { active = false; };
  }, [targetType, workflowId, version]);

  const selectedSnapshot = snapshot?.id === workflowId && snapshot.version === version ? snapshot : undefined;
  const selectedHistory = history?.id === workflowId ? history : undefined;
  const versions = selectedHistory?.versions ?? [];
  const dsl = (version === null ? wf?.dsl : selectedSnapshot?.dsl) as
    | Parameters<typeof ContextEditor>[0]["dsl"]
    | undefined;
  const initialInputs = dsl?.context?.initial;
  const requiredKeys = dsl?.context?.schema?.required ?? [];
  const schemaProps = dsl?.context?.schema?.properties;

  const buildSchedule = (): SchedulePlan | { error: string } => {
    switch (kind) {
      case "interval": {
        const m = Number(intervalMinutes);
        if (!Number.isFinite(m) || m < 5) return { error: tr("editor.errMinInterval") };
        return { kind: "interval", minutes: Math.round(m) };
      }
      case "daily":
        if (!dailyAt) return { error: tr("editor.errPickDaily") };
        return { kind: "daily", at: dailyAt };
      case "weekly":
        if (!weeklyAt) return { error: tr("editor.errPickWeekly") };
        if (!weeklyWeekdays.length) return { error: tr("editor.errPickWeeklyDay") };
        return { kind: "weekly", weekdays: [...weeklyWeekdays].sort((a, b) => a - b), at: weeklyAt };
      case "once": {
        if (!onceAt) return { error: tr("editor.errPickOnce") };
        // datetime-local 给 "YYYY-MM-DDTHH:mm"；契约是本地时间 "…THH:mm:ss"。
        return { kind: "once", at: onceAt.length === 16 ? `${onceAt}:00` : onceAt };
      }
    }
  };

  const save = async () => {
    setError(null);
    if (!name.trim()) return setError(tr("editor.errNameRequired"));
    let target: ScheduleTarget;
    if (targetType === "prompt") {
      if (!prompt.trim()) return setError(tr("editor.errPromptRequired"));
      target = {
        type: "prompt",
        prompt: prompt.trim(),
        agent_id: agentId || null,
        project_slug: projectSlug.trim() || "default",
      };
    } else {
      if (!workflowId) return setError(tr("editor.errPickWorkflow"));
      if (version !== null && !dsl) return setError(tr("editor.versionUnavailable", { version }));
      if (invalidInputs.length) return setError(tr("editor.invalidWorkflowInput"));
      // 必填输入缺失 → 不可保存（§3.2；配方后续被改出必填项时到点由 runtime 记
      // error("missing_input")，这里只拦编辑当下的缺失）。
      for (const k of requiredKeys) {
        const v = Object.hasOwn(contextOverride, k) ? contextOverride[k] : initialInputs?.[k];
        if (v == null || (typeof v === "string" && !v.trim())) {
          return setError(tr("editor.errInputRequired", { key: k }));
        }
      }
      target = { type: "workflow", workflow_id: workflowId, context_override: contextOverride };
      if (version !== null) target.workflow_version = version;
    }
    const plan = buildSchedule();
    if ("error" in plan) return setError(plan.error);

    // 模型覆盖显式随 body 提交（PATCH 时 null = 清除；省略会沿用旧值）。
    // workflow 目标不生效，统一 null 清掉可能的残留。
    const sep = modelPick.indexOf("::");
    const model =
      targetType === "prompt" && sep > 0
        ? { provider: modelPick.slice(0, sep), model: modelPick.slice(sep + 2) }
        : null;
    // 思考档位显式随 body 提交（PATCH 语义同 model）；workflow 目标不生效，
    // 统一回 auto 清残留。
    const thinking_effort = (
      targetType === "prompt" && effortPick ? effortPick : "auto"
    ) as import("@/lib/types").ScheduleTask["thinking_effort"];

    setBusy(true);
    try {
      const body = {
        name: name.trim(),
        target,
        schedule: plan,
        enabled: initial?.enabled ?? true,
        model,
        thinking_effort,
      };
      const r = initial
        ? await api.patchScheduleTask(initial.id, body)
        : await api.createScheduleTask(body);
      onSaved();
      onClose();
    } catch (e) {
      // jsonStrict（schedule-integrity）：4xx/5xx 抛 Error(detail)——间隔<5、
      // 必填缺失等服务端校验信息直接展示；网络层失败显示不可达文案。
      const msg = e instanceof Error && e.message && !(e instanceof TypeError) ? e.message : "";
      setError(msg || tr("editor.errUnreachable"));
    } finally {
      setBusy(false);
    }
  };

  const segBtn = (active: boolean) =>
    `rounded-md px-2.5 py-1 text-xs transition-colors ${
      active ? "bg-violet/20 text-violet" : "text-muted hover:text-txt"
    }`;

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4"
      onMouseDown={onClose}
      role="dialog"
      aria-modal="true"
      aria-label={tr("editor.aria")}
    >
      <div
        className="max-h-[90vh] w-full max-w-lg overflow-y-auto rounded-xl border bg-card p-4 shadow-2xl"
        style={{ borderColor: "rgb(var(--line))" }}
        onMouseDown={(e) => e.stopPropagation()}
      >
        <div className="text-sm font-semibold text-txt">{initial ? tr("editor.editTitle") : tr("editor.newTitle")}</div>

        {/* 目标类型分段控件（模态第一项，§3.2） */}
        <div className="mt-3">
          <div className="field-label">{tr("editor.targetType")}</div>
          <div className="inline-flex rounded-lg border border-line bg-base/40 p-0.5">
            <button className={segBtn(targetType === "prompt")} onClick={() => setTargetType("prompt")}>
              {tr("editor.targetPrompt")}
            </button>
            <button
              className={segBtn(targetType === "workflow")}
              onClick={() => {
                if (targetType === "workflow") return;
                setTargetType("workflow");
                setInputSeed(contextOverride);
                setInvalidInputs([]);
              }}
            >
              {tr("editor.targetWorkflow")}
            </button>
          </div>
        </div>

        <div className="mt-3">
          <div className="field-label">{tr("editor.name")}</div>
          <input
            className="field"
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder={tr("editor.namePlaceholder")}
          />
        </div>

        {targetType === "prompt" ? (
          <>
            <div className="mt-3">
              <div className="field-label">{tr("editor.promptLabel")}</div>
              <textarea
                className="field"
                rows={4}
                value={prompt}
                onChange={(e) => setPrompt(e.target.value)}
                placeholder={tr("editor.promptPlaceholder")}
              />
            </div>
            <div className="mt-3 grid grid-cols-2 gap-3">
              <div>
                <div className="field-label">{tr("editor.agent")}</div>
                <select className="field" value={agentId} onChange={(e) => setAgentId(e.target.value)}>
                  {g.agents.map((a) => (
                    <option key={a.id} value={a.id}>
                      {a.name}
                    </option>
                  ))}
                </select>
              </div>
              <div>
                <div className="field-label">{tr("editor.project")}</div>
                <input
                  className="field"
                  value={projectSlug}
                  onChange={(e) => setProjectSlug(e.target.value)}
                  placeholder={tr("editor.projectPlaceholder")}
                />
              </div>
            </div>
            <div className="mt-3 grid grid-cols-2 gap-2">
              <div>
                <div className="field-label">{tr("editor.model")}</div>
                <select className="field" value={modelPick} onChange={(e) => setModelPick(e.target.value)}>
                  <option value="">{tr("editor.modelDefault")}</option>
                  {modelGroups.map((grp) => (
                    <optgroup key={grp.pid} label={grp.name}>
                      {grp.models.map((m) => (
                        <option key={`${grp.pid}::${m}`} value={`${grp.pid}::${m}`}>
                          {m}
                        </option>
                      ))}
                    </optgroup>
                  ))}
                  {staleModel && (
                    <option value={`${staleModel.provider}::${staleModel.model}`}>
                      {staleModel.provider} / {staleModel.model}
                    </option>
                  )}
                </select>
              </div>
              <div>
                <div className="field-label">{tr("editor.thinking")}</div>
                <select className="field" value={effortPick} onChange={(e) => setEffortPick(e.target.value)}>
                  <option value="">{tr("editor.thinkingAuto")}</option>
                  <option value="off">{tr("editor.thinkingOff")}</option>
                  <option value="low">{tr("editor.thinkingLow")}</option>
                  <option value="medium">{tr("editor.thinkingMedium")}</option>
                  <option value="high">{tr("editor.thinkingHigh")}</option>
                </select>
              </div>
            </div>
          </>
        ) : (
          <>
            <div className="mt-3">
              <label className="field-label" htmlFor="schedule-workflow">{tr("editor.workflow")}</label>
              <select
                className="field"
                id="schedule-workflow"
                value={workflowId}
                onChange={(e) => {
                  setWorkflowId(e.target.value);
                  setVersion(null);
                  setSnapshot(undefined);
                  setInvalidInputs([]);
                  setContextOverride({}); // 换配方清掉旧输入，表单按新 initial 预填
                  setInputSeed({});
                }}
              >
                <option value="">{tr("editor.workflowPlaceholder")}</option>
                {workflowId && !wf && <option value={workflowId}>{workflowId}</option>}
                {g.workflows.map((w) => (
                  <option key={w.id} value={w.id}>
                    {w.name}
                    {w.version ? ` v${w.version}` : ""}
                  </option>
                ))}
              </select>
              {/* 配方在列表中找不到（任务指向已删除配方）仍允许保存——触发时由
                  runtime 记 error("workflow_missing")（§3.2）。 */}
              {initialWfId && !g.workflows.some((w) => w.id === initialWfId) && (
                  <div className="mt-1 text-[11px] text-red">
                    {tr("editor.wfDeletedWarn")}
                  </div>
                )}
            </div>
            {workflowId && (
              <div className="mt-3">
                <label className="field-label" htmlFor="schedule-workflow-version">{tr("editor.versionPolicy")}</label>
                <select
                  id="schedule-workflow-version"
                  className="field"
                  value={version ?? "latest"}
                  onChange={(e) => {
                    setVersion(e.target.value === "latest" ? null : Number(e.target.value));
                    setInputSeed(contextOverride);
                    setSnapshot(undefined);
                    setInvalidInputs([]);
                    setError(null);
                  }}
                >
                  <option value="latest">{tr("editor.followLatest")}</option>
                  {version !== null && !versions.includes(version) && (
                    <option value={version}>{tr("editor.fixedVersion", { version })}</option>
                  )}
                  {versions.map((item) => (
                    <option key={item} value={item}>{tr("editor.fixedVersion", { version: item })}</option>
                  ))}
                </select>
                {version !== null && !selectedSnapshot ? (
                  <p role="status" className="mt-1 text-xs text-muted">{tr("editor.loadingVersions")}</p>
                ) : version !== null && !dsl ? (
                  <p role="alert" className="mt-1 text-xs text-red">{tr("editor.versionUnavailable", { version })}</p>
                ) : wf && !selectedHistory ? (
                  <p role="status" className="mt-1 text-xs text-muted">{tr("editor.loadingVersions")}</p>
                ) : selectedHistory?.versions === null ? (
                  <p role="alert" className="mt-1 text-xs text-red">{tr("editor.versionListUnavailable")}</p>
                ) : null}
              </div>
            )}
            {dsl && (version !== null || (schemaProps && Object.keys(schemaProps).length > 0)) && (
              <div className="mt-3 rounded-lg border border-line bg-base/30 p-2.5">
                <ContextEditor
                  key={`${workflowId}:${version ?? wf?.version}`}
                  dsl={dsl}
                  initialOverride={inputSeed}
                  onChange={setContextOverride}
                  onValidityChange={version === null ? undefined : (field, valid) => {
                    setInvalidInputs((keys) => field === null ? [] : valid
                      ? keys.filter((key) => key !== field) : [...new Set([...keys, field])]);
                  }}
                />
                <div className="mt-1 text-[10px] text-faint">{tr("editor.inputNote")}</div>
              </div>
            )}
          </>
        )}

        {/* 计划四选一分段控件 */}
        <div className="mt-3">
          <div className="field-label">{tr("editor.schedule")}</div>
          <div className="flex flex-wrap items-center gap-2">
            <div className="inline-flex flex-wrap rounded-lg border border-line bg-base/40 p-0.5">
              {(
                [
                  ["interval", tr("editor.kindInterval")],
                  ["daily", tr("editor.kindDaily")],
                  ["weekly", tr("editor.kindWeekly")],
                  ["once", tr("editor.kindOnce")],
                ] as Array<[ScheduleKind, string]>
              ).map(([k, label]) => (
                <button key={k} className={segBtn(kind === k)} onClick={() => setKind(k)}>
                  {label}
                </button>
              ))}
            </div>
            {kind === "interval" && (
              <span className="flex items-center gap-1.5 text-xs text-muted">
                {tr("editor.every")}
                <input
                  type="number"
                  min={intervalUnit === "h" ? 1 : 5}
                  className="field w-20 px-2 py-1"
                  value={intervalUnit === "h" ? intervalMinutes / 60 : intervalMinutes}
                  onChange={(e) => {
                    const v = Number(e.target.value);
                    if (!Number.isFinite(v)) return;
                    setIntervalMinutes(intervalUnit === "h" ? Math.max(60, Math.round(v) * 60) : Math.max(5, Math.round(v)));
                  }}
                />
                <select
                  className="field w-20 px-1 py-1"
                  value={intervalUnit}
                  onChange={(e) => {
                    const unit = e.target.value as "m" | "h";
                    setIntervalUnit(unit);
                    // 切单位时把真值归一到合法档位（小时 ≥1h、分钟 ≥5m）。
                    setIntervalMinutes((prev) =>
                      unit === "h" ? Math.max(60, Math.round(prev / 60) * 60) : Math.max(5, prev % 60 || 5),
                    );
                  }}
                >
                  <option value="m">{tr("editor.unitMin")}</option>
                  <option value="h">{tr("editor.unitHour")}</option>
                </select>
              </span>
            )}
            {kind === "daily" && (
              <input
                type="time"
                className="field w-32 px-2 py-1"
                value={dailyAt}
                onChange={(e) => setDailyAt(e.target.value)}
              />
            )}
            {kind === "weekly" && (
              <span className="flex flex-wrap items-center gap-1.5 text-xs text-muted">
                {tr("editor.on")}
                {WEEKDAY_KEYS.map((k, i) => {
                  const on = weeklyWeekdays.includes(i);
                  return (
                    <button
                      key={k}
                      type="button"
                      aria-pressed={on}
                      onClick={() =>
                        setWeeklyWeekdays(
                          on ? weeklyWeekdays.filter((d) => d !== i) : [...weeklyWeekdays, i],
                        )
                      }
                      className={`rounded-md border px-1.5 py-1 transition-colors ${
                        on
                          ? "border-violet bg-violet/20 text-violet"
                          : "border-line text-muted hover:text-txt"
                      }`}
                    >
                      {tr(`weekday.${k}`)}
                    </button>
                  );
                })}
                <input
                  type="time"
                  className="field w-28 px-2 py-1"
                  value={weeklyAt}
                  onChange={(e) => setWeeklyAt(e.target.value)}
                />
              </span>
            )}
            {kind === "once" && (
              <input
                type="datetime-local"
                className="field w-56 px-2 py-1"
                value={onceAt}
                onChange={(e) => setOnceAt(e.target.value)}
              />
            )}
          </div>
          {kind === "interval" && (
            <div className="mt-1 text-[10px] text-faint">{tr("editor.minIntervalHint")}</div>
          )}
        </div>

        {error && <div className="selectable mt-3 rounded-lg border border-red/40 bg-red/10 px-3 py-2 text-xs text-red">{error}</div>}

        <div className="mt-4 flex justify-end gap-2">
          <button
            onClick={onClose}
            className="rounded-lg border border-line2 px-3 py-1.5 text-xs text-muted hover:text-txt"
          >
            {tr("editor.cancel")}
          </button>
          <button
            disabled={busy || (targetType === "workflow" && version !== null && !dsl)}
            onClick={save}
            className="rounded-lg bg-violet px-3 py-1.5 text-xs font-medium text-white disabled:opacity-40"
          >
            {busy ? tr("editor.saving") : tr("editor.save")}
          </button>
        </div>
      </div>
    </div>
  );
}
