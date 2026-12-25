"use client";

// AgentsSettings — 设置 → 智能体目录（agent-product-review v1.3 P04 / P14 / P02 首页）。
//
// 双栏：左目录（搜索 / 显示已归档 / 拖动与键盘排序 / 设为默认），右详情（固定头部 +
// 七个页签）。本文件只做编排：选中项、未保存草稿与脏标记（按 agentId 隔离）、保存
// （带 expected_revision，409 → 版本冲突弹窗）、复制 / 归档 / 恢复 / 新建对话框、
// 窄屏目录 ↔ 详情逐级返回。渲染拆在 agents/ 子目录，纯逻辑在 lib/agents/agentDirectory.ts。
//
// ⚠️ 集成点：
//  - 技能 / 记忆 / 本能页签 = Agent{Skills,Memory,Instincts}Panel（P05 / P06 / P12 的
//    真实面板，默认导出 {agentId}）；
//  - 「开始对话」= store.openAgentDraft(id)（落地页以该人为草稿目标）；「打开首页」=
//    store.openAgentHome(id)（落地页渲染 agents/AgentHome）。两者都只回 "/"，不建会话。

import { useEffect, useMemo, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { useRouter } from "next/navigation";
import { useGinno } from "@/lib/store";
import * as api from "@/lib/runtime";
import type { SubagentTypeInfo } from "@/lib/runtime";
import type { AgentConfig } from "@/lib/types";
import {
  buildSavePayload,
  identityDirty,
  identityDraftOf,
  type IdentityDraft,
  filterAgents,
  dropAgent,
  moveAgent,
} from "@/lib/agents/agentDirectory";
import { AgentDirectoryList } from "./agents/AgentDirectoryList";
import { canAdvanceRevision } from "./agents/panels";
import { AgentDetail } from "./agents/AgentDetail";
import type { DetailTab } from "./agents/AgentOverviewTab";
import type { SubagentTabState } from "./agents/AgentSubagentsTab";
import { ArchiveAgentDialog, CloneAgentDialog, NewAgentDialog, RevisionConflictDialog } from "./agents/AgentDialogs";
import { Plus } from "lucide-react";
import styles from "./agents/studio.module.css";
import AgentSkillsPanel from "./AgentSkillsPanel";
import AgentMemoryPanel from "./AgentMemoryPanel";
import AgentInstinctsPanel from "./AgentInstinctsPanel";


type Feedback = { text: string; ok: boolean };

type Drafts = {
  identity: IdentityDraft;
  tools: string[];
  deny: string[];
  sub: SubagentTabState;
  /**
   * 这份草稿基于的服务端 revision（P04-06）。保存时用它做 expected_revision，而不是
   * 用列表里**最新**的 revision：别的窗口保存后 agents.changed 会让列表静默刷新，
   * 若跟着列表走，旧草稿就会带着新 revision 提交并覆盖对方的修改（丢更新）。
   */
  base: AgentConfig;
};

function draftsOf(a: AgentConfig): Drafts {
  return {
    identity: identityDraftOf(a),
    tools: [...(a.tools_allow ?? [])],
    deny: [...(a.connectors_deny ?? [])],
    sub: { types: null, draft: {} },
    base: a,
  };
}

export type LeaveGuard = (action: () => void) => void;

export function AgentsSettings({ leaveRef }: { leaveRef?: React.MutableRefObject<LeaveGuard | null> }) {
  const ts = useTranslations("settings.agents.studio");
  const g = useGinno();
  const t = useTranslations("settings.agents");
  const td = useTranslations("settings.agents.dir");
  const router = useRouter();
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [tab, setTab] = useState<DetailTab>("identity");
  const [query, setQuery] = useState("");
  const [showArchived, setShowArchived] = useState(false);
  const [archiveError, setArchiveError] = useState(false);
  const [archivedList, setArchivedList] = useState<AgentConfig[]>([]);
  const [drafts, setDrafts] = useState<Record<string, Drafts>>({});
  const [busy, setBusy] = useState(false);
  const [feedback, setFeedback] = useState<Feedback | null>(null);
  const [busyOrder, setBusyOrder] = useState(false);
  const [subTypes, setSubTypes] = useState<SubagentTypeInfo[]>([]);
  const [narrowDetail, setNarrowDetail] = useState(false);
  const [dialog, setDialog] = useState<"new" | null>(null);
  const [cloneSrc, setCloneSrc] = useState<AgentConfig | null>(null);
  const [archiveSrc, setArchiveSrc] = useState<AgentConfig | null>(null);
  const [conflict, setConflict] = useState<{ agent: AgentConfig; mine: Record<string, unknown> } | null>(null);
  // 独立保存的面板（含可选的记忆 onDirtyChange）只在卸载前确认，不能由 updateAgent 代存。
  const [panelDirty, setPanelDirty] = useState(false);
  const [panelEpoch, setPanelEpoch] = useState(0);
  const [pending, setPending] = useState<{ run: () => void; panelOnly: boolean } | null>(null);
  const confirm = useRef<HTMLDialogElement>(null);
  const [banner, setBanner] = useState<Feedback | null>(null);
  // P10-02 断线：离线时明确标出「显示的是上次数据」；重连后清掉连接类错误并
  // 重新拉取（草稿在 drafts 里，不随重连丢，也不会重复提交——保存只在点击时发生）。
  const [offline, setOffline] = useState(false);

  useEffect(() => {
    const onOff = () => setOffline(true);
    const onOn = () => {
      setOffline(false);
      setFeedback(null);
      setBanner({ text: td("reconnected"), ok: true });
      void reload();
    };
    window.addEventListener("offline", onOff);
    window.addEventListener("online", onOn);
    return () => {
      window.removeEventListener("offline", onOff);
      window.removeEventListener("online", onOn);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [showArchived]);

  const all = showArchived ? archivedList : g.agents;
  const visible = useMemo(() => filterAgents(all, query), [all, query]);
  const current = all.find((a) => a.id === selectedId) ?? null;
  const draft = current ? drafts[current.id] ?? draftsOf(current) : null;

  useEffect(() => {
    let alive = true;
    api
      .listSubagentTypes()
      .then((r) => alive && Array.isArray(r) && setSubTypes(r))
      .catch(() => {
        /* 类型目录失败：子智能体页签自行显示重试；这里不改草稿 */
      });
    return () => {
      alive = false;
    };
  }, []);

  useEffect(() => {
    let alive = true;
    api
      .listAgents({ includeArchived: true })
      .then((r) => {
        if (!alive) return;
        setArchivedList(r.filter(a => a.archived || a.archived_at));
        setArchiveError(false);
      })
      .catch(() => { if (alive) setArchiveError(true); });
    return () => {
      alive = false;
    };
  }, [showArchived, g.agents]);

  // 选中项跟随列表：首次选默认人；被删 / 取消显示归档后回落。
  useEffect(() => {
    if (selectedId && all.some((a) => a.id === selectedId)) return;
    const next = all.find((a) => a.is_default) ?? all[0] ?? null;
    setSelectedId(next?.id ?? null);
    if (!next) setNarrowDetail(false);
  }, [all, selectedId]);

  const isDirty = (d: Drafts): boolean => {
    const a = d.base;
    if (identityDirty(a, d.identity)) return true;
    if (JSON.stringify(d.tools) !== JSON.stringify(a.tools_allow ?? [])) return true;
    if (JSON.stringify(d.deny) !== JSON.stringify(a.connectors_deny ?? [])) return true;
    // 子智能体：类型表未加载（types=null）不算脏——保存时省略该字段。
    if (d.sub.types !== null) {
      const saved = Object.keys(a.subagent_models ?? {}).sort().join("|");
      const now = d.sub.types.filter((ty) => d.sub.draft[ty]).sort().join("|");
      if (saved !== now) return true;
      for (const ty of d.sub.types) {
        const v = d.sub.draft[ty];
        const b = a.subagent_models?.[ty];
        const encoded = b ? JSON.stringify([b.provider, b.model]) : "";
        if (v !== undefined && v !== encoded) return true;
      }
    }
    return false;
  };

  const patchDraft = (id: string, fn: (d: Drafts) => Drafts) => {
    setDrafts((m) => {
      const next = { ...m };
      const changed = fn(m[id] ?? draftsOf(all.find((x) => x.id === id)!));
      // 请求期间撤回到原值也是编辑，响应后再与新基线比较。
      if (busy || isDirty(changed)) next[id] = changed;
      else delete next[id];
      return next;
    });
    setFeedback(null);
  };

  const dirty = !!draft && isDirty(draft);
  function guard(run: () => void, panelOnly = false) {
    if (busy) return;
    if (panelDirty || (!panelOnly && dirty)) setPending({ run, panelOnly });
    else run();
  }
  useEffect(() => {
    if (pending && !confirm.current?.open) confirm.current?.showModal();
  }, [pending]);
  useEffect(() => {
    if (leaveRef) leaveRef.current = guard;
    return () => { if (leaveRef) leaveRef.current = null; };
  });
  useEffect(() => {
    if (!dirty && !panelDirty) return;
    function beforeUnload(e: BeforeUnloadEvent) { e.preventDefault(); e.returnValue = ""; }
    window.addEventListener("beforeunload", beforeUnload);
    return () => window.removeEventListener("beforeunload", beforeUnload);
  }, [dirty, panelDirty]);
  useEffect(() => {
    setPanelDirty(false);
    setPending(null);
  }, [selectedId]);
  const trySelect = (id: string) => {
    if (id === selectedId) return setNarrowDetail(true);
    guard(() => {
      setSelectedId(id);
      setTab("identity");
      setFeedback(null);
      setNarrowDetail(true);
    });
  };

  const reload = async () => { await g.reloadAgents(); };

  const onAgentSaved = async (id: string) => {
    try {
      await reload();
      // 独立保存期间可能刚创建主草稿，只在 setDrafts 中检查实时状态。
      // reloadAgents 不返回列表，回调闭包里的 g.agents 仍是保存前的快照。
      const latest = (await api.listAgents()).find(a => a.id === id);
      if (!latest) return;
      setDrafts(m => {
        const live = m[id];
        if (!live || !canAdvanceRevision(live.base, latest)) return m;
        return { ...m, [id]: { ...live, base: latest } };
      });
    } catch {
      setBanner({ text: t("connError"), ok: false });
    }
  };

  const payloadFor = (d: Drafts): Record<string, unknown> =>
    buildSavePayload({
      // 乐观并发以「草稿基于的版本」为准（见 Drafts.base）。
      agent: d.base,
      identity: d.identity,
      tools: d.tools,
      connectorsDeny: d.deny,
      subTypes: d.sub.types,
      subDraft: d.sub.draft,
    });

  async function save(a: AgentConfig = current!): Promise<boolean> {
    if (busy || !a || a.archived || a.archived_at) return false;
    const d = drafts[a.id] ?? draftsOf(a);
    if (!d.identity.name.trim()) return false;
    const payload = payloadFor(d);
    setBusy(true);
    setFeedback(null);
    try {
      const r = await api.updateAgent(a.id, payload);
      if (r.ok) {
        // 以保存结果为新基线，保留请求期间继续编辑的字段。
        const savedAgent = r.agent ?? a;
        await reload();
        setDrafts((m) => {
          const next = { ...m };
          const fresh = draftsOf(savedAgent);
          // 保存期间用户继续编辑的值不丢：与保存时快照 d 不同的字段视为新改动，保留。
          const live = m[a.id];
          const keepIfChanged = <K extends keyof IdentityDraft>(k: K) => {
            if (live && live.identity[k] !== d.identity[k]) fresh.identity[k] = live.identity[k];
          };
          (Object.keys(d.identity) as (keyof IdentityDraft)[]).forEach(keepIfChanged);
          if (live && JSON.stringify(live.tools) !== JSON.stringify(d.tools)) fresh.tools = live.tools;
          if (live && JSON.stringify(live.deny) !== JSON.stringify(d.deny)) fresh.deny = live.deny;
          if (live?.sub.types && d.sub.types === null) fresh.sub = live.sub;
          if (d.sub.types !== null) {
            const savedDraft = Object.fromEntries(
              d.sub.types.map((ty) => {
                const b = savedAgent.subagent_models?.[ty];
                return [ty, b ? JSON.stringify([b.provider, b.model]) : ""];
              }),
            );
            if (live && live.sub.types !== null) {
              for (const ty of d.sub.types) {
                const lv = live.sub.draft[ty];
                if (lv !== undefined && lv !== d.sub.draft[ty]) savedDraft[ty] = lv;
              }
            }
            fresh.sub = { types: d.sub.types, draft: savedDraft };
          }
          // A clean draft must not pin an old revision after a separate panel saves.
          if (live && live !== d && isDirty(fresh)) next[a.id] = fresh;
          else delete next[a.id];
          return next;
        });
        const time = new Date((r.saved_at ?? 0) * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
        setFeedback({ text: td("identity.saved", { time, n: r.affected_sessions ?? 0 }), ok: true });
        return true;
      }
      if (r.code === "AGENT_REVISION_CONFLICT" && r.current) {
        setConflict({ agent: r.current, mine: payload });
      } else {
        setFeedback({ text: r.error || t("saveFailed"), ok: false });
      }
    } catch {
      setFeedback({ text: t("connError"), ok: false });
    } finally {
      setBusy(false);
    }
    // 保存失败时，用户可能已经在请求期间撤回了所有修改。
    setDrafts(m => {
      if (!m[a.id] || isDirty(m[a.id])) return m;
      const next = { ...m };
      delete next[a.id];
      return next;
    });
    return false;
  }

  const discard = (id: string) => {
    setDrafts((m) => {
      const next = { ...m };
      delete next[id];
      return next;
    });
    setFeedback(null);
  };

  async function persistOrder(order: string[]) {
    if (busyOrder) return;
    setBusyOrder(true);
    try {
      const r = await api.reorderAgents(order);
      if (!r.ok) setBanner({ text: r.error || t("saveFailed"), ok: false });
      await reload();
    } catch {
      setBanner({ text: t("connError"), ok: false });
    } finally {
      setBusyOrder(false);
    }
  }
  // 排序只针对可用角色（服务端要求恰好覆盖可用全集）；归档行不参与。
  const activeOrder = () => g.agents.map((a) => a.id);
  const onMove = (from: number, to: number) => persistOrder(moveAgent(activeOrder(), from, to));
  const onDrop = (src: string, dst: string | null) => {
    if (dst && activeOrder().includes(dst)) void persistOrder(dropAgent(activeOrder(), src, dst));
  };

  async function setDefault(id: string) {
    try {
      const r = await api.setDefaultAgent(id);
      if (r.ok) await reload();
      else setBanner({ text: r.error || t("saveFailed"), ok: false });
    } catch {
      setBanner({ text: t("connError"), ok: false });
    }
  }

  const startChat = (id: string) => {
    g.openAgentDraft(id);
    router.push("/");
  };
  const openHome = (id: string) => {
    g.openAgentHome(id);
    router.push("/");
  };
  const openSession = (id: string) => {
    g.setActiveSession(id);
    router.push("/");
  };

  async function restore(id: string) {
    setBusy(true);
    try {
      const r = await api.restoreAgent(id);
      setBanner(r.ok ? { text: td("restore"), ok: true } : { text: r.error || t("saveFailed"), ok: false });
      if (r.ok) {
        await reload();
        setShowArchived(false);
        setSelectedId(id);
        setQuery("");
      }
    } catch {
      setBanner({ text: t("connError"), ok: false });
    } finally {
      setBusy(false);
    }
  }

  const busyAll = busy || busyOrder;
  useEffect(() => {
    function shortcut(e: KeyboardEvent) {
      if (e.defaultPrevented || document.querySelector('dialog[open], [role="dialog"][aria-modal="true"]')) return;
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "s") {
        e.preventDefault();
        document.querySelector<HTMLButtonElement>("[data-agent-save]:enabled")?.click();
      }
      if (e.key === "/" && !(e.target as HTMLElement).closest?.('input, textarea, select, [contenteditable]')) {
        const search = document.querySelector<HTMLInputElement>('[data-agents-dir] aside input[type="search"]');
        if (search?.getClientRects().length) { e.preventDefault(); search.focus(); }
      }
    }
    window.addEventListener("keydown", shortcut);
    return () => window.removeEventListener("keydown", shortcut);
  }, []);

  return (
    <div className={styles.studio} data-agents-dir="true">
      {offline && (
        <p className="px-5 pt-1 text-xs text-red" role="alert" data-agent-offline="true">
          {td("offline")}
        </p>
      )}
      {!offline && banner && (
        <p className={`px-5 pt-1 text-xs ${banner.ok ? "text-violet" : "text-red"}`} role="status" data-agent-banner={banner.ok ? "ok" : "error"}>
          {banner.text}
        </p>
      )}
      <div className="flex min-h-0 flex-1 bg-card">
        <aside className={`${styles.directory} border-r border-line bg-base`} data-hidden={narrowDetail} aria-label={td("directoryLabel")}>
          <div className="flex shrink-0 items-center gap-2 px-3 pt-3">
            <h2 className="truncate text-[1rem] font-semibold text-txt" title={`${t("description")} · ${t("storedIn")}`}>{t("title")}</h2>
            <span className="rounded-md bg-violet/10 px-2 text-xs tabular-nums text-violet">{visible.length}</span>
            <button type="button" onClick={() => guard(() => setDialog("new"))} data-agent-new title={td("newAgent")} aria-label={td("newAgent")}
              className="ml-auto grid h-[var(--ui-control-h)] w-[var(--ui-control-h)] shrink-0 place-items-center rounded-lg bg-violet text-white"><Plus size={16} /></button>
          </div>
          <AgentDirectoryList
            agents={visible}
            selectedId={selectedId}
            query={query}
            showArchived={showArchived}
            busyOrder={busyAll}
            onSelect={trySelect}
            onQuery={setQuery}
            archivedCount={archiveError ? null : archivedList.length}
            onShowArchived={show => guard(() => {
              setQuery("");
              setShowArchived(show);
              setFeedback(null);
              setTab("identity");
            })}
            onMove={onMove}
            onDrop={onDrop}
            onSetDefault={(id) => void setDefault(id)}
          />
        </aside>
        <section className={styles.detail} data-hidden={!narrowDetail} aria-label={current?.name ?? ""}>
          {current && draft ? (
            <AgentDetail
              agent={current}
              tab={tab}
              key={`${current.id}-${panelEpoch}`}
              onPanelDirtyChange={setPanelDirty}
              onLeave={guard}
              onAgentSaved={onAgentSaved}
              onBack={() => setNarrowDetail(false)}
              onTab={next => { if (next !== tab) guard(() => setTab(next), true); }}
              identity={draft.identity}
              onIdentity={(p) => patchDraft(current.id, (d) => ({ ...d, identity: { ...d.identity, ...p } }))}
              tools={draft.tools}
              onTools={(next) => patchDraft(current.id, (d) => ({ ...d, tools: next }))}
              deny={draft.deny}
              onDeny={(next) => patchDraft(current.id, (d) => ({ ...d, deny: next }))}
              sub={draft.sub}
              onSub={(next) => patchDraft(current.id, (d) => ({ ...d, sub: next }))}
              dirty={dirty}
              panelDirty={panelDirty}
              busy={busy}
              feedback={feedback}
              skillsPanel={AgentSkillsPanel}
              memoryPanel={AgentMemoryPanel}
              instinctsPanel={AgentInstinctsPanel}
              subTypes={subTypes}
              onSubTypeUpdated={(ty) => setSubTypes((prev) => prev.map((x) => (x.name === ty.name ? ty : x)))}
              onSave={() => void save()}
              onDiscard={() => discard(current.id)}
              onStartChat={() => guard(() => startChat(current.id))}
              onOpenHome={() => guard(() => openHome(current.id))}
              onOpenSession={id => guard(() => openSession(id))}
              onSetDefault={() => void setDefault(current.id)}
              onClone={() => guard(() => setCloneSrc(current))}
              onArchive={() => guard(() => setArchiveSrc(current))}
              onRestore={() => void restore(current.id)}
              archived={!!(current.archived || current.archived_at)}
            />
          ) : (
            <div className="flex flex-1 items-center justify-center text-sm text-faint" role="status">
              {showArchived ? archiveError ? t("connError") : td("emptyDir") : g.agents.length === 0 ? t("empty") : td("noMatch")}
            </div>
          )}
        </section>
      </div>

      {dialog === "new" && (
        <NewAgentDialog
          onClose={() => setDialog(null)}
          onCreated={(a) => {
            setDialog(null);
            void reload().then(() => {
              setNarrowDetail(true);
              setFeedback(null);
              setQuery("");
              setShowArchived(false);
              setSelectedId(a.id);
              setTab("identity");
            });
            setBanner({ text: td("create.created", { name: a.name }), ok: true });
          }}
        />
      )}
      {cloneSrc && (
        <CloneAgentDialog
          src={cloneSrc}
          onClose={() => setCloneSrc(null)}
          onDone={(copy) => {
            setCloneSrc(null);
            void reload().then(() => {
              setNarrowDetail(true);
              setFeedback(null);
              setQuery("");
              setSelectedId(copy.id);
              setTab("overview");
            });
            setBanner({ text: td("cloneDlg.copied", { name: copy.name }), ok: true });
          }}
        />
      )}
      {archiveSrc && (
        <ArchiveAgentDialog
          agent={archiveSrc}
          others={g.agents.filter((a) => a.id !== archiveSrc.id)}
          onClose={() => setArchiveSrc(null)}
          onDone={(msg, ok) => {
            setArchiveSrc(null);
            setBanner({ text: msg, ok });
            void reload();
          }}
        />
      )}
      {conflict && (
        <RevisionConflictDialog
          agent={conflict.agent}
          mine={conflict.mine}
          onCancel={() => {
            setConflict(null);
            // 焦点回到原控件（保存按钮）：点击保存时按钮会短暂 disabled 而失焦，
            // 弹窗挂载时记不到它，这里显式归还。
            setTimeout(() => document.querySelector<HTMLElement>("[data-agent-save]")?.focus(), 0);
          }}
          onReload={() => {
            const id = conflict.agent.id;
            setConflict(null);
            discard(id);
            // 「重新读取」必须真的去服务端取：列表里的副本可能还没被 agents.changed
            // 刷新，只丢草稿不拉取会显示更旧的值。
            setBanner({ text: td("conflict.reload"), ok: true });
            void reload();
          }}
        />
      )}
      {pending && current && (
        <dialog ref={confirm} aria-labelledby="agent-leave-title" onCancel={e => { if (busy) e.preventDefault(); else setPending(null); }}
          onKeyDown={e => { if (e.key === "Escape") e.stopPropagation(); }}
          className="m-auto w-[min(420px,92vw)] rounded-2xl border border-line bg-card p-5 text-txt shadow-xl backdrop:bg-black/40">
          <h3 id="agent-leave-title" className="font-semibold">{td("identity.unsavedTitle")}</h3>
          <p className="my-4 break-words text-sm text-muted">{panelDirty ? ts("independent") : td("identity.unsavedBody", { name: current.name })}</p>
          <div className="flex flex-wrap justify-end gap-3 text-sm">
            <button type="button" disabled={busy} onClick={() => setPending(null)}>{ts("cancel")}</button>
            <button type="button" disabled={busy} className="text-red" onClick={() => {
              if (panelDirty) {
                setPanelDirty(false);
                setPanelEpoch(n => n + 1);
                // 放弃独立面板后，主表单仍需单独选择保存、放弃或取消。
                if (!pending.panelOnly && dirty) return;
              }
              if (!pending.panelOnly) discard(current.id);
              setPending(null);
              pending.run();
            }}>{td("identity.discard")}</button>
            {!panelDirty && <button type="button" disabled={busy || !draft?.identity.name.trim()}
              className="rounded-lg bg-violet px-3 py-2 text-white disabled:opacity-50" onClick={async () => {
                const ok = await save(current);
                setPending(null);
                if (ok) pending.run();
              }}>{ts("saveContinue")}</button>}
          </div>
        </dialog>
      )}
    </div>
  );
}
