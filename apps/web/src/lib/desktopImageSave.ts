import { invoke } from "@tauri-apps/api/core";
import { readImageFile } from "./api/workspace";

export interface ChatImageSource {
  historyImage?: string;
  width?: number;
  height?: number;
  url: string;
  fileId?: string;
  name?: string;
}

export interface ImageSaveFolder {
  id: number;
  path: string;
}

type Extension = "png" | "jpg" | "jpeg" | "gif" | "webp" | "svg" | "bmp" | "tiff" | "tif" | "ico" | "avif" | "heic" | "heif";
export type ImageSaveMode = "new" | "copy" | "replace";
const MAX_BYTES = 64 * 1024 * 1024;
const extensions: Record<string, Extension> = {
  "image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp",
  "image/svg+xml": "svg", "image/bmp": "bmp", "image/tiff": "tiff", "image/x-icon": "ico",
  "image/vnd.microsoft.icon": "ico", "image/avif": "avif", "image/heic": "heic", "image/heif": "heif",
};

export function imageSaveError(error: unknown) {
  const message = typeof error === "string" ? error : error instanceof Error ? error.message : "";
  // Updating the sidecar also updates the page, while the running shell may
  // still be from before the native image save commands were added.
  if (/^Command image_save_(folder|write) not found$/i.test(message.trim())) {
    return { code: "shellUpdateRequired", detail: "" };
  }
  if (!error || typeof error !== "object" || !("code" in error)) return { code: "writeFailed", detail: "" };
  return {
    code: typeof error.code === "string" ? error.code : "writeFailed",
    detail: "detail" in error && typeof error.detail === "string" ? error.detail : "",
  };
}

async function readChatImage(source: ChatImageSource, signal: AbortSignal) {
  let blob: Blob;
  if (source.fileId) {
    const result = await readImageFile(source.fileId, signal, "download");
    if (!result.ok) throw { code: result.reason === "fileUnregistered" || result.reason === "fileMoved" ? "imageMissing" : "readFailed" };
    blob = result.blob;
  } else {
    // Replay images may carry an inline data URL instead of a ledger ID. URLs
    // served by this runtime are also supported. Never issue a cross-origin save read.
    const url = new URL(source.url, window.location.href);
    if (url.protocol !== "data:" && url.origin !== window.location.origin) throw { code: "readFailed" };
    let res: Response;
    try {
      res = await fetch(url, { cache: "no-store", redirect: "error", signal });
    } catch {
      throw { code: "readFailed" };
    }
    if (res.status === 404 || res.status === 410) throw { code: "imageMissing" };
    if (!res.ok) throw { code: "readFailed" };
    blob = await res.blob();
  }
  if (blob.size > MAX_BYTES) throw { code: "imageTooLarge" };
  const ext = extensions[blob.type.split(";")[0].toLowerCase()];
  if (!ext) throw { code: "unsupportedImage" };
  return { blob, ext };
}

async function clipboardPng(source: ChatImageSource) {
  const { blob, ext } = await readChatImage(source, new AbortController().signal);
  if (ext === "png") return blob;
  const url = URL.createObjectURL(blob);
  try {
    const image = new Image();
    image.src = url;
    await image.decode();
    const canvas = document.createElement("canvas");
    canvas.width = image.naturalWidth;
    canvas.height = image.naturalHeight;
    const ctx = canvas.getContext("2d");
    if (!ctx) throw new Error("Canvas unavailable");
    ctx.drawImage(image, 0, 0);
    return await new Promise<Blob>((resolve, reject) => {
      canvas.toBlob(png => png ? resolve(png) : reject(new Error("PNG conversion failed")), "image/png");
    });
  } finally {
    URL.revokeObjectURL(url);
  }
}

export async function copyChatImage(source: ChatImageSource) {
  if (!navigator.clipboard?.write || typeof ClipboardItem === "undefined") throw new Error("Clipboard unavailable");
  // WebKit requires write() during the click. Supply the pending image, not an awaited blob.
  await navigator.clipboard.write([new ClipboardItem({ "image/png": clipboardPng(source) })]);
}

export async function loadChatImage(source: ChatImageSource, signal: AbortSignal) {
  const { blob, ext } = await readChatImage(source, signal);
  const name = source.name?.split(/[/\\]/).pop() ?? "";
  const originalExt = name.match(/\.([^.]+)$/)?.[1].toLowerCase();
  // Keep equivalent original extensions, while using the actual MIME type to
  // choose the saved format when a display name carries a different extension.
  const extension = (ext === "jpg" && originalExt === "jpeg") || (ext === "tiff" && originalExt === "tif") ? originalExt : ext;
  const stem = (originalExt ? name.slice(0, -originalExt.length - 1) : name)
    .replace(/[\u0000-\u001f\u007f/\\:<>|?*"]/g, "-").trim().replace(/^\.+|[. ]+$/g, "");
  return { bytes: new Uint8Array(await blob.arrayBuffer()), extension, stem };
}

export function imageSaveFolder(title: string, previous?: number | null) {
  return invoke<ImageSaveFolder | null>("image_save_folder", { previous, choose: previous !== undefined, title });
}

export function cancelImageSave(id: number) {
  return invoke("image_save_cancel", { id });
}

export function writeChatImage(folder: ImageSaveFolder, image: Awaited<ReturnType<typeof loadChatImage>>, stem: string, mode: ImageSaveMode) {
  return invoke<{ folder: string; name: string }>("image_save_write", image.bytes, { headers: {
    "x-ginno-save-id": String(folder.id), "x-ginno-image-ext": image.extension,
    "x-ginno-image-name": encodeURIComponent(stem), "x-ginno-save-mode": mode,
  } });
}

export function revealSavedImage(id: number) {
  return invoke("image_save_reveal", { id });
}
