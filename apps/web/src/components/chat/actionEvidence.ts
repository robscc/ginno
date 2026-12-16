// The runtime emits these triples on the tool envelope, never inside content.
const outcomes = {
  REJECTED: [false, null], DISPATCHED: [true, null], VERIFIED: [true, true],
  TIMEOUT: [null, null], OUTCOME_UNKNOWN: [null, null],
  VERIFY_FAILED: [true, false], VERIFY_UNAVAILABLE: [true, null],
} as const;

export function receipt(value: unknown) {
  if (!value || typeof value !== "object") return;
  const raw = value as Record<string, unknown>;
  if (typeof raw.code !== "string" || !Object.hasOwn(outcomes, raw.code)) return;
  const code = raw.code as keyof typeof outcomes;
  const [sent, checked] = outcomes[code];
  if (raw.dispatched !== sent || raw.verified !== checked) return;
  return { code, ...(sent !== true && typeof raw.reason === "string" ? { reason: raw.reason } : {}), foreground: typeof raw.foregroundChanged === "boolean" ? raw.foregroundChanged : undefined };
}

export function snapshotSummary(raw: unknown) {
  if (!raw || typeof raw !== "object") return;
  const { mode, snapshot_id, base, full_bytes: full, sent_bytes: sent, reason } = raw as Record<string, unknown>;
  if (mode !== "full" && mode !== "delta" && mode !== "reset") return;
  const id = (v: unknown) => typeof v === "string" && /^[0-9a-f]{32}$/.test(v);
  if (!id(snapshot_id) || (mode === "delta" ? !id(base) : base !== null)) return;
  if (typeof full !== "number" || typeof sent !== "number" || !Number.isInteger(full) || !Number.isInteger(sent)
    || sent <= 0 || full > 16384 || sent > full || (mode === "delta") !== (sent < full)) return;
  return { mode, full, sent, reason: mode === "reset" && typeof reason === "string" ? reason : undefined };
}
