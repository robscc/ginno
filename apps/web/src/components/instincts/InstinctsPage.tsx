"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { Download, Plus, RefreshCw, Sparkles, Trash2, Upload, Zap } from "lucide-react";
import {
  analyzeInstincts,
  createInstinct,
  deleteInstinct,
  exportInstincts,
  freezeConflict,
  getObserverState,
  importInstincts,
  listConflicts,
  listEvolveClusters,
  listInstincts,
  listObservations,
  resolveConflict,
  runEvolve,
  updateInstinct,
  type ConflictPair,
  type EvolveCluster,
  type ImportResult,
  type Instinct,
  type ObserverState,
} from "@/lib/runtime";
import { pushNotice } from "@/lib/notice";
import { OwnerGuard } from "@/lib/ownerGuard";
import { ConfirmModal } from "../ConfirmModal";
import { LegacyClaimsSection } from "./LegacyClaimsSection";
import { SkillDraftsSection } from "./SkillDraftsSection";

/**
 * 本能管理页 P0（docs/instincts-design.md §11 子集）：条目列表（状态过滤）
 * + 新建/编辑抽屉 + 观察事件 feed（只读）。pending 待确认置顶。
 * P1+（冲突区/evolve/promote）留位。
 *
 * P12（agent-product-review §8.1）：本能不能按智能体隔离——`agentId` 必填，
 * 所有请求都打到 /api/agents/{agentId}/instincts。没有「全库」视图。
 */

const CONF_COLOR = (c: number | null) =>
  c == null ? "text-faint"
  : c >= 0.9 ? "text-green" : c >= 0.7 ? "text-violet" : c >= 0.5 ? "text-amber" : "text-faint";

/** 人手写且没有分数的规则（P12-03「手写规则不虚构置信度」）：不显示分数，标「手写」；
 *  生效即注入（不受学习门槛约束），也不会被自动衰减 / 修剪。 */
const isUnscoredManual = (x: Pick<Instinct, "source" | "confidence">) =>
  x.source === "manual" && x.confidence == null;

/** 列表排序分数：无分数的手写规则排最前；缺分数的学习条目排最后。 */
const sortConfidence = (x: Instinct) =>
  x.confidence != null ? x.confidence : x.source === "manual" ? 1 : 0;

// observer 跳过原因（与 runtime run_observer 的 skipped 值一一对应）；
// as const 收窄成字面量联合，满足 next-intl 的 key 类型检查。
const SKIP_REASONS = [
  "few-observations",
  "gap",
  "disabled",
  "no-observations",
  "model-error",
] as const;
type SkipReason = (typeof SKIP_REASONS)[number];

