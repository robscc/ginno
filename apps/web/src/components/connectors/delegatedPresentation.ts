import type { DelegatedConfig, DelegatedPlugin, ConnectorMode } from "@/lib/api/delegatedConnectors";

export const action = "inline-flex min-h-7 items-center justify-center gap-1 rounded-md border border-line px-2.5 py-1 font-sans text-[11px] leading-4 text-txt hover:bg-hover focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-violet disabled:opacity-50 aria-disabled:opacity-50";
export const primary = `${action} border-violet/40 bg-violet/10 text-violet hover:bg-violet/20`;
export const inputClass = "min-h-8 min-w-0 w-full rounded-md border border-line2 bg-base px-2.5 py-1.5 text-xs text-txt focus-visible:outline focus-visible:outline-2 focus-visible:outline-violet aria-invalid:border-red";
export const inset = "min-w-0 space-y-3";

export interface ConnectorDraft {
  mode: ConnectorMode;
  inputs: Record<string, string>;
  cleared: string[];
}

export function connectorDraft(plugin: DelegatedPlugin): ConnectorDraft {
  const inputs = Object.fromEntries(plugin.manifest.fields.map(({ id, secret }) => [
    id, !secret && Object.hasOwn(plugin.values, id) ? plugin.values[id] : "",
  ]));
  return { mode: plugin.mode, inputs, cleared: [] };
}

export function connectorPayload(plugin: DelegatedPlugin, draft: ConnectorDraft): DelegatedConfig {
  const payload: DelegatedConfig = { revision: plugin.revision, mode: draft.mode, values: {}, secrets: {} };
  for (const field of plugin.manifest.fields) {
    const value = draft.inputs[field.id] ?? "";
    if (!field.secret) payload.values[field.id] = value;
    else if (draft.cleared.includes(field.id)) payload.secrets[field.id] = null;
    else if (value) payload.secrets[field.id] = value;
  }
  return payload;
}

export function missingConnectorFields(plugin: DelegatedPlugin, draft: ConnectorDraft) {
  return plugin.manifest.fields.filter((field) => field.required && !(
    (draft.inputs[field.id] ?? "").trim() ||
    (field.secret && !draft.inputs[field.id] && plugin.secret_fields_set.includes(field.id))
  )).map(({ id }) => id);
}

export function validInstallUrl(value: string) {
  // Validate the shape here. The runtime decides normalization and repository policy.
  return /^https:\/\/[^/@?#\s]+\/[^/?#\s]+\/[^?#\s]+$/i.test(value);
}
