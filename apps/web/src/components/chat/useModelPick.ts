"use client";

// useModelPick — composer 模型 chip 的选择逻辑（自 ChatStream.tsx 机械拆出，
// 行为零变化）：home 态的待生效模型/挂载目录、服务端热切（pickModel），以及
// chip 展示用的解析（homeEffective / modelChipLabel 等）。

import { useCallback, useEffect, useRef, useState } from "react";
import { useRouter } from "next/navigation";
import { useTranslations } from "next-intl";
import { useGinno } from "@/lib/store";
import * as api from "@/lib/runtime";
import { pushNotice } from "@/lib/notice";
import type { ReasoningMode, ServiceTier, SessionMeta, ThinkingEffort } from "@/lib/types";
import { inheritHomeEffort, modelEffortLevels, normalizeHomeEffort } from "./modelEfforts";
import { parsePeerTarget } from "./stream/peerTarget";
import { resolveDraftAgentId } from "@/lib/draftTarget";

interface ModelPickDeps {
  g: ReturnType<typeof useGinno>;
  session: SessionMeta | null;
  target: string | null;
}

export function useModelPick({ g, session, target }: ModelPickDeps) {
  const tc = useTranslations("chat");
  const router = useRouter();

  // Home-state model pick (composer model chip, M3) consumed on lazy creation.
  // thinking_effort 混在同一个对象里(thinking-effort-design §5):随
  // createAndSend 的 ...(homeModel ?? {}) 一并下发。
  const [homeChoice, setHomeChoice] = useState<
    { provider: string; model: string; thinking_effort?: ThinkingEffort; reasoning_mode?: ReasoningMode; service_tier?: ServiceTier } | undefined
  >(undefined);
  const homeCreatingRef = useRef(false);

  // 首页待挂载目录(home-mount-picker-design.md §2.3)：随首条消息的建会话请求
  // 生效，会话打开后 TopBar chip 以同一批 id 接管。初始值/发送后重置值都是
  // 库里 auto_mount 条目——手动改动只活到本次发送。
  const [pendingMounts, setPendingMounts] = useState<{ ids: string[]; primary: string | null }>({
    ids: [],
    primary: null,
  });
  const resetPendingMounts = useCallback(async () => {
    try {
      const r = await api.listFolders();
      const autos = (r.folders || []).filter((f) => f.auto_mount);
      setPendingMounts(
        autos.length ? { ids: autos.map((f) => f.id), primary: autos[0].id } : { ids: [], primary: null },
      );
    } catch {
      /* 无 sidecar：保持空 pending，chip 仍可手输路径 */
    }
  }, []);
  // 仅组件挂载时预填一次；发送成功后的重置在 createAndSend 里显式触发。
  useEffect(() => {
    void resetPendingMounts();
  }, [resetPendingMounts]);

  // ── composer inline controls (open-experience redesign M3) ──────────────
  // Model chip = per-session provider/model switch. In-place on the server
  // (model-assignment-design.md §3.2): the running graph resolves its model
  // per LLM call, so switching mid-turn takes effect at the next step — no
  // socket cycle, no stream interruption.
  const [modelOpen, setModelOpen] = useState(false);
  const pendingSessions = useRef(new Map<string, Promise<boolean>>());
  const [pendingIds, setPendingIds] = useState<string[]>([]);
  const pendingModelSave = (id: string) => pendingSessions.current.get(id);

  async function saveForSession(id: string, action: () => Promise<boolean>) {
    const pending = pendingSessions.current;
    if (pending.has(id)) return;
    const completion = action().finally(() => {
      pending.delete(id);
      setPendingIds([...pending.keys()]);
    });
    pending.set(id, completion);
    setPendingIds([...pending.keys()]);
    await completion;
  }

  function modelSwitchFailed(model: string) {
    pushNotice("error", tc("notice.modelSwitchFailed", { model }), {
      source: "model",
      duration: 0,
      action: {
        label: tc("notice.openModelSettings"),
        onClick: () => router.push("/settings/connections/model-api"),
      },
    });
  }

  const enabledProviders = Object.entries(g.providers).filter(([, p]) => p.enabled);

  // At home nothing is chosen yet, so the chip should name what WOULD be used —
// the default provider's own model — not the provider id. A bare "custom" there
// reads as a model name and looks unchangeable (the "default is customer"
// report), and the id is the one thing the user cannot act on.
  const defaultProviderCfg = g.providers[g.defaultProvider];
  // 生效模型解析——镜像服务端 _resolve_provider_model / provider_is_deliberate
  // 的优先级:显式选择 > 目标 agent 的 deliberate 绑定 > 全局默认。chip 显示
  // 什么,首个会话就用什么;此前 label 只认全局默认、懒创建又只在主动点选时
  // 才下发,agent 绑定在服务端悄悄接管——「选了 glm 进去变 qwen」的根因。
  // 目标人解析与创建/发送共用（draftTarget.ts，P02 优先级：显式 > 入口 > 默认 > 首个）。
  const targetAgent =
    g.agents.find((a) => a.id === resolveDraftAgentId({ target, draftAgentId: g.draftAgentId, agents: g.agents })) ?? null;
  const agentBindingPid =
    targetAgent?.provider &&
    (targetAgent.provider !== "custom" || targetAgent.provider_explicit) &&
    g.providers[targetAgent.provider]?.enabled
      ? targetAgent.provider
      : null;
  const homeProvider = agentBindingPid ?? g.defaultProvider;
  const homeProviderCfg = g.providers[homeProvider];
  const homeEffective = homeChoice
    ? { provider: homeChoice.provider, model: homeChoice.model }
    : {
        provider: homeProvider,
        model: targetAgent?.model || homeProviderCfg?.default_model || homeProviderCfg?.model || "",
      };
  const homeModelSource: "picked" | "agent" | "default" = homeChoice
    ? "picked"
    : agentBindingPid || targetAgent?.model
      ? "agent"
      : "default";
  const modelChipLabel = session
    ? session.model || session.provider
    : homeEffective.model ||
      homeEffective.provider ||
      defaultProviderCfg?.name ||
      g.defaultProvider;

  const homeLevels = modelEffortLevels(g.providers[homeEffective.provider], homeEffective.model);
  const homeEffort = normalizeHomeEffort(homeChoice?.thinking_effort ?? targetAgent?.thinking_effort, homeLevels);
  // 两个建会话入口共用草稿，当前绑定决定可见能力。
  const provider = session ? session.provider : homeEffective.provider;
  const model = session ? session.model : homeEffective.model;
  const config = g.providers[provider];
  const remoteTarget = session ? null : parsePeerTarget(target);
  const localChat = session
    ? !session.remote_peer && !session.sync_readonly && !session.channel && (!session.type || session.type === "main" || session.type === "quick")
    : !remoteTarget;
  const localCodex = localChat && config?.enabled && config.model_tags?.[model]?.tag === "codex";
  const serviceTiers = localCodex && ["openai", "openai-compatible", "openai-responses"].includes(config.protocol)
    ? config.model_service_tiers?.[model] ?? [] : [];
  const savedTier = session ? session.service_tier : homeChoice?.service_tier;
  const serviceTier = savedTier && serviceTiers.includes(savedTier) ? savedTier : "follow";
  const levels = modelEffortLevels(config, model);
  const modes = config?.model_reasoning_modes?.[model];
  const persistentAvailable = !!(localCodex && config.protocol === "openai-responses" && model && Array.isArray(modes) && modes.includes("persistent"));
  const persistent = persistentAvailable && (session ?? homeChoice)?.reasoning_mode === "persistent";
  const homeModel = homeChoice && !remoteTarget ? {
    ...homeChoice,
    reasoning_mode: !session && persistent ? "persistent" as const : homeChoice.reasoning_mode === "standard" ? "standard" as const : undefined,
    thinking_effort: homeChoice.thinking_effort === undefined ? undefined : homeEffort,
    service_tier: !session && serviceTier !== "follow" ? serviceTier : undefined,
  } : undefined;
  const thinkingEffort = persistent ? "auto" : session ? session.thinking_effort || "auto" : homeEffort;
  // Explicit consent belongs to one draft. Never revive it after a capability change.
  useEffect(() => {
    if (homeChoice?.reasoning_mode === "persistent" && (session || !persistentAvailable)) {
      setHomeChoice((choice) => choice && { ...choice, reasoning_mode: undefined });
    }
  }, [session, homeChoice?.reasoning_mode, persistentAvailable]);
  const modelSaving = !!session && pendingIds.includes(session.id);

  useEffect(() => {
    if (homeChoice?.service_tier && (session || serviceTier === "follow")) {
      setHomeChoice((choice) => choice ? { ...choice, service_tier: undefined } : choice);
    }
  }, [session, homeChoice?.service_tier, serviceTier]);

  async function pickServiceTier(tier: ServiceTier) {
    if (tier === serviceTier || !serviceTiers.includes(tier)) return;
    if (!session) {
      setHomeChoice({ ...homeModel, provider, model, service_tier: tier === "follow" ? undefined : tier });
      return;
    }
    await saveForSession(session.id, async () => {
      try {
        const result = await api.patchSession(session.id, {
          service_tier: tier, expected_provider: provider, expected_model: model,
        });
        if (!result?.ok || result.session?.service_tier !== tier || result.session.provider !== provider || result.session.model !== model) {
          if (result?.code === "session_model_changed") await g.reloadSessions();
          throw new Error("service tier update rejected");
        }
        g.applySessionPatch(session.id, { service_tier: tier }, { provider, model, service_tier: session.service_tier });
        return true;
      } catch {
        pushNotice("error", tc("serviceTier.saveFailed"), { source: "model", inbox: false });
        return false;
      }
    });
  }

  async function pickModel(pid: string, next: string) {
    setModelOpen(false);
    if (session?.remote_peer) return;
    if (pid === provider && next === model) return;
    const destination = g.providers[pid];
    const supported = modelEffortLevels(destination, next);
    const inherited = !supported && destination?.thinking_mode === "none" ? "auto"
      : inheritHomeEffort(thinkingEffort, levels, supported);
    await pickModelAndThinking(pid, next, inherited, "standard", true);
  }

  // All changes except speed are atomic. Commit only acknowledged fields, so a
  // failed request never overwrites a concurrent change from another window.
  async function pickModelAndThinking(pid: string, next: string, value: ThinkingEffort, mode: ReasoningMode = "standard", inherited = false) {
    setModelOpen(false);
    if (session?.remote_peer) return;
    if (!next || remoteTarget || session?.sync_readonly) return;
    const changed = pid !== provider || next !== model;
    if (mode === "persistent" && (changed || !persistentAvailable)) return;
    const effort = mode === "persistent" ? "auto" : value;
    const selection = { provider: pid, model: next, thinking_effort: effort, reasoning_mode: mode };
    function feedback() {
      const notes: string[] = [];
      if (changed && persistent) notes.push(tc("model.persistentReset"));
      if (inherited && thinkingEffort !== effort && effort === "auto") notes.push(tc("model.thinkingReset"));
      if (inherited && thinkingEffort !== effort && effort !== "auto") notes.push(tc("model.adjusted", { level: tc(`model.level.${effort}`) }));
      if (changed && savedTier && savedTier !== "follow") notes.push(tc("serviceTier.reset"));
      if (notes.length) pushNotice("info", notes.join(" · "), { source: "model", inbox: false });
    }
    if (!session) {
      setHomeChoice({ ...selection, service_tier: changed ? undefined : homeChoice?.service_tier });
      feedback();
      return;
    }
    await saveForSession(session.id, async () => {
      try {
        const r = await api.patchSession(session.id, selection);
        const saved = r?.session;
        if (!r?.ok || !saved || saved.provider !== pid || saved.model !== next ||
            (saved.thinking_effort ?? "auto") !== effort ||
            (saved.reasoning_mode ?? "standard") !== mode ||
            (session.reasoning_mode === "persistent" && !saved.reasoning_mode) ||
            (changed && (saved.service_tier ?? "follow") !== "follow")) {
          throw new Error("Unconfirmed model selection");
        }
        g.applySessionPatch(session.id, changed ? { ...selection, service_tier: "follow" } : selection,
          { provider, model, thinking_effort: session.thinking_effort, reasoning_mode: session.reasoning_mode });
        feedback();
        return true;
      } catch {
        if (changed) modelSwitchFailed(next);
        else pushNotice("error", tc(mode === "persistent" ? "model.persistentFailed" : "notice.thinkingSwitchFailed"), { source: "model", inbox: false });
        return false;
      }
    });
  }

  return {
    homeModel, homeCreatingRef, pendingMounts, setPendingMounts, resetPendingMounts,
    modelOpen, setModelOpen, pickModel, enabledProviders, defaultProviderCfg,
    targetAgent, agentBindingPid, homeEffective, homeModelSource, modelChipLabel,
    thinkingEffort, pickModelAndThinking, remoteTarget, persistent, persistentAvailable,
    effortLevels: levels ?? (config?.thinking_mode === "none" ? [] : undefined),
    pickThinking: (choice: ThinkingEffort | "persistent") => choice === "persistent"
      ? pickModelAndThinking(provider, model, "auto", "persistent")
      : pickModelAndThinking(provider, model, choice),
    serviceTier, serviceTiers, pickServiceTier, modelSaving, pendingModelSave,
    serviceTierBinding: JSON.stringify([session?.id, provider, model]),
  };
}
