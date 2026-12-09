"use client";

import { useEffect, useMemo, useRef, useState, type SetStateAction } from "react";
import Link from "next/link";
import { Loader2, Play } from "lucide-react";
import { useTranslations } from "next-intl";
import { useGinno } from "@/lib/store";
import * as api from "@/lib/runtime";
import type { WorkflowDef, WorkflowRun } from "@/lib/types";
import { useTriggerFeedback } from "@/lib/useTriggerFeedback";
import { WorkflowScheduleSummary } from "../WorkflowSchedule";
import { StudioCanvas } from "./StudioCanvas";
import { StudioSessionActions, type StudioSessionAction } from "./StudioSessionActions";
import { StudioLeftRail } from "./StudioLeftRail";
import { NodeInspector, type NodeDraft } from "./NodeInspector";
import { WorkflowPane } from "./WorkflowPane";
import { RunConfirmation } from "./RunConfirmation";
import { LatestRunSummary } from "./LatestRunSummary";
import { RunObserver } from "./RunObserver";
import { RunListColumn } from "./RunListColumn";
import { RunMiniDag } from "./RunMiniDag";
import { RunRightPane } from "./RunRightPane";
import { SupervisorConsole } from "./SupervisorConsole";
import { VersionsTab } from "./VersionsTab";
import { DevSessionDrawer } from "./DevSessionDrawer";
import { ImportFromSessionModal } from "./ImportFromSessionModal";
import { useRunInspector } from "./useRunInspector";
import { useStudioState, type StudioTab } from "./useStudioState";
import { PanelResizer, usePanelWidth } from "./PanelResizer";

// Resizable panel bounds. Defaults mirror the Tailwind fallback classes so a
// double-click on a handle lands back on the stock layout.
const RAIL = { def: 236, min: 180, max: 380 };
const ASIDE = { def: 326, min: 280, max: 520 };
const RUNLIST = { def: 224, min: 176, max: 400 };

/** 顶部页签：value 为 wf.studio.* 下的 key（label 随渲染取译）。 */
const TABS: Array<[StudioTab, "tabDesign" | "tabRun" | "tabSup" | "tabVersions"]> = [
  ["design", "tabDesign"],
  ["run", "tabRun"],
  ["sup", "tabSup"],
  ["versions", "tabVersions"],
];

const EMPTY_RUNS: WorkflowRun[] = [];

type DagNode = Record<string, unknown> & { id: string; type: string };

/**
 * The Studio (design B): a three-pane workspace where the workflow — not the
 * conversation — is the primary object.
 *
 *   left   recipes + decision inbox    (runs live in the 运行 tab since 方案B 打磨)
 *   centre canvas / run observer (run list + mini-DAG + steps/timeline) / versions
 *   right  node inspector / run context / recipe meta
 *
 * Selection lives in the URL hash (see useStudioState) so a chat deep link or
 * a reload lands back where you were.
 */
