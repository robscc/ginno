import { BASE } from "@/lib/api/core";
import { pushNotice } from "@/lib/notice";
import type { ChatMsg, SendPayload } from "../streamCore";
import type { EngineCtx } from "./ctx";

const loading = new WeakSet<SendPayload>();

async function restore(sid: string, payload: SendPayload): Promise<SendPayload> {
  const { historyImages, ...rest } = payload;
  const images = [...payload.images];
  for (const { index, path } of historyImages ?? []) {
    const prefix = `/sessions/${encodeURIComponent(sid)}/history/images/`;
    if (!path.startsWith(prefix) || !/^[a-f0-9]{64}\.[a-f0-9]{64}$/.test(path.slice(prefix.length))) {
      throw new Error("Invalid history image");
    }
    const res = await fetch(BASE + path, { redirect: "error", cache: "no-store" });
    if (!res.ok) throw new Error("Missing history image");
    const blob = await res.blob();
    if (!blob.size || !blob.type.startsWith("image/")) throw new Error("Invalid image");
    const preview = await new Promise<string>((resolve, reject) => {
      const reader = new FileReader();
      reader.onerror = reader.onabort = reject;
      reader.onload = () => resolve(String(reader.result));
      reader.readAsDataURL(blob);
    });
    images.splice(index, 0, { data: preview.split(",")[1], mediaType: blob.type, preview, name: "image" });
  }
  return { ...rest, images };
}

/** Keep ordinary sends synchronous and the original card intact until every image is ready. */
export function withOriginals(ctx: EngineCtx, sid: string, msg: ChatMsg, done: (p: SendPayload) => void) {
  const payload = msg.sendPayload;
  if (!payload) return;
  if (!payload.historyImages?.length) return done(payload);
  if (loading.has(payload)) return;
  loading.add(payload);
  const draft = ctx.textareaRef.current?.value;
  const current = () => ctx.curSessionIdRef.current === sid && !ctx.busyBySessionRef.current[sid] &&
    ctx.storeRef.current[sid]?.some(m => m.id === msg.id && m.sendPayload === payload);
  void restore(sid, payload).then(ready => {
    if (current() && ctx.textareaRef.current?.value === draft) done(ready);
  }, () => {
    if (current()) pushNotice("error", ctx.i18nRef.current.tr("imageSave.errors.readFailed"));
  }).finally(() => loading.delete(payload));
}