export function InstinctsPage({
  agentId,
  onSwitchAgent,
}: {
  /** 管理对象（智能体 ID）。由宿主页面从 ?agent_id= 解析或选人后给出。 */
  agentId: string;
  /** 提供时显示「切换智能体」按钮（宿主负责换 URL，不发会话 PATCH）。 */
  onSwitchAgent?: () => void;
}) {
  const t = useTranslations("instincts");
  const [items, setItems] = useState<Instinct[]>([]);
  const [obs, setObs] = useState<Record<string, unknown>[]>([]);
  // 缺省显示全部状态：停用（已废弃）的规则留在列表里带状态标识，恢复按钮就在旁边。
  const [status, setStatus] = useState("");
  const [editing, setEditing] = useState<Instinct | null>(null);
  const [creating, setCreating] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState<Instinct | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [msg, setMsg] = useState("");
  // P1 收尾（2026-11-12）：冲突对 + evolve 聚类
  const [conflicts, setConflicts] = useState<ConflictPair[]>([]);
  const [clusters, setClusters] = useState<EvolveCluster[]>([]);
  // P0 可见化（2026-11-15）：分析器状态 + 立即分析
  const [obsv, setObsv] = useState<ObserverState | null>(null);
  const [analyzing, setAnalyzing] = useState(false);
  // P12：导入先预览（不落盘），确认后只写入当前管理对象。
  const [pendingImport, setPendingImport] = useState<{ dump: { instincts: Instinct[] }; preview: ImportResult } | null>(null);

  // P12：管理对象作用域守卫——切换角色后，旧对象迟到的回包一律丢弃，
  // 否则 A 的规则列表/观察流会写进 B 的页面（串人）。
  const guard = useRef(new OwnerGuard()).current;
  if (guard.current !== agentId) guard.bind(agentId);

  const reload = useCallback(async () => {
    const live = guard.scope();
    try {
      const [items, obs, conflicts, clusters, obsv] = await Promise.all([
        listInstincts(agentId),
        listObservations(agentId, 30),
        listConflicts(agentId).catch(() => [] as ConflictPair[]),
        listEvolveClusters(agentId).catch(() => [] as EvolveCluster[]),
        getObserverState(agentId).catch(() => null),
      ]);
      if (!live()) return; // 等待期间切走了：不把旧对象的数据写进新对象的页面
      setItems(items);
      setObs(obs);
      setConflicts(conflicts);
      setClusters(clusters);
      setObsv(obsv);
    } catch {
      if (live()) setMsg(t("loadFail"));
    }
    // guard 是 useRef 持有的稳定实例，不需要进依赖
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [t, agentId]);

  const describeAnalysisError = (error: string) => error === "'list' object has no attribute 'find'"
    ? t("obsv.legacyError") : error;

  const analyze = async () => {
    setAnalyzing(true);
    setMsg("");
    try {
      const r = await analyzeInstincts(agentId);
      if (r.ok && !r.error) {
        setMsg(
          r.created || r.reinforced
            ? t("analyzeDone", { c: r.created ?? 0, r: r.reinforced ?? 0 })
            : t("analyzeNone", { n: r.processed ?? 0 }),
        );
      } else if (r.skipped && (SKIP_REASONS as readonly string[]).includes(r.skipped)) {
        setMsg(t(`skip.${r.skipped as SkipReason}`, { n: r.fresh ?? 0, e: r.error ?? "" }));
      } else {
        setMsg(r.error ? t("analyzeError", { error: describeAnalysisError(r.error) }) : t("analyzeFail"));
      }
      await reload();
    } catch {
      setMsg(t("analyzeFail"));
    } finally {
      setAnalyzing(false);
    }
  };

  useEffect(() => {
    // 换人先清空旧对象的展示，避免新回包到达前短暂显示别人的条目
    setItems([]);
    setObs([]);
    setConflicts([]);
    setClusters([]);
    setObsv(null);
    setEditing(null);
    setPendingImport(null);
    setMsg("");
    void reload();
    return () => guard.bind("");
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [reload]);

  async function runImport() {
    const job = pendingImport;
    setPendingImport(null);
    if (!job) return;
    const live = guard.scope();
    try {
      const r = await importInstincts(agentId, job.dump, false);
      if (!live()) return;
      setMsg(t("importDone", { a: r.added ?? 0, u: r.updated ?? 0, s: r.skipped ?? 0 }));
      void reload();
    } catch {
      if (live()) setMsg(t("importFail"));
    }
  }

  async function remove(it: Instinct, permanent: boolean) {
    setConfirmDelete(null);
    setDeleting(true);
    try {
      const result = await deleteInstinct(agentId, it.id, permanent);
      if (!result.ok) throw new Error("delete failed");
      setItems((current) => current.flatMap((entry) => {
        if (entry.id !== it.id || entry.scope !== it.scope || entry.project_slug !== it.project_slug) return [entry];
        return permanent ? [] : [{ ...entry, status: "pruned" as const }];
      }));
      pushNotice("success", t(permanent ? "deleted" : "pruned"));
      await reload();
    } catch {
      pushNotice("error", t("deleteFailed"));
    } finally {
      setDeleting(false);
    }
  }

  const sorted = items.filter((item) => !status || item.status === status);
  sorted.sort((a, b) => {
    const rank = (x: Instinct) => (x.status === "pending" ? 0 : x.status === "active" ? 1 : 2); // 停用 / 已演化排在后面
    return rank(a) - rank(b) || sortConfidence(b) - sortConfidence(a);
  });

  return (
    <div className="mx-auto max-w-3xl px-4 py-6">
      <header className="mb-4 flex flex-wrap items-center gap-2">
        <Sparkles className="h-4 w-4 text-violet" aria-hidden />
        <h1 className="text-[1rem] font-semibold">
          {t("title")}{" "}
          <span className="ml-1 rounded bg-violet/15 px-1 py-px align-middle text-[10px] font-medium text-violet">
            {t("betaBadge")}
          </span>
        </h1>
        <p className="ml-2 min-w-[10rem] flex-1 truncate text-xs text-faint" data-testid="instincts-owner">
          {t("ownerLabel", { id: agentId })}
        </p>
        {onSwitchAgent && (
          <button
            onClick={onSwitchAgent}
            data-testid="instincts-switch-agent"
            className="shrink-0 rounded-md border border-line px-2 py-1 text-xs text-muted hover:bg-card2"
          >
            {t("switchAgent")}
          </button>
        )}
        <select
          aria-label={t("filter.label")}
          value={status}
          onChange={(e) => setStatus(e.target.value)}
          className="rounded-md border border-line bg-card2 px-2 py-1 text-xs"
        >
          <option value="">{t("filter.all")}</option>
          <option value="pending">{t("filter.pending")}</option>
          <option value="active">{t("filter.active")}</option>
          <option value="pruned">{t("filter.pruned")}</option>
        </select>
        <button
          onClick={() => void reload()}
          title={t("refresh")}
          className="rounded-md p-1.5 text-faint hover:bg-card2 hover:text-muted"
        >
          <RefreshCw className="h-3.5 w-3.5" aria-hidden />
        </button>
        <button
          onClick={() => void analyze()}
          disabled={analyzing}
          title={t("analyze")}
          className="flex items-center gap-1 rounded-md bg-violet/15 px-2 py-1 text-xs text-violet hover:bg-violet/25 disabled:opacity-50"
        >
          <Zap className="h-3 w-3" aria-hidden />
          {analyzing ? t("analyzing") : t("analyze")}
        </button>
        <button
          onClick={async () => {
            const dump = await exportInstincts(agentId);
            const blob = new Blob([JSON.stringify(dump, null, 2)], { type: "application/json" });
            const url = URL.createObjectURL(blob);
            const a = document.createElement("a");
            a.href = url;
            a.download = `instincts-${agentId}-export.json`;
            a.click();
            URL.revokeObjectURL(url);
            setMsg(t("exportDone", { n: dump.instincts.length }));
          }}
          title={t("export")}
          className="rounded-md p-1.5 text-faint hover:bg-card2 hover:text-muted"
        >
          <Download className="h-3.5 w-3.5" aria-hidden />
        </button>
        <label
          className="cursor-pointer rounded-md p-1.5 text-faint hover:bg-card2 hover:text-muted"
          title={t("import")}
        >
          <Upload className="h-3.5 w-3.5" aria-hidden />
          <input
            type="file"
            accept="application/json"
            className="hidden"
            onChange={async (e) => {
              const f = e.target.files?.[0];
              if (!f) return;
              e.target.value = "";
              try {
                const dump = JSON.parse(await f.text()) as { instincts?: Instinct[] };
                if (!Array.isArray(dump.instincts)) throw new Error("bad dump");
                // P12：先预览（不落盘）——确认后才写，且只写入当前智能体。
                const preview = await importInstincts(agentId, { instincts: dump.instincts }, true);
                setPendingImport({ dump: { instincts: dump.instincts }, preview });
              } catch {
                setMsg(t("importFail"));
              }
            }}
          />
        </label>
        <button
          onClick={() => setCreating(true)}
          className="flex items-center gap-1 rounded-md bg-violet/15 px-2 py-1 text-xs text-violet hover:bg-violet/25"
        >
          <Plus className="h-3 w-3" aria-hidden />
          {t("create")}
        </button>
      </header>
      {msg && <div role="status" className="mb-3 text-xs text-muted">{msg}</div>}

      {/* P12-07：旧库待认领区（与下方生效区分开）——按条预览、指定唯一目标、
          认领后进入目标人的 pending，审核采纳后才注入。 */}
      <LegacyClaimsSection agentId={agentId} onChanged={() => void reload()} />
      {/* P12-06：演化技能草稿——审核前不可激活，通过后仅本人专属。 */}
      <SkillDraftsSection agentId={agentId} />

      {/* P1 冲突区（2026-11-12）：同 trigger 高重叠且行为肯/否对立的对，
          用户裁决（保 A / 保 B）或先冻结；冻结态条目不注入。 */}
      {conflicts.length > 0 && (
        <section className="mb-4 rounded-lg border border-amber/40 bg-amber/5 px-3 py-2.5">
          <h2 className="mb-2 text-xs font-semibold text-amber">
            {t("conflict.titleCount", { n: conflicts.length })}
          </h2>
          <div className="space-y-2">
            {conflicts.map((c) => (
              <div key={`${c.a.id}-${c.b.id}`} className="rounded-md border border-line bg-card px-2.5 py-2 text-xs">
                <div className="flex items-start justify-between gap-2">
                  <div className="min-w-0 flex-1">
                    <div className="truncate">{t("conflict.sideA")}: {c.a.trigger} → {c.a.behavior}</div>
                    <div className="truncate">{t("conflict.sideB")}: {c.b.trigger} → {c.b.behavior}</div>
                    <div className="mt-1 text-[10px] text-faint">{t("conflict.overlap")} {c.trigger_overlap}</div>
                  </div>
                  <div className="flex shrink-0 gap-1">
                    <button
                      className="rounded border border-line px-1.5 py-0.5 hover:bg-card2"
                      onClick={async () => { await resolveConflict(agentId, c.a.id, c.b.id); void reload(); }}
                    >
                      {t("conflict.keepA")}
                    </button>
                    <button
                      className="rounded border border-line px-1.5 py-0.5 hover:bg-card2"
                      onClick={async () => { await resolveConflict(agentId, c.b.id, c.a.id); void reload(); }}
                    >
                      {t("conflict.keepB")}
                    </button>
                    <button
                      className="rounded border border-line px-1.5 py-0.5 text-faint hover:bg-card2"
                      onClick={async () => { await freezeConflict(agentId, [c.a.id, c.b.id]); void reload(); }}
                    >
                      {t("conflict.freeze")}
                    </button>
                  </div>
                </div>
              </div>
            ))}
          </div>
        </section>
      )}

      {/* P2 evolve 入口（2026-11-12）：同域 ≥3 条高置信规则可沉淀为 SKILL.md。 */}
      {clusters.length > 0 && (
        <section className="mb-4 rounded-lg border border-violet/30 bg-violet/5 px-3 py-2.5">
          <h2 className="mb-2 text-xs font-semibold text-violet">{t("evolve.title")}</h2>
          <div className="space-y-1.5">
            {clusters.map((cl) => (
              <div key={`${cl.scope}/${cl.project_slug}/${cl.domain}`} className="flex items-center justify-between text-xs">
                <span className="text-faint">
                  {cl.domain} · {t("evolve.count", { n: cl.count })}
                </span>
                <button
                  className="rounded border border-violet/40 px-1.5 py-0.5 text-violet hover:bg-violet/10"
                  onClick={async () => {
                    try {
                      const r = await runEvolve(agentId, cl);
                      setMsg(r.ok ? t("evolve.done", { skill: r.skill ?? r.name ?? "" }) : t("evolve.fail"));
                      void reload();
                    } catch { setMsg(t("evolve.fail")); }
                  }}
                >
                  {t("evolve.run")}
                </button>
              </div>
            ))}
          </div>
        </section>
      )}

      <div className="space-y-2">
        {sorted.length === 0 && (
          <div className="rounded-lg border border-dashed border-line2 px-4 py-8 text-center text-xs text-faint">
            {t("empty")}
          </div>
        )}
        {sorted.map((it) => (
          <div
            key={`${it.scope}/${it.project_slug}/${it.id}`}
            className="rounded-lg border border-line bg-card px-3 py-2.5"
          >
            <div className="flex items-center gap-2">
              <span
                className={`text-xs font-semibold ${CONF_COLOR(it.confidence)}`}
                data-testid={isUnscoredManual(it) ? "instincts-rule-manual" : "instincts-rule-score"}
              >
                {isUnscoredManual(it) ? t("manualTag") : (it.confidence ?? 0).toFixed(1)}
              </span>
              <span
                className={`rounded px-1 py-px text-[10px] ${
                  it.status === "pending"
                    ? "bg-amber/15 text-amber"
                    : it.status === "active"
                      ? "bg-green/10 text-green"
                      : "bg-line text-faint"
                }`}
              >
                {t(`status.${it.status}`)}
              </span>
              <span className="text-[10px] text-faint">
                {it.scope === "global" ? t("scope.global") : it.project_slug}
              </span>
              <span className="ml-auto flex items-center gap-1">
                {it.status === "pending" && (
                  <button
                    onClick={async () => {
                      // 一键采纳（P1 体验件）：pending → active，置信度保持。
                      await updateInstinct(agentId, it.id, {
                        id: it.id, trigger: it.trigger, behavior: it.behavior,
                        confidence: it.confidence, domain: it.domain, scope: it.scope,
                        project_slug: it.project_slug, source: it.source,
                        status: "active", evidence: it.evidence,
                      });
                      void reload();
                    }}
                    className="rounded bg-green/15 px-1.5 py-0.5 text-[11px] text-green hover:bg-green/25"
                  >
                    {t("adopt")}
                  </button>
                )}
                <button
                  onClick={() => setEditing(it)}
                  className="rounded px-1.5 py-0.5 text-[11px] text-violet hover:bg-violet/10"
                >
                  {t("edit")}
                </button>
                {it.status === "pruned" ? (
                  <>
                    {/* 停用 = 软删至已废弃（可恢复）：停用后不注入，恢复即回到生效。 */}
                    <button
                      onClick={async () => {
                        await updateInstinct(agentId, it.id, {
                          id: it.id, trigger: it.trigger, behavior: it.behavior,
                          confidence: it.confidence, domain: it.domain, scope: it.scope,
                          project_slug: it.project_slug, source: it.source,
                          status: "active", evidence: it.evidence,
                        });
                        pushNotice("success", t("restored"));
                        void reload();
                      }}
                      data-testid="instincts-rule-restore"
                      title={t("restore")}
                      aria-label={t("restore")}
                      className="rounded bg-green/15 px-1.5 py-0.5 text-[11px] text-green hover:bg-green/25"
                    >
                      {t("restore")}
                    </button>
                    <button
                      onClick={() => setConfirmDelete(it)}
                      disabled={deleting}
                      title={t("deletePermanently")}
                      aria-label={t("deletePermanently")}
                      className="rounded p-1 text-faint hover:bg-red/10 hover:text-red disabled:opacity-50"
                    >
                      <Trash2 className="h-3 w-3" aria-hidden />
                    </button>
                  </>
                ) : (
                  <button
                    onClick={() => void remove(it, false)}
                    disabled={deleting}
                    data-testid="instincts-rule-disable"
                    title={t("delete")}
                    aria-label={t("delete")}
                    className="rounded px-1.5 py-0.5 text-[11px] text-muted hover:bg-amber/10 hover:text-amber disabled:opacity-50"
                  >
                    {t("delete")}
                  </button>
                )}
              </span>
            </div>
            <div className="mt-1 text-[13px] leading-snug">
              <span className="text-muted">{t("field.trigger") + "："}</span>
              {it.trigger}
              {(it.evidence?.observed ?? 0) >= 8 && (it.confidence ?? 0) >= 0.8 && it.status === "active" && (
                <span className="ml-1.5 rounded bg-violet/15 px-1 py-px align-middle text-[10px] text-violet">
                  {t("promoteBadge")}
                </span>
              )}
            </div>
            <div className="text-[13px] leading-snug">
              <span className="text-muted">{t("field.behavior") + "："}</span>
              {it.behavior}
            </div>
            <div className="mt-1 text-[10px] text-faint">
              {t("field.observed")} {it.evidence.observed} · {it.source} · {it.updated.slice(0, 16)}
            </div>
          </div>
        ))}
      </div>

      {pendingImport && (
        <ConfirmModal
          title={t("importConfirmTitle")}
          message={t("importConfirm", {
            a: pendingImport.preview.would_add ?? 0,
            u: pendingImport.preview.would_update ?? 0,
            s: pendingImport.preview.would_skip ?? 0,
            id: agentId,
          })}
          confirmLabel={t("importConfirmOk")}
          onConfirm={() => void runImport()}
          onCancel={() => setPendingImport(null)}
        />
      )}

      {confirmDelete && (
        <ConfirmModal
          title={t("deletePermanently")}
          message={t("confirmDelete", { trigger: confirmDelete.trigger })}
          confirmLabel={t("deletePermanently")}
          onConfirm={() => void remove(confirmDelete, true)}
          onCancel={() => setConfirmDelete(null)}
        />
      )}

      {(creating || editing) && (
        <Editor
          agentId={agentId}
          base={editing}
          onClose={() => {
            setCreating(false);
            setEditing(null);
          }}
          onSaved={() => {
            setCreating(false);
            setEditing(null);
            void reload();
          }}
        />
      )}

      {/* P0 可见化（2026-11-15）：分析器状态行——「总结了什么、为什么没
          总结」不再 invisible（空转事故的直接教训）。 */}
      {obsv && (
        <section className="mt-6 rounded-lg border border-line bg-panel px-3 py-2 text-[11px] text-faint">
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
            <span className="font-semibold text-muted">{t("obsv.title")}</span>
            <span>
              {t("obsv.last")}:{" "}
              {obsv.last_analyze_ts
                ? new Date(obsv.last_analyze_ts * 1000).toLocaleString()
                : t("obsv.never")}
            </span>
            <span>
              {t("obsv.position", {
                offset: obsv.offset,
                total: obsv.total,
                fresh: obsv.fresh,
              })}
            </span>
            <span>
              {t("obsv.model")}:{" "}
              {obsv.resolved_provider
                ? obsv.observer_model
                  ? obsv.resolved_provider
                  : `${obsv.resolved_provider} (${t("obsv.followMain")})`
                : t("obsv.noModel")}
            </span>
            <span>
              {t("obsv.threshold", {
                c: obsv.correction_min_observations,
                n: obsv.min_observations,
              })}
            </span>
          </div>
          {obsv.last_error && (
            <div className="mt-1 text-red">
              {t("obsv.error")}: {describeAnalysisError(obsv.last_error)}
            </div>
          )}
        </section>
      )}

      <section className="mt-3">
        <h2 className="mb-2 text-xs font-semibold text-muted">{t("obs.title")}</h2>
        <div className="max-h-64 space-y-1 overflow-y-auto rounded-lg border border-line bg-panel px-3 py-2 font-mono text-[11px] text-faint">
          {obs.length === 0 && <div className="py-4 text-center">{t("obs.empty")}</div>}
          {obs.map((o, i) => (
            <div key={i} className="py-0.5">
              <span className="text-line2">{String(o.ts ?? "").slice(11, 19)}</span>{" "}
              <span className="text-violet">{String(o.type ?? "")}</span>{" "}
              {o.type === "user_correction" ? (
                <>
                  {(o.reason === "correction-word" || o.reason === "after-deny") && (
                    <span className="rounded bg-violet/10 px-1 text-[10px] text-violet">
                      {t(
                        o.reason === "correction-word"
                          ? "obs.reason.correction-word"
                          : "obs.reason.after-deny",
                      )}
                    </span>
                  )}{" "}
                  <span className="whitespace-pre-wrap break-all text-muted">
                    {String(o.after ?? "").slice(0, 160)}
                  </span>
                </>
              ) : o.type === "retry_recovered" ? (
                <span>
                  {String(o.retry_kind ?? o.error_class ?? "")} ×{String(o.attempts ?? "")}
                </span>
              ) : (
                <span>
                  {String(o.tool ?? o.signal ?? "")} {String(o.args_repr ?? "").slice(0, 60)}
                </span>
              )}
            </div>
          ))}
        </div>
      </section>
    </div>
  );
}

function Editor({
  agentId,
  base,
  onClose,
  onSaved,
}: {
  agentId: string;
  base: Instinct | null;
  onClose: () => void;
  onSaved: () => void;
}) {
  const t = useTranslations("instincts");
  const [id, setId] = useState(base?.id ?? "");
  const [trigger, setTrigger] = useState(base?.trigger ?? "");
  const [behavior, setBehavior] = useState(base?.behavior ?? "");
  // 手写规则默认不给分数（null）；学习条目 / 已有分数的规则才显示并回传分数。
  const [confidence, setConfidence] = useState<number | null>(base?.confidence ?? null);
  const [status, setStatus] = useState<string>(base?.status ?? "pending");
  // 作用域随规则保留：编辑全局规则不得悄悄变成项目规则（否则别的项目不再触发）。
  const [scope, setScope] = useState<"project" | "global">(base?.scope ?? "project");
  const [slug, setSlug] = useState(base?.project_slug ?? "default");
  const [err, setErr] = useState("");

  const save = async () => {
    if (!id.trim() || !trigger.trim() || !behavior.trim()) {
      setErr(t("editor.required"));
      return;
    }
    const body = {
      id: id.trim(),
      trigger: trigger.trim(),
      behavior: behavior.trim(),
      confidence,
      domain: base?.domain ?? "tool-usage",
      scope,
      project_slug: scope === "global" ? "" : slug.trim() || "default",
      source: base?.source ?? "manual",
      status,
      evidence: base?.evidence ?? null,
    };
    try {
      if (base) await updateInstinct(agentId, base.id, body);
      else await createInstinct(agentId, body);
      onSaved();
    } catch (e) {
      setErr(String(e).slice(0, 120));
    }
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/40" onClick={onClose}>
      <div
        className="w-[520px] max-w-[92vw] rounded-xl border border-line2 bg-card p-4 shadow-xl"
        onClick={(e) => e.stopPropagation()}
      >
        <h3 className="mb-3 text-sm font-semibold">
          {base ? t("editor.editTitle") : t("editor.createTitle")}
        </h3>
        <div className="space-y-3 text-xs">
          <div>
            <label className="mb-1 block text-faint">{t("field.trigger")}</label>
            <input
              value={trigger}
              onChange={(e) => setTrigger(e.target.value)}
              className="w-full rounded-md border border-line bg-panel px-2 py-1.5 text-[13px]"
              placeholder={t("editor.triggerPh")}
            />
          </div>
          <div>
            <label className="mb-1 block text-faint">{t("field.behavior")}</label>
            <textarea
              value={behavior}
              onChange={(e) => setBehavior(e.target.value)}
              className="h-20 w-full resize-none rounded-md border border-line bg-panel px-2 py-1.5 text-[13px]"
              placeholder={t("editor.behaviorPh")}
            />
          </div>
          <div className="flex gap-3">
            <div className="flex-1">
              <label className="mb-1 block text-faint">ID</label>
              <input
                value={id}
                onChange={(e) => setId(e.target.value)}
                disabled={!!base}
                className="w-full rounded-md border border-line bg-panel px-2 py-1.5 font-mono text-[12px] disabled:opacity-50"
              />
            </div>
            {confidence != null ? (
              <div className="w-24">
                <label className="mb-1 block text-faint">{t("field.confidence")}</label>
                <input
                  type="number"
                  step="0.1"
                  min="0"
                  max="1"
                  value={confidence}
                  onChange={(e) => setConfidence(Number(e.target.value))}
                  className="w-full rounded-md border border-line bg-panel px-2 py-1.5"
                />
              </div>
            ) : (
              <div className="flex w-44 items-end pb-1 text-[10px] leading-snug text-faint" data-testid="instincts-editor-no-score">
                {t("editor.noScore")}
              </div>
            )}
            <div className="w-28">
              <label className="mb-1 block text-faint">{t("field.status")}</label>
              <select
                value={status}
                onChange={(e) => setStatus(e.target.value)}
                className="w-full rounded-md border border-line bg-panel px-2 py-1.5"
              >
                <option value="pending">{t("state.pending")}</option>
                <option value="active">{t("state.active")}</option>
                <option value="pruned">{t("state.pruned")}</option>
              </select>
            </div>
            {!base && (
              <div className="w-28">
                <label className="mb-1 block text-faint">{t("field.scopeLabel")}</label>
                <select
                  value={scope}
                  onChange={(e) => setScope(e.target.value as "project" | "global")}
                  className="w-full rounded-md border border-line bg-panel px-2 py-1.5"
                >
                  <option value="project">{t("scope.project")}</option>
                  <option value="global">{t("scope.global")}</option>
                </select>
              </div>
            )}
            {scope === "project" && (
              <div className="w-28">
                <label className="mb-1 block text-faint">{t("field.project")}</label>
                <input
                  value={slug}
                  onChange={(e) => setSlug(e.target.value)}
                  className="w-full rounded-md border border-line bg-panel px-2 py-1.5 font-mono text-[12px]"
                />
              </div>
            )}
          </div>
          {err && <div className="text-red">{err}</div>}
          <div className="flex justify-end gap-2 pt-1">
            <button onClick={onClose} className="rounded-md px-3 py-1.5 text-muted hover:bg-card2">
              {t("editor.cancel")}
            </button>
            <button
              onClick={() => void save()}
              className="rounded-md bg-violet px-3 py-1.5 text-white hover:bg-violet/85"
            >
              {t("editor.save")}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
