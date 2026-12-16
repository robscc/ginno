"use client";

// PermissionPromptCard — 权限请求横幅。

import { Impact } from "../blocks/ActionNotice";
import { useLocale, useTranslations } from "next-intl";
import type { PermissionPrompt } from "../streamCore";

export function PermissionPromptCard({
  permission,
  onRespond,
}: {
  permission: PermissionPrompt;
  onRespond: (decision: "allow" | "deny", target?: PermissionPrompt["target"]) => void;
}) {
  const tc = useTranslations("chat");
  const zh = useLocale().startsWith("zh");
  const resources = permission.browserResources;
  return (
    <div className="mx-auto w-full max-w-3xl px-6">
      <div data-operation-state="waiting" data-code-mode-approval={permission.target?.approvalId} className="mb-2 rounded-xl border border-yellow/40 bg-yellow/10 p-3">
        <div className="mb-1 text-sm font-medium text-yellow">{tc("permission.title")}</div>
        <div className="mb-2 text-xs text-muted">
          {permission.target ? tc("codeMode.approvalTool") : tc("permission.toolLabel")} <code className="font-mono text-txt">{permission.tool}</code>
        </div>
        {resources && <div className="mb-2 max-h-24 overflow-auto text-xs text-txt [overflow-wrap:anywhere]">
          {resources.length ? (zh ? "仅批准本次操作，资源授权不变" : "Approve this action only. Resource access stays unchanged.")
            : (zh ? "资源身份已失效，请拒绝并重新观察。" : "Resource identity unavailable. Deny and observe again.")}
          {resources.map(key => <code key={key} dir="ltr" className="block">{key}</code>)}
        </div>}
        <Impact name={permission.tool} action={(permission.args as { action?: unknown } | null)?.action} />
        <pre className="mb-3 max-h-28 overflow-auto rounded-lg bg-base/60 p-2 text-[11px] text-muted">
          {JSON.stringify(permission.args, null, 2)}
        </pre>
        <div className="flex gap-2">
          <button
            disabled={resources?.length === 0}
            onClick={() => onRespond("allow", permission.target)}
            className="rounded-lg bg-violet px-3 py-1.5 text-xs font-medium text-white hover:opacity-90 disabled:opacity-50 focus-visible:ring-2 focus-visible:ring-violet"
          >
            {tc("permission.allow")}
          </button>
          <button
            onClick={() => onRespond("deny", permission.target)}
            className="rounded-lg border border-line2 px-3 py-1.5 text-xs text-muted hover:text-txt"
          >
            {tc("permission.deny")}
          </button>
        </div>
      </div>
    </div>
  );
}
