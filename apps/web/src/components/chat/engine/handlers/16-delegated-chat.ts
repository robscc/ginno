import { dispatchDelegatedUpdate } from "../../delegated/delegatedEvents";
import type { EventHandler } from "./types";

export const onUpdated: EventHandler = (ctx, sid, event) => {
  if (dispatchDelegatedUpdate(sid, event)) ctx.g.markSessionUnread(sid);
};
