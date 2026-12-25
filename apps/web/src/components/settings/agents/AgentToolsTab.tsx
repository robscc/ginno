"use client";

// AgentToolsTab — 「工具与权限」页签（P04-01）。
// 工具白名单、连接器开关、MCP 入口与生效原因；下方单列「全局子智能体类型」编辑区
// （P14-06：独立动作名、保存前展示影响范围并确认）。复用原 AgentsSettings 的
// 连接器分组 / 状态点逻辑。

import { useEffect, useState } from "react";
import { useTranslations } from "next-intl";
import { useRouter } from "next/navigation";
import * as api from "@/lib/runtime";
import type { ConnectorInfo, SubagentTypeInfo } from "@/lib/runtime";
import type { AgentConfig } from "@/lib/types";
import { addToolRules, matchingRule } from "@/lib/agents/toolRules";
import { toolLabel } from "@/lib/toolLabels";
import { SubagentTypesEditor } from "./SubagentTypesEditor";

const TOOL_SUGGESTIONS = ["*", "mcp_*", "todo_*", "read_*", "write_*", "grep_*", "bash"];
const BROWSER_IDS = ["chrome-extension", "browser-profile"];
type ConnGroup = { key: string; label: string; ids: string[]; conns: ConnectorInfo[] };

export function connectorGroups(conns: ConnectorInfo[]): ConnGroup[] {
  const groups: ConnGroup[] = [];
  const browser = conns.filter((c) => BROWSER_IDS.includes(c.id));
  if (browser.length) groups.push({ key: "browser", label: "browser", ids: browser.map((c) => c.id), conns: browser });
  for (const c of conns) {
    if (!BROWSER_IDS.includes(c.id)) groups.push({ key: c.id, label: c.name, ids: [c.id], conns: [c] });
  }
  return groups;
}

type DotKey = "connected" | "installing" | "error" | "disconnected" | "notConnected";
export function groupDot(conns: ConnectorInfo[]): { cls: string; titleKey: DotKey } {
  if (conns.some((c) => c.status === "connected")) return { cls: "bg-green-500", titleKey: "connected" };
  if (conns.some((c) => c.status === "installing")) return { cls: "bg-blue-500", titleKey: "installing" };
  if (conns.some((c) => c.status === "error")) return { cls: "bg-red-500", titleKey: "error" };
  const live = conns.some((c) => c.status === "disconnected" && !(c.extra || {}).idle);
  if (live) return { cls: "bg-yellow-500", titleKey: "disconnected" };
  return { cls: "bg-neutral-400 night:bg-neutral-500", titleKey: "notConnected" };
}

