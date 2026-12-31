import { useTranslations } from "next-intl";
import { receipt, snapshotSummary } from "../actionEvidence";

export function Impact({ name, action }: { name: string; action?: unknown }) {
  const t = useTranslations("chat.actionNotice");
  const observe = ["browser_read_page", "browser_find", "browser_page_text", "browser_tabs_context"].includes(name)
    || (name === "browser_computer" && ["screenshot", "zoom", "wait"].includes(String(action)));
  let text;
  if (observe) text = t("observe");
  else if (name === "browser_tabs_create") text = t("create");
  else if (name === "browser_resize_window") text = t("resize");
  else if (name === "browser_tabs_close") text = t("close");
  else if (name === "browser_file_upload") text = t("upload");
  else if (name === "browser_handoff") text = t("handoff");
  else if (name === "browser_stop") text = t("stop");
  else if (name === "browser_console" || name === "browser_network") text = t("diagnostics");
  else if (name.startsWith("browser_")) text = t("change");
  else if (["edit_file", "write_file"].includes(name)) text = t("write");
  return text ? <p data-action-impact className="my-1 font-sans text-xs leading-5 text-txt">{text}</p> : null;
}

export function ActionNotice({ evidence, hasDiagnostic = false, browserWait = false }: {
  evidence: unknown; hasDiagnostic?: boolean; browserWait?: boolean;
}) {
  const t = useTranslations("chat.actionNotice");
  const result = receipt(evidence);
  if (!result) return null;
  const { code, foreground } = result;
  if (browserWait && code === "REJECTED") {
    return <p data-action-evidence={code} data-pause={result.reason}
      className="px-3 pb-1.5 font-sans text-xs leading-5 text-muted">
      {t(result.reason === "USER_ACTIVE" ? "pausedControl" : "pausedPermission")}
    </p>;
  }
  const text = {
    VERIFIED: t("verified"),
    REJECTED: hasDiagnostic ? t("rejectedShort") : t("rejected"),
    DISPATCHED: t("dispatched"),
    VERIFY_UNAVAILABLE: t("unavailable"),
    VERIFY_FAILED: t("failed"),
    OUTCOME_UNKNOWN: t("unknown"),
    TIMEOUT: t("timeout"),
  }[code];
  const reason = result.reason;
  let guidance;
  if (reason === "USER_ACTIVE") guidance = t("userActive");
  else if (["WINDOW_CHANGED", "STALE_SNAPSHOT", "CUA_STALE", "PREPARE_STALE"].includes(reason ?? "")) guidance = t("stale");
  else if (reason === "PREPARE_TIMEOUT") guidance = t("prepareTimeout");
  else if (reason === "PREPARE_DENIED") guidance = t("prepareError");
  else if (reason?.startsWith("PREPARE_")) guidance = t("prepareFailed");
  else if (reason === "CUA_DENIED") guidance = t("denied");
  else if (reason === "CUA_AUTH_REQUIRED") guidance = t("required");
  else if (reason === "APP_APPROVAL_UNAVAILABLE") guidance = t("local");
  else if (reason === "CUA_IDENTITY_UNAVAILABLE") guidance = t("identity");
  return <p data-action-evidence={code} className="px-3 py-1 font-sans text-xs leading-5 text-txt">
    {text}{guidance && <span className="block" data-pause={reason}>{guidance}</span>}{foreground === true && (t("foreground"))}
    {foreground === false && (t("background"))}
  </p>;
}

export function SnapshotNotice({ snapshot }: { snapshot: unknown }) {
  const t = useTranslations("chat.actionNotice");
  const info = snapshotSummary(snapshot);
  if (!info) return null;
  const { mode, full, sent, reason } = info;
  const reasons = new Map([
    ["baseline", t("baseline")],
    ["scope", t("scope")],
    ["continuity", t("continuity")],
    ["size", t("size")],
    ["history", t("history")],
  ]);
  const label = mode === "full" ? (t("full")) : mode === "delta" ? (t("delta"))
    : (t("reset"));
  return <p data-snapshot={mode} className="px-3 py-2 font-sans text-xs leading-5 text-txt">
    <strong>{label}</strong>{reason && reasons.has(reason) && ` · ${reasons.get(reason)}`}<br />
    {t("summary", { full, sent, saved: full - sent })}
  </p>;
}
