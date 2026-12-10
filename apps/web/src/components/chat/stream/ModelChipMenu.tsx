"use client";

// ModelChipMenu — composer 的模型 chip 与下拉菜单（自 ChatStream.tsx 机械拆出，
// 渲染逐字一致）：per-session provider/model 切换；home 态为「首条消息将生效」
// 的选择（含 agent 绑定与应用默认的解析结果）。thinking-effort-design §5：
// 各模型行可展开「Thinking」分组，chip 上以角标显示非 auto 档。

import { useState } from "react";
import { ChevronDown, ChevronRight, Globe, Server } from "lucide-react";
import { useTranslations } from "next-intl";
import type { AgentConfig, ProviderConfig } from "@/lib/types";
import type { SessionMeta, ThinkingEffort } from "@/lib/types";
import { useA2aPeers } from "@/lib/useA2aPeers";
import { menuEfforts, modelEffortLevels, normalizeHomeEffort } from "../modelEfforts";

// chip 角标缩写（locale 无关）;auto 不占宽。
const EFFORT_BADGE: Record<string, string> = {
  off: "OFF",
  low: "LO",
  medium: "MED",
  high: "HI",
  xhigh: "XHI",
  max: "MAX",
  ultra: "ULTRA",
};

export function ModelChipMenu({
  session,
  label,
  homeModelSource,
  targetAgent,
  homeEffective,
  enabledProviders,
  thinkingEffort,
  open,
  onToggle,
  onClose,
  onPick,
  onPickModelEffort,
  saving = false,
}: {
  session: SessionMeta | null;
  label: string;
  homeModelSource: "picked" | "agent" | "default";
  targetAgent: AgentConfig | null;
  homeEffective: { provider?: string; model?: string };
  enabledProviders: Array<[string, ProviderConfig]>;
  /** 当前思考档位（"auto" = 跟随 provider 配置）。 */
  thinkingEffort: string;
  open: boolean;
  saving?: boolean;
  onToggle: () => void;
  onClose: () => void;
  onPick: (pid: string, model: string) => void;
  /** 选模型 + 设思考档位的原子回调（合并成单条 PATCH，根除并发覆盖竞态）。 */
  onPickModelEffort: (pid: string, model: string, effort: ThinkingEffort) => void;
}) {
  const tc = useTranslations("chat");
  // 远端会话（remote-session-design.md）：模型由远端节点自己的配置决定——
  // api/stream/remote_turn.py 完全不读 model/provider，本地切换是误导性死
  // 控件。这里整 chip 禁用（不可点开菜单），tooltip 明确告知归属；label 换
  // 成 peer 名（与 RemotePeerBadge 同一数据源/回退语义：解析不到显示 slug），
  // 不再展示本地 session.model（那是本地默认值，与远端实际模型无关）。
  // useModelPick 的两个 pick 函数另有 fail-closed 守卫（纵深防御）。
  const remotePeer = session?.remote_peer || null;
  const peers = useA2aPeers(!!remotePeer);
  // 显示名三级回退：session 载荷真源（后端 PeerStore 就地解析，无竞态窗口）
  // → 本地 peers 查找（旧 sidecar 兼容）→ slug 本身。此前只有后两级，
  // useA2aPeers 落定前 {name} 占位符闪 slug（i18n 错位，e2e flaky 根因）。
  const remoteName = remotePeer
    ? session?.remote_peer_name ||
      peers.find((p) => p.slug === remotePeer)?.name ||
      remotePeer
    : "";
  // 手风琴内联（2026-11-14 用户反馈「选模型还要点两次+难度要优化」）：
  // 点模型行 = 选择 + 关闭（一次完成）；行尾箭头 = 内联展开该模型的思考
  // 强度档（不跳页、无返回键），点强度档 = 选模型+设档+关闭。取代旧二级
  // 导航（旧版点模型强制跳二级，选模型还得点返回，改强度又要进二级）。
  const [expanded, setExpanded] = useState<string | null>(null);
  const effortLabel: Record<string, string> = {
    auto: tc("model.thinkingAuto"),
    off: tc("model.thinkingOff"),
    low: tc("model.thinkingLow"),
    medium: tc("model.thinkingMedium"),
    high: tc("model.thinkingHigh"),
    xhigh: tc("model.thinkingXhigh"),
    max: tc("model.thinkingMax"),
    ultra: tc("model.thinkingUltra"),
  };
  const currentProvider = session ? session.provider : homeEffective.provider;
  const currentModel = session ? session.model : homeEffective.model;
  const currentLevels = modelEffortLevels(
    enabledProviders.find(([id]) => id === currentProvider)?.[1], currentModel,
  );
  // 老会话仍可能有 off。普通模型保留 OFF，Codex 显示兼容档位。
  const activeEffort = thinkingEffort === "off" ? normalizeHomeEffort("off", currentLevels) : thinkingEffort;
  return (
    <div className="relative min-w-0 max-w-full">
      <button
        type="button"
        onClick={onToggle}
        disabled={!!remotePeer || saving}
        data-testid={remotePeer ? "model-chip-remote" : undefined}
        title={
          remotePeer
            ? tc("model-remote-title", { name: remoteName })
            : session
              ? tc("model.switchTitle")
              : homeModelSource === "agent"
                ? tc("model.fromAgentTitle", {
                    agent: targetAgent?.name ?? "",
                    model: label,
                  })
                : homeModelSource === "default"
                  ? tc("model.fromDefaultTitle", { model: label })
                  : tc("model.pickTitle")
        }
        className="flex max-w-full items-center gap-1.5 rounded-md border border-line2 bg-card px-2 py-1 text-xs text-muted hover:border-line hover:bg-card2 hover:text-txt disabled:cursor-not-allowed disabled:opacity-50 disabled:hover:border-line2 disabled:hover:bg-card disabled:hover:text-muted"
      >
        {remotePeer ? (
          <Server className="h-3.5 w-3.5 shrink-0" />
        ) : (
          <Globe className="h-3.5 w-3.5 shrink-0" />
        )}
        <span className="min-w-0 max-w-[160px] truncate font-medium">
          {remotePeer ? remoteName : label}
        </span>
        {!remotePeer && EFFORT_BADGE[activeEffort] && (
          <span
            className="shrink-0 rounded border border-violet/40 px-1 text-[9px] leading-4 font-medium text-violet"
            title={tc("model.thinkingTitle")}
          >
            {EFFORT_BADGE[activeEffort]}
          </span>
        )}
        {!remotePeer && <ChevronDown className="h-3 w-3 shrink-0 opacity-70" />}
      </button>
      {open && !remotePeer && (
        <>
          <div className="fixed inset-0 z-40" onClick={onClose} />
          <div className="absolute bottom-full right-0 z-50 mb-1 w-72 max-w-[min(18rem,calc(100vw-2rem))] rounded-lg border border-line bg-card py-1 shadow-xl">
            <div>
            {enabledProviders.length === 0 && (
              <div className="px-3 py-2 text-xs text-faint">
                {tc("model.noProviders")}
              </div>
            )}
            {enabledProviders.map(([pid, p]) => {
              const models = (
                Array.isArray(p.models) && p.models.length
                  ? p.models
                  : [p.default_model || p.model || ""]
              ).filter((m): m is string => !!m);
              const curProvider = session ? session.provider : homeEffective?.provider;
              const curModel = session ? session.model : homeEffective?.model;
              return (
                <div key={pid} data-model-provider-id={pid}>
                  <div className="px-3 pb-0.5 pt-1.5 text-[10px] uppercase tracking-wider text-faint">
                    {p.name || pid}
                  </div>
                  {models.length === 0 ? (
                    <div className="px-3 py-1 text-[11px] text-faint">
                      {tc("model.noModels")}
                    </div>
                  ) : (
                    models.map((m) => {
                      const on = curProvider === pid && curModel === m;
                      const key = `${pid}:${m}`;
                      const isOpen = expanded === key;
                      const levels = modelEffortLevels(p, m);
                      const efforts = menuEfforts(levels);
                      const effortDisabled = levels === undefined && p.thinking_mode === "none";
                      return (
                        <div key={key} data-chat-model-id={m}>
                          <div className={`flex items-center gap-2 px-3 hover:bg-card2 ${
                            on ? "text-txt" : "text-muted"
                          }`}>
                            <button
                              type="button"
                              onClick={() => {
                                onPick(pid, m);
                                onClose();
                              }}
                              className="flex min-w-0 flex-1 items-center gap-2 py-1.5 text-left text-xs"
                            >
                              <span aria-hidden="true" className={on ? "" : "opacity-0"}>✓</span>
                              <span className="min-w-0 flex-1 truncate">{m}</span>
                            </button>
                            <button
                              type="button"
                              role="button"
                              title={tc("model.thinkingTitle")}
                              aria-label={tc("model.thinkingModelAria", { model: m })}
                              aria-expanded={isOpen}
                              data-model-efforts-toggle
                              onClick={() => setExpanded(isOpen ? null : key)}
                              className="-m-1 flex shrink-0 items-center gap-1 rounded p-1 text-faint hover:bg-line2/60 hover:text-txt"
                            >
                              {on && EFFORT_BADGE[activeEffort] && (
                                <span className="text-[9px] font-medium text-violet">
                                  {EFFORT_BADGE[activeEffort]}
                                </span>
                              )}
                              <ChevronRight
                                className={`h-3 w-3 transition-transform ${isOpen ? "rotate-90" : ""}`}
                              />
                            </button>
                          </div>
                          {isOpen && !effortDisabled && (
                            <div className="mb-1 ml-6 flex flex-wrap gap-1 px-3">
                              {efforts.map((e) => {
                                const eOn = activeEffort === e && on;
                                return (
                                  <button
                                    key={e}
                                    data-thinking-effort={e}
                                    aria-pressed={eOn}
                                    onClick={() => {
                                      onPickModelEffort(pid, m, e);
                                      onClose();
                                    }}
                                    title={e === "auto" ? tc("model.thinkingAutoHint") : undefined}
                                    className={`rounded-full border px-2 py-0.5 text-[10px] transition-colors ${
                                      eOn
                                        ? "border-violet bg-violet/15 text-violet"
                                        : "border-line text-faint hover:border-line2 hover:text-muted"
                                    }`}
                                  >
                                    {effortLabel[e]}
                                  </button>
                                );
                              })}
                            </div>
                          )}
                          {isOpen && effortDisabled && (
                            <div className="mb-1 ml-6 px-3 text-[10px] text-faint">
                              {tc("model.thinkingUnsupported")}
                            </div>
                          )}
                        </div>
                      );
                    })
                  )}
                </div>
              );
            })}
            </div>
            <div className="mt-1 border-t border-line px-3 pt-1 text-[10px] text-faint">
              {tc(session ? "model.footnote" : "model.footnoteHome")}
            </div>
          </div>
        </>
      )}
    </div>
  );
}
