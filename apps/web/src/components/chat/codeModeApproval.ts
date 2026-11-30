export type CodeModeApprovalTarget = {
  runId: string;
  parentToolCallId: string;
  innerCallId: string;
  approvalId: string;
};

const keys = ["runId", "parentToolCallId", "innerCallId", "approvalId"] as const;

export function readCodeModeApproval(frame: Record<string, unknown>): CodeModeApprovalTarget | null | undefined {
  if (!keys.some(key => key in frame)) return undefined;
  if (!keys.every(key => typeof frame[key] === "string" && frame[key])) return null;
  return {
    runId: frame.runId as string,
    parentToolCallId: frame.parentToolCallId as string,
    innerCallId: frame.innerCallId as string,
    approvalId: frame.approvalId as string,
  };
}

// A reconnect uses a new socket, so a still-pending approval can be answered again.
const answered = new WeakMap<WebSocket, Set<string>>();

export function approvalAnswered(socket: WebSocket | undefined, target: CodeModeApprovalTarget) {
  return socket && answered.get(socket)?.has(target.approvalId);
}

export function rememberApproval(socket: WebSocket, target: CodeModeApprovalTarget) {
  const ids = answered.get(socket) ?? new Set();
  ids.add(target.approvalId);
  answered.set(socket, ids);
}
