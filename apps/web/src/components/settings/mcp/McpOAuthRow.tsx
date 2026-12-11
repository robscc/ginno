"use client";

import { useState } from "react";
import { useTranslations } from "next-intl";
import type { McpServerStatus } from "@/lib/runtime";

export type McpOAuthResult = { ok: boolean; error?: string };

// OAuth 登录行（卡片摘要下方，仅 auth=oauth 的远程服务器出现）：
//   required → 「授权」；pending → 打开登录页 + 粘贴回跳链接（浏览器没跳回本机时的兜底）；
//   error → 原因 + 重新授权；authorized → 已授权 + 取消授权。
// 状态来自 GET /api/mcp 的 5s 轮询，本组件不自行计时。
export function McpOAuthRow({
  s,
  disabled,
  onAuthorize,
  onComplete,
  onReset,
}: {
  s: McpServerStatus;
  disabled?: boolean;
  onAuthorize: () => Promise<McpOAuthResult>;
  onComplete: (url: string) => Promise<McpOAuthResult>;
  onReset: () => Promise<McpOAuthResult>;
}) {
  const t = useTranslations("settings.mcp");
  const [paste, setPaste] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const oauth = s.oauth;
  if (!oauth) return null;
  const { state, authUrl, error: reason } = oauth;

  const run = async (action: () => Promise<McpOAuthResult>, done?: () => void) => {
    setBusy(true);
    setError(null);
    try {
      const r = await action();
      if (!r.ok) setError(r.error ?? t("oauthGenericError"));
      else done?.();
    } catch {
      setError(t("oauthGenericError"));
    } finally {
      setBusy(false);
    }
  };

  const button =
    "inline-flex items-center gap-1.5 rounded-md border border-line2 px-2.5 py-1 text-xs font-medium text-txt transition-colors hover:bg-card2 disabled:opacity-45";

  return (
    <div className="flex flex-wrap items-center gap-2 border-t border-line px-3.5 py-2 text-xs" data-oauth-state={state}>
      {state === "required" && (
        <>
          <span className="text-muted">{t("oauthRequiredHint")}</span>
          <button type="button" className={button} disabled={busy || disabled} onClick={() => void run(onAuthorize)}>
            {t("oauthAuthorize")}
          </button>
        </>
      )}
      {state === "pending" && (
        <>
          <span className="text-muted">{t("oauthPending")}</span>
          {authUrl && (
            <a href={authUrl} target="_blank" rel="noreferrer" className={button}>
              {t("oauthOpen")}
            </a>
          )}
          <input
            className="field h-7 min-w-48 flex-1 font-mono text-[11px]"
            value={paste}
            aria-label={t("oauthPaste")}
            placeholder={t("oauthPaste")}
            onChange={(e) => setPaste(e.target.value)}
          />
          <button
            type="button"
            className={button}
            disabled={busy || !paste.trim()}
            onClick={() => void run(() => onComplete(paste.trim()), () => setPaste(""))}
          >
            {t("oauthSubmit")}
          </button>
        </>
      )}
      {state === "error" && (
        <>
          <span className="min-w-0 max-w-[520px] truncate text-red" title={reason ?? undefined}>
            {reason ?? t("oauthGenericError")}
          </span>
          <button type="button" className={button} disabled={busy || disabled} onClick={() => void run(onAuthorize)}>
            {t("oauthReauthorize")}
          </button>
        </>
      )}
      {state === "authorized" && (
        <>
          <span className="text-green">{t("oauthAuthorized")}</span>
          <button type="button" className={`${button} text-faint`} disabled={busy || disabled} onClick={() => void run(onReset)}>
            {t("oauthReset")}
          </button>
        </>
      )}
      {error && <span className="basis-full text-red">{error}</span>}
    </div>
  );
}
