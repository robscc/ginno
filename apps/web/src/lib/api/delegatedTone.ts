import { BASE, H, jsonStrict } from "./core";
import type { DelegatedBinding } from "./delegatedChat";

const endpoint = `${BASE}/delegated-chat/voice-prefs`;
// Returning to A during A → B → A must wait for the acknowledged write before reloading A.
const writes = new Map<string, Promise<string>>();

export function toneKey({ instance_id, binding_ref }: Pick<DelegatedBinding, "instance_id" | "binding_ref">) {
  const key = `${instance_id}:${binding_ref}`;
  return instance_id && binding_ref && !instance_id.includes(":") && !/[\s/]/.test(key) && Array.from(key).length <= 512
    ? key : null;
}

export async function loadTone(key: string, signal: AbortSignal) {
  await writes.get(key)?.catch(() => undefined);
  signal.throwIfAborted();
  const { prefs } = await jsonStrict<{ prefs: Record<string, { tone_text: string }> }>(endpoint, { signal, cache: "no-store" });
  if (!prefs || typeof prefs !== "object" || Array.isArray(prefs)) throw new Error("Invalid tone preferences");
  if (!(key in prefs)) return "";
  const text = prefs[key]?.tone_text;
  if (typeof text !== "string" || !text.trim()) throw new Error("Invalid tone");
  return text;
}

export async function saveTone(key: string, text: string) {
  if (writes.has(key)) throw new Error("Tone update in progress");
  const request = jsonStrict<{ contact_key: string; tone_text: string | null }>(`${endpoint}/${encodeURIComponent(key)}`, {
    method: "PUT", headers: H, body: JSON.stringify({ tone_text: text }),
  }).then((result) => {
    if (result.contact_key !== key || result.tone_text !== (text || null)) throw new Error("Unexpected tone response");
    return text;
  });
  writes.set(key, request);
  try {
    return await request;
  } finally {
    writes.delete(key);
  }
}
