export const subagentConcurrency = { min: 1, max: 128, defaultValue: 5 } as const;

export const backgroundTaskConcurrency = { min: 1, max: 128, defaultValue: 5 } as const;

export function isPreferenceInteger(
  value: unknown,
  { min, max }: { min: number; max: number },
): value is number {
  return typeof value === "number" && Number.isInteger(value) && value >= min && value <= max;
}
