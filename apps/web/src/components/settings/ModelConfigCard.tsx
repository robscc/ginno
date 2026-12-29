"use client";

import { useEffect, useId, useRef, type ReactNode } from "react";
import { useTranslations } from "next-intl";
import { ChevronUp, AudioLines, Layers, Plug, Sparkles, Star, Trash2 } from "lucide-react";
import type { ModelConfig, ModelProtocol } from "@/lib/types";
import { hostOf, PROTOCOL_LABEL, protocolBadge, relTimeParts } from "./modelConfigShared";

// One saved model config in the list. 卡片化（2026-10-17，对齐 AgentsSettings
// 的卡片语言）：默认收起为摘要卡，点击展开为 col-span-full 编辑体（children =
// ModelConfigForm embedded）。展开/收起走 grid-rows 0fr↔1fr
// 动画，与 agent 卡逐字同一手感。所有写操作仍走父组件回调（PUT 是全量替换，
// 列表归父级所有）。头行右侧按钮区整体 stopPropagation：点按钮不触发展开。
// 铅笔按钮已移除——点击卡片即编辑（agents 语义）。
// 键盘入口（ui-style「模型名用独立按钮打开编辑」）：模型名是真正的 <button>，
// Enter/Space 打开；右侧开关/按钮区 stopPropagation 不触发展开；展开态 Esc 收起。

// 协议 → 图标：色取协议徽标色（protocolBadge），与 agent 卡的 hex+"22" chip 同手法。
const PROTOCOL_ICON: Record<ModelProtocol, typeof Plug> = {
  anthropic: Sparkles,
  "openai-compatible": Plug,
  "openai-responses": Layers,
};

function Toggle({ on, onClick, label, disabled }: { disabled?: boolean; on: boolean; onClick: () => void; label: string }) {
  return (
    <button
      type="button"
      role="switch"
      disabled={disabled}
      aria-checked={on}
      aria-label={label}
      onClick={onClick}
      className="ui-action-icon shrink-0 px-0"
    >
      <span className="relative h-5 w-9 rounded-full transition-colors"
        style={{ background: on ? "#8b5cf6" : "#34343f" }}
      >
        <span
          className="absolute top-0.5 h-4 w-4 rounded-full bg-white transition-all"
          style={{ left: on ? "18px" : "2px" }}
        />
      </span>
    </button>
  );
}

// Persisted verify state: green with a relative time, yellow past 7 days,
// red when the last verify failed, gray when never verified.
function VerifyDot({ cfg }: { cfg: ModelConfig }) {
  const t = useTranslations("settings.model");
  if (cfg.last_error) {
    return (
      <span className="flex items-center gap-1.5 text-[11px] text-faint" title={cfg.last_error}>
        <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-red" />
        {t("verifyFailed")}
      </span>
    );
  }
  if (cfg.verified_at) {
    const stale = Date.now() / 1000 - cfg.verified_at > 7 * 86400;
    const p = relTimeParts(cfg.verified_at);
    const when = p.key === "justNow" ? t("justNow") : t(p.key, { count: p.count });
    return (
      <span
        className={`flex items-center gap-1.5 text-[11px] ${stale ? "text-yellow" : "text-faint"}`}
        title={stale ? t("lastVerified", { time: when }) : undefined}
      >
        <span className={`h-1.5 w-1.5 shrink-0 rounded-full ${stale ? "bg-yellow" : "bg-green"}`} />
        {stale ? t("reverify") : t("verified", { time: when })}
      </span>
    );
  }
  return (
    <span className="flex items-center gap-1.5 text-[11px] text-faint">
      <span className="h-1.5 w-1.5 shrink-0 rounded-full" style={{ background: "#71717a" }} />
      {t("notVerified")}
    </span>
  );
}

