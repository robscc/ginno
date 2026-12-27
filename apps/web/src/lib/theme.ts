export const AGENT_HEX: Record<string, string> = {
  blue: "#3b82f6",
  orange: "#f97316",
  green: "#22c55e",
  violet: "#8b5cf6",
  indigo: "#6366f1",
  red: "#ef4444",
  cyan: "#0e9aad",
  brown: "#aa6c43",
};

export function agentHex(color?: string): string {
  return (color && AGENT_HEX[color]) || AGENT_HEX.indigo;
}
