import type { SessionMeta, SubagentSpawnEvent } from "../types";

// A late spawn or detail response must never undo a live model switch.
export function fillSubagentModel(row: SessionMeta, source: SessionMeta | SubagentSpawnEvent): SessionMeta {
  if (row.type !== "subagent" || row.model || !source.model || !source.provider ||
      (row.provider && row.provider !== source.provider)) return row;
  return {
    ...row,
    provider: source.provider,
    model: source.model,
    thinking_effort: row.thinking_effort ?? source.thinking_effort,
    service_tier: row.service_tier ?? source.service_tier,
    remote_peer: row.remote_peer ?? source.remote_peer,
    remote_peer_name: row.remote_peer_name ?? source.remote_peer_name,
  };
}
