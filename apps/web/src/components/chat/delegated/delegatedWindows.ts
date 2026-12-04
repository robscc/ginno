import { DELEGATED_WINDOW_CHANNEL, delegatedHref, parseDelegatedHref, sameDelegatedHost, type DelegatedAddress } from "@/lib/delegatedReferences";

export type OwnerRequest = { address: DelegatedAddress; action: "open" | "quote" };

type OwnerMessage = { kind?: unknown; href?: unknown; id?: unknown; action?: unknown };
function unpackRequest(value: OwnerMessage | null | undefined) {
  if (value?.kind !== "owner" || typeof value.id !== "string" || value.id.length > 80) return;
  const address = parseDelegatedHref(value.href);
  if (!address || (value.action !== "quote" && value.action !== "open")) return;
  return { messageId: value.id, request: { address, action: value.action } as OwnerRequest };
}

export function listenForOwnerRequests(onRequest: (request: OwnerRequest) => void) {
  const receive = (event: MessageEvent) => {
    if (event.origin !== window.location.origin || !event.source) return;
    const child = event.source as Window;
    let from: DelegatedAddress | undefined;
    try {
      if (child.opener !== window) return;
      from = parseDelegatedHref(child.location.pathname + child.location.search);
    } catch {
      // The child may have navigated away since posting its request.
      return;
    }
    const result = unpackRequest(event.data);
    if (!result || !from || !sameDelegatedHost(result.request.address, from) || result.request.address.mandate_id !== from.mandate_id) return;
    onRequest(result.request);
    child.postMessage({ kind: "accepted", id: result.messageId }, window.location.origin);
  };
  const channel = "__TAURI_INTERNALS__" in window && typeof BroadcastChannel !== "undefined"
    ? new BroadcastChannel(DELEGATED_WINDOW_CHANNEL) : null;
  if (channel) channel.onmessage = (event) => {
    const result = unpackRequest(event.data);
    if (!result) return;
    onRequest(result.request);
    channel.postMessage({ kind: "accepted", id: result.messageId });
  };
  window.addEventListener("message", receive);
  return () => { window.removeEventListener("message", receive); channel?.close(); };
}

export async function detachDelegation(address: DelegatedAddress) {
  if ("__TAURI_INTERNALS__" in window) {
    try {
      const { invoke } = await import("@tauri-apps/api/core");
      const { project_slug, session_id, mandate_id } = address;
      await invoke("open_delegated_chat_window", { projectSlug: project_slug, sessionId: session_id, mandateId: mandate_id });
      return true;
    } catch { return false; }
  }
  const child = window.open(delegatedHref(address), `ginno-delegated-${address.mandate_id}`,
    "popup,width=490,height=750,resizable=yes,scrollbars=yes");
  if (!child) return false;
  child.focus();
  return true;
}

export function ownerRequestFromUrl(): OwnerRequest | undefined {
  const query = new URLSearchParams(window.location.search);
  const address = parseDelegatedHref(query.get("delegation"));
  if (!address) return;
  query.delete("delegation");
  const action = query.get("quote") === "1" ? "quote" : "open";
  query.delete("quote");
  const rest = query.toString();
  window.history.replaceState(window.history.state, "", `/${rest ? `?${rest}` : ""}${window.location.hash}`);
  return { address, action };
}

export function returnToOwner({ address, action }: OwnerRequest) {
  const href = delegatedHref(address);
  const query = new URLSearchParams({ delegation: href, quote: action === "quote" ? "1" : "0" });
  const fallback = () => window.location.assign(`/?${query}`);
  const opener = window.opener as Window | null;
  const native = "__TAURI_INTERNALS__" in window;
  const channel = native && typeof BroadcastChannel !== "undefined" ? new BroadcastChannel(DELEGATED_WINDOW_CHANNEL) : null;
  if ((!opener || opener.closed) && !channel) { fallback(); return; }
  const id = crypto.randomUUID();
  const payload = { kind: "owner", id, href, action };
  const clear = () => { channel?.close(); window.removeEventListener("message", onReturn); };
  const expires = window.setTimeout(() => { clear(); fallback(); }, 2500);
  function received(data: OwnerMessage) {
    if (data?.kind !== "accepted" || data.id !== id) return;
    window.clearTimeout(expires);
    clear();
  }
  function onReturn(event: MessageEvent) {
    if (event.origin === window.location.origin && event.source === opener) received(event.data);
  }
  if (channel) {
    channel.onmessage = ({ data }) => received(data);
    channel.postMessage(payload);
    void import("@tauri-apps/api/core").then(({ invoke }) => invoke("pin_open_main", { sessionId: null })).catch(() => {});
  } else if (opener) {
    window.addEventListener("message", onReturn);
    opener.postMessage(payload, window.location.origin);
    opener.focus();
  }
}
