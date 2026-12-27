import type { McpToolUiPayload } from "@/lib/api/mcpApps";

// Host-only UI preference. No tool, arguments, instance, tab or session in the
// key. All callbacks still pass through /mcp/call with the current policy.
export const grantsChanged = "ginno:app-confirm-changed";
const digest = /^[0-9a-f]{64}$/;

export function grantFor(ui: McpToolUiPayload) {
  if (!ui.resourceUri?.startsWith("ui://") || !ui.appVersion || !digest.test(ui.appVersion)
      || !ui.sourceVersion || !digest.test(ui.sourceVersion)) return;
  return {
    key: "ginno.app-confirm.v1." + JSON.stringify([ui.server, ui.resourceUri]),
    value: `${ui.sourceVersion}.${ui.appVersion}`,
  };
}

type Grant = ReturnType<typeof grantFor>;

export function isRemembered(grant: Grant) {
  try { return !!grant && localStorage.getItem(grant.key) === grant.value; }
  catch { return false; }
}

export function setRemembered(grant: Grant, enabled: boolean) {
  if (!grant) return false;
  try {
    if (enabled) localStorage.setItem(grant.key, grant.value);
    else if (localStorage.getItem(grant.key) === grant.value) localStorage.removeItem(grant.key);
    if ((localStorage.getItem(grant.key) === grant.value) !== enabled) return false;
  } catch { return false; }
  window.dispatchEvent(new Event(grantsChanged));
  return true;
}