export function StudioShell() {
  const g = useGinno();
  const studio = useStudioState();
  const { state } = studio;
  const t = useTranslations("wf.studio");
  const tConfirm = useTranslations("wf.runConfirm");
  const tRail = useTranslations("wf.rail");
  const tImport = useTranslations("wf.import");

  const workflows = g.workflows;
  const wf = workflows.find((w) => w.id === state.wfId) ?? null;
  const workflowId = wf?.id;

  // Default to the first recipe once the store has loaded — but NEVER while
  // a deep link's restore is pending (the dispatch commits a tick later; this
  // fallback ran in the same commit and clobbered it —「每次都跳到 rewrite」).
  useEffect(() => {
    if (!state.wfId && studio.hasDeepLink()) return;
    if (!wf && workflows[0]) studio.selectWorkflow(workflows[0].id);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [workflows, state.wfId, wf]);

  // Runs of the selected recipe, via the filtered endpoint. Re-fetch whenever
  // the store sees one of them change, so the 运行 tab's run column tracks
  // status without polling the whole collection itself.
  const scope = useMemo(() => ({ workflowId }), [workflowId]);
  const [runList, setRunList] = useState<{
    scope: typeof scope;
    runs: WorkflowRun[];
    status: "loading" | "ready" | "error";
  } | null>(null);
  const [listRevision, setListRevision] = useState(0);
  const runSig = useMemo(
    () =>
      g.workflowRuns
        .filter((r) => r.workflow_id === workflowId)
        .map((r) => `${r.id}:${r.status}:${r.updated}:${r.pending_interrupt?.kind ?? ""}`)
        .join("|"),
    [g.workflowRuns, workflowId],
  );
  useEffect(() => {
    if (!workflowId) return;
    let alive = true;
    setRunList((previous) => ({
      scope,
      runs: previous?.scope === scope ? previous.runs : EMPTY_RUNS,
      status: "loading",
    }));
    api.listWorkflowRuns({ workflow_id: workflowId })
      .then((result) => {
        if (!alive) return;
        if (!Array.isArray(result)) throw new Error("Invalid run list");
        setRunList({ scope, runs: result.filter((r) => r.workflow_id === workflowId), status: "ready" });
      })
      .catch(() => {
        if (alive) setRunList({ scope, runs: EMPTY_RUNS, status: "error" });
      });
    return () => { alive = false; };
  }, [workflowId, scope, runSig, listRevision]);
  const currentList = runList?.scope === scope ? runList : null;
  const runs = currentList?.runs ?? EMPTY_RUNS;
  const runsLoading = !currentList || currentList.status === "loading";
  const runsError = currentList?.status === "error";

  const { run, events, nodeStatus, nodeStats, refresh, live, loading, unavailable } =
    useRunInspector(workflowId ? state.runId : null, workflowId);
  const latestRun = run && run.id === runs[0]?.id ? run : runs[0];
  const { selectRun } = studio;
  const selectListRun = (id: string) => {
    if (workflowId && runs.some((r) => r.id === id)) selectRun(workflowId, id);
  };
  const followRun = (next: WorkflowRun) => {
    if (run && next.workflow_id === run.workflow_id) selectRun(run.workflow_id, next.id, { fromRun: run.id });
  };

  const reloadRuns = () => {
    void g.reloadWorkflowRuns();
    void refresh();
  };

  // Decision inbox (design B §8.5): paused runs across ALL recipes awaiting a
  // human decision. Re-fetched whenever any paused run's interrupt state moves.
  const [inbox, setInbox] = useState<WorkflowRun[]>([]);
  const inboxSig = useMemo(
    () =>
      g.workflowRuns
        .filter((r) => r.status === "paused")
        .map((r) => `${r.id}:${r.pending_interrupt?.kind || ""}`)
        .join("|"),
    [g.workflowRuns],
  );
  useEffect(() => {
    let alive = true;
    api
      .listWorkflowRuns({ supervisor_pending: true })
      .then((r) => alive && setInbox(r))
      .catch(() => {});
    return () => {
      alive = false;
    };
  }, [inboxSig]);

  // Entering the 运行 tab with nothing selected lands on the newest run.
  useEffect(() => {
    if (workflowId && state.tab === "run" && !state.runId && !runsLoading && runs[0]) {
      selectRun(workflowId, runs[0].id);
    }
  }, [state.tab, state.runId, runs, runsLoading, workflowId, selectRun]);

  const fb = useTriggerFeedback();
  const [runTarget, setRunTarget] = useState<{
    scope: typeof scope; workflow: WorkflowDef; initialOverride?: Record<string, unknown>;
  } | null>(null);
  const [asideOpen, setAsideOpen] = useState(false);
  // DAG panel height: persisted, drag to grow. >150px renders the REAL
  // zoomable canvas (设计一致：滚轮缩放/平移/适配)；default 170 opens there;
  // shrink below 150 for the compact one-row strip.
  const DEFAULT_DAG_H = 170;
  const [dagH, setDagH] = usePanelWidth("ginno:studio-minidag-h", DEFAULT_DAG_H, 64, 360);

  // Draggable panel widths (persisted per browser; inline style overrides the
  // Tailwind w-* classes, which remain the SSR/no-JS fallback).
  const [railW, setRailW] = usePanelWidth("ginno:studio-rail-w", RAIL.def, RAIL.min, RAIL.max);
  const [inspW, setInspW] = usePanelWidth("ginno:studio-insp-w", ASIDE.def, ASIDE.min, ASIDE.max);
  const [runListW, setRunListW] = usePanelWidth("ginno:studio-runlist-w", RUNLIST.def, RUNLIST.min, RUNLIST.max);

  useEffect(() => {
    setRunTarget((target) => target?.scope === scope ? target : null);
  }, [scope]);

  const [sessionAction, setSessionAction] = useState<{ scope: typeof scope; action: StudioSessionAction } | null>(null);
  const activeSessionAction = sessionAction?.scope === scope ? sessionAction.action : null;
  const actionTrigger = useRef<HTMLButtonElement | null>(null);
  const openSessionAction = (action: StudioSessionAction, trigger: HTMLButtonElement) => {
    actionTrigger.current = trigger;
    setSessionAction({ scope, action });
  };
  const closeSessionAction = () => {
    setSessionAction(null);
    actionTrigger.current?.focus();
  };
  const [importNotice, setImportNotice] = useState<string | null>(null);
  useEffect(() => {
    if (!importNotice) return;
    const t = setTimeout(() => setImportNotice(null), 6000);
    return () => clearTimeout(t);
  }, [importNotice]);

  const node = useMemo(() => {
    const nodes = ((wf?.dsl as { nodes?: DagNode[] } | undefined)?.nodes || []) as DagNode[];
    return nodes.find((n) => n.id === state.nodeId) || null;
  }, [wf?.dsl, state.nodeId]);

  const [nodeDrafts, setNodeDrafts] = useState<Record<string, NodeDraft>>({});
  const draftKey = JSON.stringify([workflowId, node?.id]);
  const setNodeDraft = (update: SetStateAction<NodeDraft | undefined>) => {
    setNodeDrafts((previous) => {
      const current: NodeDraft | undefined = previous[draftKey];
      const next = typeof update === "function" ? update(current) : update;
      if (next === current) return previous;
      const drafts = { ...previous };
      if (next) drafts[draftKey] = next;
      else delete drafts[draftKey];
      return drafts;
    });
  };

  const importDialog = activeSessionAction === "import" && (
    <ImportFromSessionModal wf={wf ?? undefined} onClose={closeSessionAction} onDone={setImportNotice} />
  );

  if (!wf) {
    return (
      <div className="flex min-w-0 flex-1 flex-col items-center justify-center gap-3 px-4 text-center text-sm text-muted">
        {g.ready && !workflows.length && (
          <>
            <p>{t("empty")}</p>
            <div className="flex flex-wrap justify-center gap-2">
              <Link href="/settings/agents/workflows" className="btn-press flex min-h-11 items-center rounded-md bg-violet px-3 text-xs font-medium text-white hover:opacity-90">
                {t("createWorkflow")}
              </Link>
              <button type="button" onClick={(event) => openSessionAction("import", event.currentTarget)} className="btn-press min-h-11 rounded-md border border-line2 px-3 text-xs text-txt hover:bg-card2">
                {tImport("title")}
              </button>
            </div>
            {importDialog}
          </>
        )}
      </div>
    );
  }

  // Below xl the app's own sidebar + rail leave the centre too narrow for a
  // third column, so the inspector becomes an overlay drawer there.
  const wideEnough = () =>
    typeof window === "undefined" || window.matchMedia("(min-width: 1280px)").matches;

  const retryRunList = () => setListRevision((n) => n + 1);
  const runPlaceholder = loading || unavailable ? (
    <div role="status" className="flex items-center gap-1.5 rounded-md border border-line px-2.5 py-2 text-xs text-muted">
      {loading && <Loader2 aria-hidden="true" className="h-3 w-3 shrink-0 motion-safe:animate-spin" />}
      {t(loading ? "loadingRun" : "unavailableRun")}
    </div>
  ) : null;

  const asideContent = (
    <>
      {state.tab === "design" &&
        (node ? (
          <NodeInspector
            key={draftKey}
            wf={wf}
            node={node}
            status={nodeStatus[node.id]}
            stat={nodeStats[node.id]}
            savedDraft={nodeDrafts[draftKey]}
            setSavedDraft={setNodeDraft}
            onSaved={async () => {
              void g.reloadWorkflowRuns();
              await g.reloadWorkflows();
            }}
            onConflict={() => void g.reloadWorkflows()}
          />
        ) : (
          <WorkflowPane key={`${wf.id}:${wf.version}`} wf={wf} />
        ))}
      {(state.tab === "run" || state.tab === "sup") && (
        (runPlaceholder ?? <RunRightPane key={run?.id} run={run} events={events} onChanged={reloadRuns} />)
      )}
      {state.tab === "versions" && (
        <div className="space-y-2 text-[11px] text-muted">
          <div className="text-[12.5px] font-semibold text-txt">{t("aboutVersions")}</div>
          <p>
            {t("versionsP1a")}
            <b>{t("immutable")}</b>
            {t("versionsP1b")}
          </p>
          <p className="text-faint">{t("versionsP2", { version: wf.version ?? 1 })}</p>
        </div>
      )}
    </>
  );

  const selectWorkflow = (id: string) => {
    studio.selectWorkflow(id);
    studio.setTab("design");
  };
  const openDecision = (wfId: string, runId: string) => {
    studio.selectWorkflow(wfId);
    selectRun(wfId, runId, { openTab: true });
  };

  return (
    <div className="flex min-h-0 min-w-0 flex-1">
      <div className="hidden shrink-0 lg:block" style={{ width: railW }}>
        <StudioLeftRail
          workflows={workflows}
          inbox={inbox}
          selWfId={wf.id}
          selRunId={state.runId}
          onSelectWorkflow={selectWorkflow}
          onOpenDecision={openDecision}
        />
      </div>
      <PanelResizer
        ariaLabel={t("resizeRail")}
        onDrag={(dx) => setRailW((w) => w + dx)}
        onReset={() => setRailW(RAIL.def)}
        className="hidden lg:block"
      />

      <div className="flex min-w-0 flex-1 flex-col">
        <div className="flex flex-wrap items-center gap-2 border-b border-line bg-panel px-3 py-2">
          <div className="flex min-w-0 max-w-full items-center gap-2 max-lg:w-full">
            <span className="hidden min-w-0 truncate text-[13px] font-semibold text-txt lg:block">{wf.name}</span>
            <select
              aria-label={tRail("workflows")}
              className="field min-h-11 min-w-0 flex-1 text-sm lg:hidden"
              value={`workflow:${wf.id}`}
              onChange={(event) => {
                const value = event.currentTarget.value;
                const decision = inbox.find((item) => value === `decision:${item.id}`);
                if (decision) openDecision(decision.workflow_id, decision.id);
                else selectWorkflow(value.slice("workflow:".length));
              }}
            >
              {workflows.map((item) => (
                <option key={item.id} value={`workflow:${item.id}`}>{item.name}</option>
              ))}
              {inbox.length > 0 && (
                <optgroup label={tRail("inbox")}>
                  {inbox.map((item) => (
                    <option key={item.id} value={`decision:${item.id}`}>
                      {workflows.find((workflow) => workflow.id === item.workflow_id)?.name ?? item.workflow_id}
                      {` #${item.id.slice(0, 6)}`}
                    </option>
                  ))}
                </optgroup>
              )}
            </select>
            <span className="shrink-0 rounded border border-line2 px-1 font-mono text-[10px] text-faint">
              v{wf.version ?? 1}
            </span>
          </div>
          <div className="flex max-w-full flex-wrap gap-0.5">
            {TABS.map(([k, key]) => (
              <button
                key={k}
                onClick={() => studio.setTab(k)}
                className={`rounded-md px-2.5 py-1 text-[11.5px] transition-colors ${
                  state.tab === k ? "bg-card2 font-medium text-txt" : "text-muted hover:text-txt"
                }`}
              >
                {t(key)}
              </button>
            ))}
          </div>

          <div className="ml-auto flex max-w-full flex-wrap items-center justify-end gap-1.5">
            <button
              onClick={() => setAsideOpen((o) => !o)}
              className="btn-press rounded-md border border-line2 px-2 py-1 text-[11px] text-muted hover:text-txt xl:hidden"
            >
              {t("inspector")}
            </button>
            <StudioSessionActions onOpen={openSessionAction} />
            <button
              onClick={() => setRunTarget({ scope, workflow: wf })}
              className={`btn-press flex items-center gap-1.5 rounded-md bg-violet px-3 py-1 text-[11.5px] font-medium text-white hover:opacity-90 disabled:opacity-50 max-lg:min-h-11 ${fb.animClass}`}
            >
              <Play className="h-3 w-3" />
              {tConfirm("open")}
            </button>
          </div>
        </div>

        <WorkflowScheduleSummary key={wf.id} workflowId={wf.id} />

        <LatestRunSummary
          run={latestRun}
          loading={runsLoading}
          unavailable={runsError}
          onOpen={(latest, approval) => {
            selectRun(wf.id, latest.id, { openTab: true });
            setAsideOpen(approval);
          }}
          onReuse={(initialOverride) => setRunTarget({ scope, workflow: wf, initialOverride })}
        />

        {importNotice && (
          <div className="border-b border-green/30 bg-green/[0.06] px-3 py-1.5 text-[11px] text-green">
            {importNotice}
          </div>
        )}

        <div className="flex min-h-0 flex-1">
          <div className="min-w-0 flex-1 overflow-hidden p-3">
            {state.tab === "design" && (
              <StudioCanvas
                dsl={wf.dsl as never}
                status={nodeStatus}
                selected={state.nodeId}
                onSelect={(id) => {
                  studio.selectNode(id);
                  // narrow window: the drawer is the only way to see the node
                  if (id && !wideEnough()) setAsideOpen(true);
                }}
                posOverrides={state.posOverrides}
                onPosChange={studio.moveNode}
                className="h-full"
              />
            )}
            {state.tab === "run" && (
              <div className="flex h-full min-h-0 gap-3">
                {/* Run list column (≥1024px): recipe-scoped, replaced below
                    that by a horizontal chip strip so the observer keeps width. */}
                <div className="hidden w-56 shrink-0 lg:block" style={{ width: runListW }}>
                  <RunListColumn
                    runs={runs}
                    runsLoading={runsLoading}
                    runsError={runsError}
                    onRetry={retryRunList}
                    selRunId={state.runId}
                    onSelectRun={selectListRun}
                  />
                </div>
                <PanelResizer
                  ariaLabel={t("resizeRunList")}
                  onDrag={(dx) => setRunListW((w) => w + dx)}
                  onReset={() => setRunListW(RUNLIST.def)}
                  className="hidden lg:block"
                />
                <div className="flex min-w-0 flex-1 flex-col gap-2 overflow-y-auto pr-1">
                  <div className="lg:hidden">
                    <RunListColumn
                      variant="strip"
                      runs={runs}
                      runsLoading={runsLoading}
                      runsError={runsError}
                      onRetry={retryRunList}
                      selRunId={state.runId}
                      onSelectRun={selectListRun}
                    />
                  </div>
                  {runPlaceholder ?? (
                    <RunObserver
                      key={run?.id}
                      wf={wf}
                      run={run}
                      events={events}
                      nodeStats={nodeStats}
                      selNode={state.nodeId}
                      onSelectNode={studio.selectNode}
                      onSelectRun={followRun}
                      onChanged={reloadRuns}
                      live={live}
                      miniDag={
                        /* DAG panel height is drag-adjustable (handle below):
                           taller than 120px the strip wraps into rows — the
                           default single-row cap made bigger graphs unreadable. */
                        <>
                          <RunMiniDag
                            dsl={wf.dsl as never}
                            run={run}
                            events={events}
                            selNode={state.nodeId}
                            onSelectNode={studio.selectNode}
                            height={dagH}
                          />
                          <PanelResizer
                            orientation="horizontal"
                            ariaLabel={t("resizeDagH")}
                            onDrag={(d) => setDagH((prev) => prev + d)}
                            onReset={() => setDagH(DEFAULT_DAG_H)}
                          />
                        </>
                      }
                    />
                  )}
                </div>
              </div>
            )}
            {state.tab === "sup" && <SupervisorConsole wf={wf} events={events} />}
            {state.tab === "versions" && (
              <VersionsTab wf={wf} onChanged={() => void g.reloadWorkflows()} />
            )}
          </div>

          {/* Docked inspector (≥1280px) is resizable; the <1280px overlay
              drawer below keeps its fixed width and gets no handle. */}
          <PanelResizer
            ariaLabel={t("resizeInspector")}
            onDrag={(dx) => setInspW((w) => w - dx)}
            onReset={() => setInspW(ASIDE.def)}
            className="hidden xl:block"
          />
          <aside
            aria-label={t("inspector")}
            className="hidden w-[326px] shrink-0 overflow-y-auto border-l border-line bg-panel p-3 xl:block"
            style={{ width: inspW }}
          >
            {asideContent}
          </aside>

          {asideOpen && (
            <div className="fixed inset-0 z-40 xl:hidden" onClick={() => setAsideOpen(false)}>
              <aside
                aria-label={t("inspector")}
                className="absolute right-0 top-0 h-full w-[336px] max-w-[92vw] overflow-y-auto border-l border-line bg-panel p-3 shadow-2xl"
                onClick={(e) => e.stopPropagation()}
              >
                <button
                  onClick={() => setAsideOpen(false)}
                  className="mb-2 ml-auto block rounded border border-line2 px-2 py-0.5 text-[11px] text-muted hover:text-txt"
                >
                  {t("close")}
                </button>
                {asideContent}
              </aside>
            </div>
          )}

          {runTarget?.scope === scope && (
            <RunConfirmation
              workflow={runTarget.workflow}
              initialOverride={runTarget.initialOverride}
              onClose={() => setRunTarget(null)}
              onRefresh={() => {
                void g.reloadWorkflows();
                reloadRuns();
              }}
              onStarted={(started) => {
                fb.succeed();
                selectRun(started.workflow_id, started.id, { openTab: true });
                setRunTarget((target) => target === runTarget ? null : target);
                reloadRuns();
              }}
            />
          )}
          {activeSessionAction === "dev" && <DevSessionDrawer wf={wf} onClose={closeSessionAction} />}
          {importDialog}
        </div>
      </div>
    </div>
  );
}