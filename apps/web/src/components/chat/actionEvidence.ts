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
  return { code, foreground: typeof raw.foregroundChanged === "boolean" ? raw.foregroundChanged : undefined };
}
