import { createContext } from "react";

// Suppress only a duplicate parent link. A different parent stays reachable.
export const TaskReturnSource = createContext<string | undefined>(undefined);

export function openWaitingChild(id: string) {
  window.dispatchEvent(new CustomEvent("ginno:open-session", { detail: { id, fromTasks: true, waiting: true } }));
}
