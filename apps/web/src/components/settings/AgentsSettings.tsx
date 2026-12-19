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

import { useEffect, useMemo, useState } from "react";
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
  type SubDraft,
  filterAgents,
  dropAgent,
  moveAgent,
  type SaveInput,
} from "@/lib/agents/agentDirectory";
import { AgentDirectoryList } from "./agents/AgentDirectoryList";
import { AgentDetail } from "./agents/AgentDetail";
import type { DetailTab } from "./agents/AgentOverviewTab";
import type { SubagentTabState } from "./agents/AgentSubagentsTab";
import { ArchiveAgentDialog, CloneAgentDialog, NewAgentDialog, RevisionConflictDialog } from "./agents/AgentDialogs";
import { ConfirmModal } from "@/components/ConfirmModal";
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
  baseRevision: number;
};

function draftsOf(a: AgentConfig): Drafts {
  return {
    identity: identityDraftOf(a),
    tools: [...(a.tools_allow ?? [])],
    deny: [...(a.connectors_deny ?? [])],
    sub: { types: null, draft: {} },
    baseRevision: a.revision ?? 0,
  };
}

export function AgentsSettings() {
  const g = useGinno();
  const t = useTranslations("settings.agents");
  const td = useTranslations("settings.agents.dir");
  const router = useRouter();
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [tab, setTab] = useState<DetailTab>("overview");
  const [query, setQuery] = useState("");
  const [showArchived, setShowArchived] = useState(false);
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
  const [pendingSelect, setPendingSelect] = useState<string | null>(null);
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

  const all = useMemo(() => [...g.agents, ...archivedList], [g.agents, archivedList]);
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
    if (!showArchived) {
      setArchivedList([]);
      return;
    }
    let alive = true;
    api
      .listAgents({ includeArchived: true })
      .then((r) => alive && setArchivedList(r.filter((a) => a.archived)))
      .catch(() => {});
    return () => {
      alive = false;
    };
  }, [showArchived, g.agents]);

  // 选中项跟随列表：首次选默认人；被删 / 取消显示归档后回落。
  useEffect(() => {
    if (selectedId && all.some((a) => a.id === selectedId)) return;
    const next = g.agents.find((a) => a.is_default) ?? g.agents[0] ?? null;
    setSelectedId(next?.id ?? null);
  }, [all, g.agents, selectedId]);

  const isDirty = (id: string): boolean => {
    const a = all.find((x) => x.id === id);
    const d = drafts[id];
    if (!a || !d) return false;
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
    const base = drafts[id] ?? draftsOf(all.find((x) => x.id === id)!);
    setDrafts((m) => ({ ...m, [id]: fn(base) }));
    setFeedback(null);
  };

  const trySelect = (id: string) => {
    // 窄屏（P10-01）：目录与详情互斥显示。点当前已选中的行也要能进详情——
    // 否则首屏选中的默认人在 390px 下永远打不开。
    if (id === selectedId) {
      setNarrowDetail(true);
      return;
    }
    if (selectedId && isDirty(selectedId)) {
      setPendingSelect(id);
      return;
    }
    setSelectedId(id);
    setTab("overview");
    setFeedback(null);
    setNarrowDetail(true);
  };

  const reload = async () => {
    await g.reloadAgents();
    if (showArchived) {
      try {
        const r = await api.listAgents({ includeArchived: true });
        setArchivedList(r.filter((a) => a.archived));
      } catch {
        /* keep last */
      }
    }
  };

  const payloadFor = (a: AgentConfig, d: Drafts): Record<string, unknown> =>
    buildSavePayload({
      // 乐观并发以「草稿基于的版本」为准（见 Drafts.baseRevision）。
      agent: { ...a, revision: d.baseRevision },
      identity: d.identity,
      tools: d.tools,
      connectorsDeny: d.deny,
      subTypes: d.sub.types,
      subDraft: d.sub.draft,
    } as SaveInput);

  async function save(a: AgentConfig = current!): Promise<boolean> {
    if (!a || a.archived || a.archived_at) return false;
    const d = drafts[a.id] ?? draftsOf(a);
    const payload = payloadFor(a, d);
    setBusy(true);
    setFeedback(null);
    try {
      const r = await api.updateAgent(a.id, payload as never);
      if (r.ok) {
        // 保存后草稿回落到服务端回传值（含 revision）；子智能体页签保留已加载的
        // 类型表，只把草稿重置为已保存绑定，避免「类型表未加载」把页面打回骨架。
        const savedAgent = r.agent ?? a;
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
          next[a.id] = fresh;
          return next;
        });
        const time = new Date((r.saved_at ?? 0) * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
        setFeedback({ text: td("identity.saved", { time, n: r.affected_sessions ?? 0 }), ok: true });
        await reload();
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
  const onDrop = (src: string, dst: string | null) => persistOrder(dropAgent(activeOrder(), src, dst));

  async function setDefault(id: string) {
    const r = await api.setDefaultAgent(id);
    if (r.ok) await reload();
    else setBanner({ text: r.error || t("saveFailed"), ok: false });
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
    const r = await api.restoreAgent(id);
    setBanner(r.ok ? { text: td("restore"), ok: true } : { text: r.error || t("saveFailed"), ok: false });
    await reload();
  }

  const busyAll = busy || busyOrder;

  return (
    // 不占满固定高度：面板本身可滚动（SettingsView 的 overflow-y-auto），两栏各自
    // 用 sticky（目录 top / 详情头 top、保存条 bottom）保持可见，避免整页出现第二滚动条。
    <div className="flex flex-col" data-agents-dir="true">
      <div className="flex min-h-11 items-center gap-3 px-5 pt-4">
        <h2 className="text-lg font-semibold text-txt">{t("title")}</h2>
        <button
          type="button"
          onClick={() => setDialog("new")}
          data-agent-new
          className="ml-auto min-h-11 rounded-lg bg-violet px-4 text-sm font-medium text-white hover:opacity-90"
        >
          {td("newAgent")}
        </button>
      </div>
      <p className="px-5 text-xs text-faint">{t("description")} {t("storedIn")}</p>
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
      <div className="mt-3 flex min-h-0 flex-1 gap-3 px-5 pb-5">
        <aside
          className={`sticky top-2 max-h-[calc(100vh-9.5rem)] min-h-0 w-64 shrink-0 self-start rounded-xl border border-line bg-card ${narrowDetail ? "hidden md:flex md:flex-col" : "flex flex-col"}`}
          aria-label={td("directoryLabel")}
        >
          <AgentDirectoryList
            agents={visible}
            selectedId={selectedId}
            query={query}
            showArchived={showArchived}
            busyOrder={busyAll}
            onSelect={trySelect}
            onQuery={setQuery}
            onShowArchived={setShowArchived}
            onMove={onMove}
            onDrop={onDrop}
            onSetDefault={(id) => void setDefault(id)}
          />
        </aside>
        <section className={`min-h-0 min-w-0 flex-1 rounded-xl border border-line bg-card ${narrowDetail ? "flex flex-col" : "hidden md:flex md:flex-col"}`} aria-label={current?.name ?? ""}>
          {/* 窄屏「← 目录」放在详情文档流顶部（不悬浮、不压保存条 / 最后一项）；键盘可达。 */}
          {narrowDetail && (
            <div className="border-b border-line px-5 py-2 md:hidden">
              <button
                type="button"
                onClick={() => setNarrowDetail(false)}
                data-agent-back-to-directory
                className="min-h-11 rounded-lg border border-line bg-card px-3 text-sm text-txt hover:border-violet/30"
              >
                ← {td("directoryLabel")}
              </button>
            </div>
          )}
          {current && draft ? (
            <AgentDetail
              agent={current}
              tab={tab}
              onTab={setTab}
              identity={draft.identity}
              onIdentity={(p) => patchDraft(current.id, (d) => ({ ...d, identity: { ...d.identity, ...p } }))}
              tools={draft.tools}
              onTools={(next) => patchDraft(current.id, (d) => ({ ...d, tools: next }))}
              deny={draft.deny}
              onDeny={(next) => patchDraft(current.id, (d) => ({ ...d, deny: next }))}
              sub={draft.sub}
              onSub={(next) => patchDraft(current.id, (d) => ({ ...d, sub: next }))}
              dirty={isDirty(current.id)}
              busy={busy}
              feedback={feedback}
              skillsPanel={AgentSkillsPanel}
              memoryPanel={AgentMemoryPanel}
              instinctsPanel={AgentInstinctsPanel}
              subTypes={subTypes}
              onSubTypeUpdated={(ty) => setSubTypes((prev) => prev.map((x) => (x.name === ty.name ? ty : x)))}
              onSave={() => void save()}
              onDiscard={() => discard(current.id)}
              onStartChat={() => startChat(current.id)}
              onOpenHome={() => openHome(current.id)}
              onOpenSession={openSession}
              onSetDefault={() => void setDefault(current.id)}
              onClone={() => setCloneSrc(current)}
              onArchive={() => setArchiveSrc(current)}
              onRestore={() => void restore(current.id)}
              archived={!!(current.archived || current.archived_at)}
            />
          ) : (
            <div className="flex flex-1 items-center justify-center text-sm text-faint" role="status">
              {g.agents.length === 0 ? t("empty") : td("noMatch")}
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
      {pendingSelect && current && (
        <ConfirmModal
          title={td("identity.unsavedTitle")}
          message={td("identity.unsavedBody", { name: current.name })}
          confirmLabel={td("identity.discard")}
          onConfirm={() => {
            const id = pendingSelect;
            discard(current.id);
            setPendingSelect(null);
            setSelectedId(id);
          }}
          onCancel={() => setPendingSelect(null)}
        />
      )}
    </div>
  );
}