export function AgentToolsTab({
  agent,
  tools,
  connectorsDeny,
  readOnly,
  onTools,
  onDeny,
  subTypes,
  onSubTypeUpdated, onLeave = action => action(), onDirtyChange,
}: {
  onLeave?: (action: () => void) => void;
  onDirtyChange?: (dirty: boolean) => void;
  agent: AgentConfig;
  tools: string[];
  connectorsDeny: string[];
  readOnly: boolean;
  onTools: (next: string[]) => void;
  onDeny: (next: string[]) => void;
  subTypes: SubagentTypeInfo[];
  onSubTypeUpdated: (ty: SubagentTypeInfo) => void;
}) {
  const t = useTranslations("settings.agents");
  const td = useTranslations("settings.agents.dir.tools");
  const router = useRouter();
  const tdAll = useTranslations("settings.agents.dir");
  const [conns, setConns] = useState<ConnectorInfo[]>([]);
  const ts = useTranslations("settings.agents.studio");
  const [names, setNames] = useState<string[]>([]);
  const [load, setLoad] = useState<"loading" | "error" | "ready">("loading");
  const [query, setQuery] = useState("");
  const [source, setSource] = useState("");
  const [status, setStatus] = useState("");
  const [input, setInput] = useState("");

  useEffect(() => {
    let alive = true;
    const refresh = async () => {
      try {
        const r = await api.listConnectors();
        if (alive) setConns(r.connectors || []);
      } catch {
        /* sidecar 未起：保留上次状态 */
      }
    };
    void api.getToolLabelNames().then(result => { if (alive) { setNames(result); setLoad("ready"); } })
      .catch(() => { if (alive) setLoad("error"); });
    void refresh();
    const timer = setInterval(refresh, 10_000);
    return () => {
      alive = false;
      clearInterval(timer);
    };
  }, []);

  const addPattern = () => {
    const raw = input.trim();
    setInput("");
    if (!raw) return;
    onTools(addToolRules(tools, raw));
  };
  const groupOn = (ids: string[]) => ids.some((i) => !connectorsDeny.includes(i));
  const toggleGroup = (ids: string[], on: boolean) => {
    const cur = new Set(connectorsDeny);
    ids.forEach((i) => (on ? cur.delete(i) : cur.add(i)));
    onDeny([...cur]);
  };
  const groups = connectorGroups(conns);
  const mcpOn = !tools.length || tools.includes("*") || tools.includes("mcp_*");
  const rows = names.map(name => ({ name, label: toolLabel(name), rule: matchingRule(name, tools),
    group: name.startsWith("mcp_") ? "MCP" : name.startsWith("browser_") ? "browser" : "other" }))
    .filter(row => (!source || source === row.group) && (!status || (status === "matched") === !!row.rule)
      && `${row.name} ${row.label}`.toLowerCase().includes(query.trim().toLowerCase()));

  return (
    <fieldset disabled={readOnly} className="flex min-w-0 flex-col gap-4">
      <legend className="sr-only">{tdAll("tabs.tools")}</legend>
      {readOnly && <p className="text-xs text-muted">{tdAll("readOnly")}</p>}

      <div>
        <div className="mb-2 flex flex-wrap items-center gap-2 text-xs">
          <h3 className="mr-auto text-sm font-semibold text-txt">{t("toolsAllowLabel")}</h3>
          <button type="button" className="rounded-lg border border-line px-2 py-1 text-txt" onClick={() => onTools(["read_file", "grep_files", "glob_files"])}>{ts("readOnly")}</button>
          <button type="button" className="rounded-lg border border-line px-2 py-1 text-txt" onClick={() => onTools(["*"])}>{ts("allTools")}</button>
        </div>
        <div className="flex flex-wrap items-center gap-1.5 rounded-lg border border-line px-2 py-1.5">
          {tools.map((tool) => (
            <span key={tool} className="flex items-center gap-1 rounded-md bg-card2 px-1.5 py-0.5 font-mono text-[11px] text-txt">
              {tool}
              <button type="button" onClick={() => onTools(tools.filter((x) => x !== tool))} className="opacity-60 hover:opacity-100" title={t("removeTitle")} aria-label={`${t("removeTitle")} ${tool}`}>
                ×
              </button>
            </span>
          ))}
          <input
            aria-label={t("addPatternPlaceholder")} className="min-h-[var(--ui-control-h)] min-w-[8rem] flex-1 bg-transparent text-xs text-txt outline-none placeholder:text-faint"
            placeholder={tools.length ? t("addPatternPlaceholder") : t("emptyAllowsAll")}
            list={`tools-${agent.id}`}
            value={input}
            onChange={(e) => setInput(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" || e.key === ",") {
                e.preventDefault();
                addPattern();
              } else if (e.key === "Backspace" && !input) {
                onTools(tools.slice(0, -1));
              }
            }}
            onBlur={addPattern}
          />
          <button type="button" onMouseDown={e => e.preventDefault()} onClick={addPattern} className="text-xs text-violet">{ts("addRule")}</button>
          <datalist id={`tools-${agent.id}`}>
            {TOOL_SUGGESTIONS.map((s) => (
              <option key={s} value={s} />
            ))}
          </datalist>
        </div>
        <div className="mt-0.5 text-[11px] text-faint">{t("globsNote")}</div>
        <div className="mt-0.5 text-[11px] text-faint">{td("effective")}</div>
      </div>

      {groups.length > 0 && (
        <div>
          <label className="field-label">{t("connectorsLabel")}</label>
          <div className="mt-1 flex flex-wrap items-center gap-x-4 gap-y-1.5">
            {groups.map((grp) => {
              const dot = groupDot(grp.conns);
              return (
                <label key={grp.key} className="flex min-h-[var(--ui-control-h)] cursor-pointer items-center gap-2 rounded-lg border border-line px-3 text-xs text-txt">
                  <input type="checkbox" checked={groupOn(grp.ids)} onChange={(e) => toggleGroup(grp.ids, e.target.checked)} />
                  <span title={t(`dot.${dot.titleKey}`)} className={`inline-block h-1.5 w-1.5 rounded-full ${dot.cls}`} />
                  {grp.key === "browser" ? t("groups.browser") : grp.label}
                </label>
              );
            })}
          </div>
          <div className="mt-0.5 text-[11px] text-faint">{t("connectorsNote")}</div>
        </div>
      )}

      <div className="flex min-h-11 items-center gap-3 text-sm">
        <span className="text-muted">MCP</span>
        <span className="text-xs text-faint">{mcpOn ? "mcp_*" : "—"}</span>
        <button type="button" onClick={() => onLeave(() => router.push("/settings/agents/mcp"))} className="min-h-11 rounded-lg border border-line px-3 py-1.5 text-xs text-txt hover:border-violet/30">
          MCP →
        </button>
      </div>

      <section className="space-y-2">
        <h3 className="text-sm font-semibold text-txt">{ts("catalog")} · {rows.length} / {names.length}</h3>
        <p className="text-xs text-muted">{ts("previewRules")}</p>
        <div className="flex flex-wrap gap-2">
          <input type="search" className="field min-w-0 flex-[1_1_155px]" aria-label={ts("findTool")} placeholder={ts("findTool")} value={query} onChange={e => setQuery(e.target.value)} />
          <select className="field !w-auto" aria-label={ts("categories")} value={source} onChange={e => setSource(e.target.value)}>
            <option value="">{ts("categories")}</option><option>MCP</option><option value="browser">{t("groups.browser")}</option><option value="other">{ts("other")}</option>
          </select>
          <select className="field !w-auto" aria-label={ts("statuses")} value={status} onChange={e => setStatus(e.target.value)}>
            <option value="">{ts("statuses")}</option><option value="matched">{ts("matched")}</option><option value="excluded">{ts("excluded")}</option>
          </select>
        </div>
        {load === "loading" ? <p aria-busy className="text-xs text-muted">…</p> : load === "error" ? <p role="alert" className="text-xs text-red">{t("connError")}</p> : !rows.length ? <p className="text-xs text-muted">{tdAll("noMatch")}</p> :
          <ul className="max-h-72 divide-y divide-line overflow-y-auto rounded-xl border border-line">
            {rows.map(({name, label, rule}) => <li key={name} className="flex items-center gap-3 px-3 py-2 text-xs text-muted">
              <div className="min-w-0 flex-1"><code className="block break-all text-txt">{name}</code>{label !== name && label}</div>
              <span className={rule ? "text-violet" : ""}>{rule ? `${ts("matched")} · ${rule}` : ts("excluded")}</span>
              {!rule && <button type="button" className="text-violet" onClick={() => onTools(addToolRules(tools, name))}>{ts("addRule")}</button>}
            </li>)}
          </ul>}
      </section>
      <section aria-labelledby="global-subagent-types" className="mt-2 border-t border-line pt-4">
        <h3 id="global-subagent-types" className="text-sm font-medium text-txt">{td("globalTypes")}</h3>
        <p className="mt-0.5 text-[11px] text-faint">{td("globalTypesNote")}</p>
        <SubagentTypesEditor subTypes={subTypes} onUpdated={onSubTypeUpdated} onDirtyChange={onDirtyChange} />
      </section>
    </fieldset>
  );
}
