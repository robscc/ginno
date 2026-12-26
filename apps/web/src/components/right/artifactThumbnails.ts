"use client";

/* PERF-10E：图片折叠行的缩略图加载与可视范围门控。
 *
 * 旧实现每个 ImageGroupRow 挂载就各自 api.listFiles() 一次——「全部」视图里
 * 几十个图片折叠条 = 几十次全量 /files 请求；而且每张缩略图 <img> 一挂载就
 * 解码，滚走之后解码后的位图仍占着内存。
 *
 * 这里两件事：
 *   1. 文件登记表全局面板内共享，带 30s TTL 的按需刷新（只在有人要缩略图时
 *      才发请求；TTL 到期也只是下次调用时重取，**不挂任何定时器**）。
 *   2. useNearViewport：IntersectionObserver（root=null，天然考虑滚动容器的
 *      裁剪）判断折叠条是否在视口附近（预取 240px）；不在附近就不渲染 <img>
 *      （占位块），滚回来再渲染——离开视口的缩略图会被卸载，浏览器可回收
 *      解码后的位图。
 */
import { useEffect, useState, type RefObject } from "react";
import * as api from "@/lib/runtime";
import type { FileEntry } from "@/lib/types";

const REGISTRY_TTL_MS = 30_000;

let registry: { at: number; promise: Promise<FileEntry[]> } | null = null;

/** 共享的文件登记表（一次 listFiles，面板内所有折叠条共用）。失败不缓存。 */
export function loadFileRegistry(): Promise<FileEntry[]> {
  const now = Date.now();
  if (registry && now - registry.at < REGISTRY_TTL_MS) return registry.promise;
  const promise = api.listFiles().catch((err) => {
    if (registry?.promise === promise) registry = null;
    throw err;
  });
  registry = { at: now, promise };
  return promise;
}

/** 丢弃共享登记表（面板卸载 / 测试隔离用）。 */
export function clearFileRegistry(): void {
  registry = null;
}

export const THUMB_ROOT_MARGIN = "240px";

/** 元素是否在视口附近（含 rootMargin 预取带）。无 IntersectionObserver 的
 *  环境（SSR / 旧 webview）直接返回 true，退回全量渲染。 */
export function useNearViewport(
  ref: RefObject<HTMLElement | null>,
  rootMargin: string = THUMB_ROOT_MARGIN,
): boolean {
  const [near, setNear] = useState<boolean>(() => typeof IntersectionObserver === "undefined");
  useEffect(() => {
    const el = ref.current;
    if (!el || typeof IntersectionObserver === "undefined") return;
    const io = new IntersectionObserver(
      (entries) => {
        const last = entries[entries.length - 1];
        if (last) setNear(last.isIntersecting);
      },
      { rootMargin },
    );
    io.observe(el);
    return () => io.disconnect();
  }, [ref, rootMargin]);
  return near;
}

/** 供组件在渲染期判断是否渲染 <img>：near 才渲染。 */
export function shouldRenderThumbnail(near: boolean, hasFileId: boolean): boolean {
  return near && hasFileId;
}

/** 仅为了测试注入的时钟/重置占位（运行时不需要）。 */
export function __resetThumbnailStateForTests(): void {
  registry = null;
}
