"use client";

import { useEffect, useState, type RefObject } from "react";

/** 元素可用宽度（ResizeObserver；0 = 尚未测得）。
 *
 *  给局部收纳断点用（新设计 2/5：页脚一行四格 ≤240px 折成 2×2、搜索行窄时收文字）。
 *  不用 CSS 容器查询是因为页脚/搜索行内有弹层与外链组件，container-type 会改变
 *  fixed 定位后代的包含块；只读宽度不碰布局。 */
export function useElementWidth(ref: RefObject<HTMLElement | null>): number {
  const [width, setWidth] = useState(0);
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const measure = () => setWidth(Math.round(el.getBoundingClientRect().width));
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(measure);
    ro.observe(el);
    return () => ro.disconnect();
  }, [ref]);
  return width;
}
