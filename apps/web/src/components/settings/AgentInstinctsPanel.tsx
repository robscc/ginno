"use client";

import { useEffect, useState } from "react";
import { useTranslations } from "next-intl";
import { ArrowRight, Loader2 } from "lucide-react";
import * as api from "@/lib/runtime";
import { InstinctsPage } from "@/components/instincts/InstinctsPage";
import type { AgentPanelProps } from "./agents/panels";

export async function saveInstinctToggle(
  { agentId, readOnly, onAgentSaved }: AgentPanelProps,
  key: "learn" | "apply",
  value: boolean,
) {
  if (readOnly) return;
  const saved = await api.updateInstinctPolicy(agentId, { [key]: value });
  await onAgentSaved?.(agentId);
  return saved;
}

/**
 * 智能体详情里的「本能」面板（P12，agent-product-review §8.1 第 5 点）。
 *
 * - learn / apply 两个开关（写 AgentConfig.instinct_policy，专用端点部分更新）；
 * - 该智能体专属的本能管理页（列表、冲突、演化、导入导出、观察流）。
 * - 「在完整页面中打开」深链 `/instincts?agent_id=`。
 *
 * 纪律：面板只发 /api/agents/{agentId}/instincts/* 请求，不发会话 PATCH；
 * 加载失败时开关禁用并给出重试，绝不把未知状态当「开」写回去。
 */
export default function AgentInstinctsPanel(props: AgentPanelProps) {
  const { agentId, readOnly = false } = props;
  const t = useTranslations("instincts");
  const [policy, setPolicy] = useState<api.InstinctPolicy | null>(null);
  const [state, setState] = useState<"loading" | "ready" | "failed">("loading");
  const [saving, setSaving] = useState(false);
  const [msg, setMsg] = useState("");

  const [retry, setRetry] = useState(0);

  useEffect(() => {
    let alive = true;
    setPolicy(null);
    setState("loading");
    setMsg("");
    setSaving(false); // 上一个对象在途的保存不再属于本界面
    api
      .getInstinctPolicy(agentId)
      .then((p) => {
        if (alive) {
          setPolicy(p);
          setState("ready");
        }
      })
      .catch(() => alive && setState("failed"));
    return () => {
      alive = false;
    };
  }, [agentId, retry]);

  const toggle = async (key: "learn" | "apply", value: boolean) => {
    if (!policy || saving || readOnly) return;
    const prev = policy;
    setPolicy({ ...policy, [key]: value }); // 乐观更新，失败回滚
    setSaving(true);
    setMsg("");
    try {
      const saved = await saveInstinctToggle(props, key, value);
      if (saved) setPolicy(saved);
      if (key === "learn" && !value) setMsg(t("panel.learnOffNote"));
    } catch {
      setPolicy(prev);
      setMsg(t("panel.saveFail"));
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="mx-auto max-w-3xl px-4 py-6" data-testid="agent-instincts-panel" data-agent-id={agentId}>
      <section
        className="mb-4 rounded-lg border border-line bg-card px-3 py-2.5"
        aria-label={t("panel.policyTitle")}
        data-testid="agent-instincts-policy"
      >
        <h2 className="mb-2 flex items-center gap-2 text-xs font-semibold text-muted">
          {t("panel.policyTitle")}
        </h2>
        {state === "loading" && (
          <div className="flex items-center gap-2 py-1 text-xs text-faint">
            <Loader2 className="h-3 w-3 animate-spin" aria-hidden />
            {t("panel.loading")}
          </div>
        )}
        {state === "failed" && (
          <div className="flex items-center gap-3 py-1 text-xs text-red" role="alert">
            <span>{t("panel.loadFail")}</span>
            <button
              type="button"
              className="rounded border border-line px-2 py-0.5 text-muted hover:bg-card2"
              onClick={() => setRetry(n => n + 1)}
            >
              {t("panel.retry")}
            </button>
          </div>
        )}
        {state === "ready" && policy && (
          <div className="flex flex-col gap-2">
            {(["learn", "apply"] as const).map((key) => (
              <label
                key={key}
                className="flex cursor-pointer items-start justify-between gap-3 border-b border-white/5 py-1.5 last:border-b-0"
              >
                <span className="min-w-0">
                  <span className="block text-[12.5px] text-txt">{t(`panel.${key}`)}</span>
                  <span className="block text-[11px] text-faint">{t(`panel.${key}Desc`)}</span>
                </span>
                <input
                  type="checkbox"
                  className="mt-1 h-4 w-4 shrink-0 accent-violet"
                  data-testid={`agent-instincts-${key}`}
                  checked={policy[key]}
                  disabled={readOnly || saving}
                  onChange={(e) => void toggle(key, e.target.checked)}
                />
              </label>
            ))}
            <span className="min-w-0 truncate pt-1 text-[11px] text-faint" role="status">
              {saving ? t("panel.saving") : msg}
            </span>
          </div>
        )}
        {!readOnly && <div className="flex justify-end pt-1">
          <a
            href={api.instinctsHref(agentId)}
            data-testid="agent-instincts-open-page"
            className="flex items-center gap-1 rounded-md px-2 py-1 text-xs text-violet hover:bg-violet/10 focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet"
          >
            {t("panel.openPage")}
            <ArrowRight className="h-3 w-3" aria-hidden />
          </a>
        </div>}
      </section>

      <InstinctsPage agentId={agentId} />
    </div>
  );
}