export function ModelConfigCard({
  cfg,
  isDefault,
  busy,
  writeDisabled,
  open,
  onOpen,
  onClose,
  onToggle,
  onSetDefault,
  confirmation,
  onAsk,
  onDelete,
  children,
}: {
  cfg: ModelConfig;
  isDefault: boolean;
  busy?: boolean;
  writeDisabled?: boolean;
  open: boolean;
  onOpen: () => void;
  onClose: () => void;
  onToggle: () => void;
  onSetDefault: () => void;
  confirmation?: { next?: ModelConfig; error?: string; blocked?: boolean };
  onAsk: (ask: boolean) => void;
  onDelete: () => void;
  children: ReactNode;
}) {
  const t = useTranslations("settings.model");
  const trash = useRef<HTMLButtonElement>(null);
  const cancel = useRef<HTMLButtonElement>(null);
  const panel = useId();
  const confirming = !!confirmation;
  const next = confirmation?.next;
  const dismiss = () => {
    if (busy) return;
    onAsk(false);
    trash.current?.focus();
  };
  useEffect(() => {
    if (confirming && !busy) cancel.current?.focus();
  }, [confirming, busy]);
  const isAsr = cfg.kind === "asr";
  const badge = protocolBadge(cfg);
  const host = hostOf(cfg.base_url) || t("officialEndpoint");
  const models = cfg.models ?? [];
  const chips = models.slice(0, 4); // 收起卡更矮，预览前 4 个 + "+N"（原 6）
  const Icon = isAsr ? AudioLines : (PROTOCOL_ICON[cfg.protocol] ?? Plug);
  const nameBtn = useRef<HTMLButtonElement>(null);
  // Handle confirmation before the window-level editor shortcut, even on another card.
  useEffect(() => {
    if (!open && !confirming) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || e.defaultPrevented || e.isComposing || e.keyCode === 229) return;
      e.preventDefault();
      e.stopPropagation();
      if (busy || e.repeat) return;
      if (confirming) {
        onAsk(false);
        trash.current?.focus();
      } else {
        onClose();
        nameBtn.current?.focus();
      }
    };
    if (confirming) {
      document.addEventListener("keydown", onKey);
      return () => document.removeEventListener("keydown", onKey);
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, confirming, busy, onAsk, onClose]);

  return (
    <div
      onClick={() => !busy && !open && onOpen()}
      className={`min-w-0 rounded-xl border bg-card p-3 transition-[border-color,opacity] ${
        open ? "col-span-full border-violet/40" : "cursor-pointer border-line hover:border-violet/30"
      } ${cfg.enabled || confirming ? "" : "opacity-70"}`}
    >
      <div className="flex flex-wrap items-center gap-2">
        <span
          className="flex h-6 w-6 shrink-0 items-center justify-center rounded-md"
          style={{ background: `${badge.color}22`, color: badge.color }}
          title={t("protocolTooltip", { protocol: PROTOCOL_LABEL[cfg.protocol] })}
        >
          <Icon className="h-3.5 w-3.5" />
        </span>
        <button
          ref={nameBtn}
          disabled={busy}
          type="button"
          data-model-edit={cfg.id}
          aria-expanded={open}
          aria-label={open ? t("collapseCard") : t("expandAria", { name: cfg.name || cfg.id })}
          title={cfg.name}
          onClick={(e) => {
            e.stopPropagation();
            if (open) onClose();
            else onOpen();
          }}
          className="ui-action min-w-0 truncate rounded-md px-1 text-left font-medium text-txt outline-none hover:text-violet focus-visible:ring-2 focus-visible:ring-violet/60"
        >
          {cfg.name || cfg.id}
        </button>
        {isAsr && (
          <span
            className="rounded-full border px-1.5 py-px text-[10px]"
            style={{ borderColor: "#14b8a655", background: "#14b8a614", color: "#14b8a6" }}
            title={t("asrChipTitle")}
          >
            {t("asrChip")}
          </span>
        )}
        {isDefault && (
          <span className="rounded-full border border-violet/40 bg-violet/10 px-1.5 py-px text-[10px] text-violet" title={t("defaultTooltip")}>
            {t("defaultLabel")}
          </span>
        )}
        <div className="ml-auto flex flex-wrap items-center gap-2" onClick={(e) => e.stopPropagation()}>
          {!isDefault && !isAsr && cfg.enabled && (
            <button
              onClick={onSetDefault}
              disabled={busy || writeDisabled}
              className="ui-action pill border border-line2 text-muted transition-colors hover:text-muted disabled:opacity-50"
              title={t("setDefaultTooltip")}
            >
              {t("setDefault")}
            </button>
          )}
          {open && (
            <button
              disabled={busy}
              onClick={onClose}
              aria-label={t("collapseCard")}
              className="ui-action-icon rounded-md text-xs text-faint hover:text-violet focus-visible:ring-2 focus-visible:ring-violet/60"
              title={t("collapseCard")}
            >
              <ChevronUp className="h-3.5 w-3.5" />
            </button>
          )}
          <button
            type="button"
            ref={trash}
            disabled={busy || writeDisabled}
            data-model-trash={cfg.id}
            aria-expanded={confirming}
            aria-controls={confirming ? panel : undefined}
            onKeyDown={e => { if (e.key === "Enter" && e.repeat) e.preventDefault(); }}
            onClick={() => confirming ? dismiss() : onAsk(true)}
            aria-label={t("deleteAria", { name: cfg.name || cfg.id })}
            className="ui-action-icon rounded-md text-muted transition-colors hover:bg-card2 hover:text-red"
          >
            <Trash2 className="h-3.5 w-3.5" />
          </button>
          <Toggle disabled={busy || writeDisabled} on={cfg.enabled} onClick={onToggle} label={t("enableAria", { name: cfg.name })} />
        </div>
      </div>

      {/* 收起态摘要：host · 模型数 · chips 预览 · 验证状态 */}
      {!open && (
        <>
          <div className="mt-2 flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px] text-faint">
            <span className="rounded bg-card2 px-1.5 py-px">
              {badge.label === "OpenAI" ? t("officialApi") : host}
            </span>
            <span>
              {t("modelsCount", { count: models.length })}
              {cfg.default_model ? t("defaultModelSuffix", { model: cfg.default_model }) : ""}
            </span>
          </div>
          {models.length > 0 && (
            <div className="mt-2 flex flex-wrap gap-1.5">
              {chips.map((m) => (
                <span
                  key={m}
                  className={`pill border font-mono ${
                    m === cfg.default_model ? "border-violet/50 text-violet" : "border-line2 text-muted"
                  }`}
                  title={m === cfg.default_model ? t("defaultModelTooltip") : undefined}
                >
                  {m === cfg.default_model && <Star className="h-2.5 w-2.5 fill-violet" />}
                  {m}
                </span>
              ))}
              {models.length > chips.length && (
                <span className="pill border border-line2 text-faint">+{models.length - chips.length}</span>
              )}
            </div>
          )}
          <div className="mt-2">
            <VerifyDot cfg={cfg} />
          </div>
        </>
      )}

      {/* 展开编辑体：grid-rows 动画（与 agent 卡同一容器写法） */}
      <div
        className={`grid transition-[grid-template-rows,opacity] duration-300 ease-out ${
          open ? "grid-rows-[1fr] opacity-100" : "pointer-events-none grid-rows-[0fr] opacity-0"
        }`}
      >
        <div className="overflow-hidden">
          <div className="mt-3 border-t border-line pt-3">{children}</div>
        </div>
      </div>

      {confirmation && (
        <section
          id={panel}
          role="group"
          aria-labelledby={`${panel}-title`}
          aria-describedby={`${panel}-impact`}
          aria-busy={!!busy}
          onClick={e => e.stopPropagation()}
          onKeyDown={e => { if (e.key === "Enter" && e.repeat) e.preventDefault(); }}
          className="mt-3 cursor-default rounded-md border border-yellow/40 bg-yellow/10 p-3 text-body text-txt [overflow-wrap:anywhere]"
        >
          <h3 id={`${panel}-title`} className="font-semibold">
            {t("confirmDelete", { name: cfg.name || cfg.id })}
          </h3>
          <div id={`${panel}-impact`} className="my-2">
            {next ? t(isDefault ? "deleteSwitch" : "deleteKeep", { name: next.name || next.id })
              : isDefault ? t("deleteNoDefault") : null}
            <p>{t("deleteHistory")}</p>
            {open && <p>{t("deleteDraft")}</p>}
            {confirmation.error && <p role="alert" className="mt-2 font-medium">{confirmation.error}</p>}
          </div>
          <div className="flex flex-wrap justify-end gap-2">
            <button type="button" ref={cancel} data-model-cancel={cfg.id} disabled={busy} onClick={dismiss}
              aria-describedby={`${panel}-title ${panel}-impact`}
              className="ui-action rounded-md border border-line2 bg-card hover:bg-card2">
              {t("cancel")}
            </button>
            {!confirmation.blocked && (
              <button type="button" data-model-confirm={cfg.id} disabled={busy || (isDefault && !next)}
                onClick={onDelete}
                className="ui-action rounded-md border border-red/50 bg-red/10 font-medium hover:bg-red/20 disabled:opacity-50">
                {t(busy ? "deleting" : confirmation.error ? "retryDelete" : "delete")}
              </button>
            )}
          </div>
        </section>
      )}
    </div>
  );
}
