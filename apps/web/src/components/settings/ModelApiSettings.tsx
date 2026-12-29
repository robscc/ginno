"use client";

import { useEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { Plus } from "lucide-react";
import { useGinno } from "@/lib/store";
import * as api from "@/lib/runtime";
import type { ModelConfig } from "@/lib/types";
import { ModelConfigCard } from "./ModelConfigCard";
import { ModelConfigForm } from "./ModelConfigForm";
import { blankConfig, deletionDefault, describeBlockedConfigs, normalizeConfig } from "./modelConfigShared";

const COLLAPSE_AT = 8; // Q9: no hard cap; fold beyond N cards（卡片化后单卡变矮，6→8）

// Settings → 模型 API: config list + add/edit (multi-provider-model-config.md
// §2). Talks only to /api/model_configs; deletion is a PUT with the entry
// removed, and verify both probes AND persists (Q4).
export function ModelApiSettings() {
  const g = useGinno();
  const t = useTranslations("settings.model");
  const [configs, setConfigs] = useState<ModelConfig[]>([]);
  const [defaultConfig, setDefaultConfig] = useState("");
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [editing, setEditing] = useState<"new" | string | null>(null);
  const [notice, setNotice] = useState<{ kind: "ok" | "error"; text: string } | null>(null);
  const [showAll, setShowAll] = useState(false);
  const [busy, setBusy] = useState(false);

  const writing = useRef(false);
  const [asking, setAsking] = useState<{ id: string; error?: string; blocked?: boolean } | null>(null);
  const [uncertain, setUncertain] = useState(false);
  const checkButton = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (uncertain && !busy) checkButton.current?.focus();
  }, [uncertain, busy]);
  const locked = busy || uncertain;
  const edit = (id: string | null) => {
    if (busy) return;
    setAsking(null);
    setEditing(id);
  };

  // System-proxy switch (settings.json top-level `use_system_proxy`, default
  // on). Kept in this tab from the previous providers UI: the proxy is a
  // property of the network environment, applied globally by the runtime.
  const [useSysProxy, setUseSysProxy] = useState<boolean | null>(null);
  const [proxyMsg, setProxyMsg] = useState<{ ok: boolean; text: string } | null>(null);

  useEffect(() => {
    void load();
    void api
      .getSettings()
      .then((s) => {
        const v = (s as Record<string, unknown>).use_system_proxy;
        setUseSysProxy(typeof v === "boolean" ? v : true);
      })
      .catch(() => setUseSysProxy(true));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const load = async (checking = false) => {
    if (checking) setBusy(true);
    try {
      const r = await api.listModelConfigs();
      if (!Array.isArray(r.configs) || r.ok === false) throw new Error("Invalid model list");
      setConfigs(r.configs.map(normalizeConfig));
      if (checking) {
        setUncertain(false);
        setNotice(null);
        if (editing && editing !== "new" && !r.configs.some(c => c.id === editing)) setEditing(null);
        g.reloadProviders();
        g.reloadSessions();
      }
      setDefaultConfig(r.default_config ?? "");
      setLoadError(null);
    } catch {
      if (!checking) setLoadError(t("connError"));
      else setNotice({ kind: "error", text: t("checkFailed") });
    } finally {
      if (checking) setBusy(false);
      setLoading(false);
    }
  };

  // Green flashes self-dismiss; errors stay until the next action.
  useEffect(() => {
    if (notice?.kind !== "ok") return;
    const timer = setTimeout(() => setNotice(null), 3000);
    return () => clearTimeout(timer);
  }, [notice]);

  // PUT replaces the whole model_configs block, so always send every config.
  // A lost response must not lead to another full replacement from stale state.
  const applyPut = async (next: ModelConfig[], dc: string, okText: string, deleting?: string) => {
    if (locked || writing.current) return;
    writing.current = true;
    setBusy(true);
    if (!deleting) setAsking(null);
    setNotice(null);
    try {
      const r = await api.putModelConfigs(next, dc);
      if (r?.ok === true) {
        // The PUT returns the normalized, masked list. Keep unrelated keyed forms mounted.
        const saved = Array.isArray(r.configs) ? r.configs : next;
        setConfigs(saved.map(normalizeConfig));
        setDefaultConfig(r.default_config ?? dc);
        setAsking(null);
        if (deleting && editing === deleting) setEditing(null);
        g.reloadProviders();
        g.reloadSessions();
        if (okText) setNotice({ kind: "ok", text: okText });
        return;
      }
      if (r?.ok !== false) throw new Error("Unconfirmed model write");
      // 删不掉的原因要说清(设计 §2.5「列出示数」):守卫在 400 body 的
      // `references` 里给了被挡下的配置 + 引用它的 agent 名,摊成人话再上黄条
      // ——原来这里读的是后端从不发送的扁平 `refs`,所以原因一直没显示。
      const blocked = describeBlockedConfigs(
        r.references,
        (id) => configs.find((c) => c.id === id)?.name || id,
      );
      const reason = (b: (typeof blocked)[number]): string => {
        // 子代理级引用要点名类型:它在 agent 的 provider 下拉里看不见
        // (Agents 页的 Sub-agent models 区块才是改绑的地方)。
        const agents = b.agents
          .map((a) =>
            a.subagents.length
              ? t("agentWithSubagents", { agent: a.name, subagents: a.subagents.join(", ") })
              : a.name,
          )
          .join(", ");
        if (b.agents.length && b.isDefault) return t("blockedBoth", { config: b.name, agents });
        if (b.agents.length) return t("blockedByAgents", { config: b.name, agents });
        return t("blockedByDefault", { config: b.name });
      };
      const text = blocked.length ? blocked.map(reason).join(" ") : r.error || t("saveFailed");
      if (deleting) setAsking({ id: deleting, error: text, blocked: blocked.length > 0 });
      else setNotice({ kind: "error", text });
    } catch {
      setAsking(null);
      setUncertain(true);
      setNotice({ kind: "error", text: t("writeUnknown") });
    } finally {
      writing.current = false;
      setBusy(false);
    }
  };

  const onToggle = (cfg: ModelConfig) => {
    const next = configs.map((c) => (c.id === cfg.id ? { ...c, enabled: !c.enabled } : c));
    void applyPut(next, defaultConfig, cfg.enabled ? t("toggledOff", { name: cfg.name || cfg.id }) : t("toggledOn", { name: cfg.name || cfg.id }));
  };

  const onSetDefault = (id: string) => {
    void applyPut(configs, id, t("setAsDefault"));
  };

  const nextDefault = asking ? deletionDefault(configs, defaultConfig, asking.id) : undefined;
  const onDelete = (cfg: ModelConfig) => {
    if (asking?.id !== cfg.id || asking.blocked || locked) return;
    const changesDefault = defaultConfig === cfg.id;
    if (changesDefault && !nextDefault) return;
    let okText = t("deleted", { name: cfg.name || cfg.id });
    if (changesDefault && nextDefault) {
      okText += t("defaultSwitched", { name: nextDefault.name || nextDefault.id });
    }
    void applyPut(configs.filter(c => c.id !== cfg.id), nextDefault?.id ?? "", okText, cfg.id);
  };

  const onSaved = (saved: ModelConfig, latencyMs: number) => {
    // Q4: the verify endpoint already persisted the record — merge the
    // returned config into the local list, no extra PUT.
    setConfigs((cs) => {
      const i = cs.findIndex((c) => c.id === saved.id);
      if (i === -1) return [...cs.map(normalizeConfig), normalizeConfig(saved)];
      const next = [...cs];
      next[i] = normalizeConfig(saved);
      return next;
    });
    setEditing(null);
    setNotice({ kind: "ok", text: t("verifiedSaved", { name: saved.name || saved.id, ms: latencyMs }) });
    g.reloadProviders();
    g.reloadSessions();
  };

  // Sort: default first, then by name (design §2.1).
  const sorted = [...configs].sort((a, b) => {
    if (a.id === defaultConfig) return -1;
    if (b.id === defaultConfig) return 1;
    return (a.name || a.id).localeCompare(b.name || b.id);
  });

  const formProps = { writeDisabled: locked || !!asking, onSaving: setBusy };
  const visible = showAll || editing === "new" ? sorted : sorted.slice(0, COLLAPSE_AT);

  return (
    <div className="mx-auto max-w-3xl px-4 py-7 sm:px-8">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h2 className="text-lg font-semibold text-txt">{t("title")}</h2>
          <p className="mt-1 text-sm text-muted">{t("description")}</p>
        </div>
        <button
          onClick={() => edit(editing === "new" ? null : "new")}
          disabled={busy}
          className="flex shrink-0 items-center gap-1.5 rounded-lg bg-violet px-3 py-2 text-xs font-medium text-white transition-opacity hover:opacity-90 disabled:opacity-50"
        >
          <Plus className="h-3.5 w-3.5" />
          {t("addConfig")}
        </button>
      </div>

      {notice && (
        // Yellow bar for refusals (reason text is built in applyPut from the
        // guard's `references`). Success notices share the slot and self-dismiss.
        <div
          role={notice.kind === "ok" ? "status" : "alert"}
          className={`selectable mt-4 rounded-md border px-3 py-2 text-body [overflow-wrap:anywhere] ${
            notice.kind === "ok" ? "border-green/40 bg-green/10 text-green" : "border-yellow/40 bg-yellow/10 text-txt"
          }`}
        >
          {notice.text}
          {uncertain && (
            <button type="button" ref={checkButton} disabled={busy} className="ui-action ml-2 underline"
              onClick={() => void load(true)}>
              {t("checkList")}
            </button>
          )}
        </div>
      )}

      {loading ? (
        <div className="mt-6 text-sm text-faint">{t("loading")}</div>
      ) : loadError ? (
        <div className="selectable mt-6 rounded-md border border-yellow/40 bg-yellow/10 px-3 py-2 text-xs text-yellow">
          {loadError}
        </div>
      ) : (
        <div
          className="mt-5 grid gap-3"
          style={{ gridTemplateColumns: "repeat(auto-fill, minmax(min(100%, 300px), 1fr))" }}
        >
          {editing === "new" && (
            <div className="col-span-full">
              <ModelConfigForm {...formProps} initial={blankConfig()} isNew onCancel={() => edit(null)} onSaved={onSaved} />
            </div>
          )}

          {sorted.length === 0 && editing !== "new" && (
            <div className="col-span-full rounded-2xl border border-dashed border-line2 p-8 text-center">
              <p className="text-sm text-muted">{t("emptyTitle")}</p>
              <p className="mx-auto mt-2 max-w-md text-xs leading-5 text-faint">{t("emptyHint")}</p>
            </div>
          )}

          {visible.map((cfg) => (
            <ModelConfigCard
              key={cfg.id}
              cfg={cfg}
              isDefault={cfg.id === defaultConfig}
              busy={busy}
              writeDisabled={uncertain}
              open={editing === cfg.id}
              onOpen={() => edit(cfg.id)}
              onClose={() => edit(null)}
              onToggle={() => onToggle(cfg)}
              onSetDefault={() => onSetDefault(cfg.id)}
              confirmation={asking?.id === cfg.id ? { ...asking, next: nextDefault } : undefined}
              onAsk={ask => {
                if (locked) return;
                setNotice(null);
                setAsking(ask ? { id: cfg.id } : null);
              }}
              onDelete={() => onDelete(cfg)}
            >
              {editing === cfg.id && (
                <ModelConfigForm
                  {...formProps}
                  initial={cfg}
                  isNew={false}
                  embedded
                  onCancel={() => edit(null)}
                  onSaved={onSaved}
                />
              )}
            </ModelConfigCard>
          ))}

          {/* 新建 tile：与 agents 页同一虚线语言；与顶部按钮开同一展开态 */}
          <button
            onClick={() => edit(editing === "new" ? null : "new")}
            disabled={busy}
            className="flex min-h-[110px] flex-col items-center justify-center gap-1 rounded-xl border border-dashed border-line text-xs text-faint transition-colors hover:border-violet/50 hover:text-violet"
          >
            <Plus className="h-4 w-4" />
            {t("addConfig")}
          </button>

          {sorted.length > COLLAPSE_AT && editing !== "new" && (
            <button
              disabled={busy}
              onClick={() => { setAsking(null); setShowAll((v) => !v); }}
              className="col-span-full rounded-xl border border-line py-2 text-xs text-muted transition-colors hover:text-txt"
            >
              {showAll ? t("collapse") : t("showAll", { count: sorted.length })}
            </button>
          )}
        </div>
      )}

      <div className="mt-6 rounded-xl border border-line p-4">
        <div className="flex items-center justify-between">
          <label className="flex items-center gap-2 text-sm text-txt">
            <input
              type="checkbox"
              checked={useSysProxy === true}
              disabled={useSysProxy === null}
              onChange={(e) => void onToggleSysProxy(e.target.checked)}
            />
            {t("sysProxyLabel")}
          </label>
          {proxyMsg && (
            <span className={`text-xs ${proxyMsg.ok ? "text-faint" : "text-red"}`}>{proxyMsg.text}</span>
          )}
        </div>
        <p className="mt-1 text-xs text-faint">{t("sysProxyHelp")}</p>
      </div>
    </div>
  );

  async function onToggleSysProxy(next: boolean) {
    const prev = useSysProxy;
    setUseSysProxy(next);
    setProxyMsg(null);
    try {
      const s = (await api.getSettings()) as Record<string, unknown>;
      s.use_system_proxy = next;
      await api.putSettings(s);
      setProxyMsg({ ok: true, text: t("saved") });
    } catch {
      setUseSysProxy(prev);
      setProxyMsg({ ok: false, text: t("saveFailedConn") });
    }
  }
}
