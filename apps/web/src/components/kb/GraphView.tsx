"use client";

import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { forceLink, forceManyBody, forceSimulation, forceX, forceY, select, zoom, zoomIdentity, zoomTransform } from "d3";
import type { Simulation, ZoomBehavior } from "d3";
import { Focus, Maximize, Minus, Plus } from "lucide-react";
import { useTranslations } from "next-intl";
import type { WikiPage } from "@/lib/types";

interface Node { id: string; title: string; x: number; y: number; deg: number; fx?: number | null; fy?: number | null; }
interface Edge { s: string; t: string; }

const MIN_ZOOM = 0.03;
const MAX_ZOOM = 5;

const COL_NODE = "#9a9aa6";
const COL_SEL = "#a78bfa";
const COL_NEIGH = "#c4b5fd";
const COL_EDGE = "#34343f";
const COL_EDGE_HI = "#8b5cf6";

/** Force-directed Wiki graph with an independent pan and zoom viewport. */
export function GraphView({ pages, selected, onSelect }: { pages: WikiPage[]; selected?: string | null; onSelect: (path: string) => void; }) {
  const tKb = useTranslations("kb");
  const wrapRef = useRef<HTMLDivElement | null>(null);
  const svgRef = useRef<SVGSVGElement | null>(null);
  const layerRef = useRef<SVGGElement | null>(null);
  const navigation = useRef<ZoomBehavior<SVGSVGElement, unknown>>();
  const simulation = useRef<Simulation<Node, undefined> | null>(null);
  const [size, setSize] = useState({ w: 800, h: 520 });
  const sizeRef = useRef(size);
  const [hover, setHover] = useState<string | null>(null);
  const [scale, setScale] = useState(1);
  const previousNodes = useRef(new Map<string, Node>());
  const drag = useRef<{ node: Node; pointer: number; x: number; y: number; moved: boolean } | null>(null);
  const [, setFrame] = useState(0);

  const { edges, adjacency, nodes, nodesById } = useMemo(() => {
    const byTitle = new Map<string, WikiPage | null>();
    const byPath = new Map<string, WikiPage>();
    const pathKey = (path: string) => path.replace(/^\.\//, "").replace(/\.(md|markdown)$/i, "").toLowerCase();
    for (const page of pages) {
      byPath.set(pathKey(page.path), page);
      const title = page.title.toLowerCase();
      // An unqualified, ambiguous title cannot identify a particular file.
      byTitle.set(title, byTitle.has(title) ? null : page);
    }
    const deg = new Map<string, number>();
    const seen = new Set<string>();
    const es: Edge[] = [];
    const adj = new Map<string, Set<string>>();
    for (const p of pages) {
      const directory = p.path.slice(0, p.path.lastIndexOf("/") + 1);
      for (const link of p.links || []) {
        const t = byPath.get(pathKey(directory + link)) || byPath.get(pathKey(link)) || byTitle.get(link.toLowerCase());
        if (!t || t.path === p.path) continue;
        const key = [p.path, t.path].sort().join("");
        if (seen.has(key)) continue;
        seen.add(key);
        es.push({ s: p.path, t: t.path });
        deg.set(p.path, (deg.get(p.path) || 0) + 1);
        deg.set(t.path, (deg.get(t.path) || 0) + 1);
        if (!adj.has(p.path)) adj.set(p.path, new Set());
        if (!adj.has(t.path)) adj.set(t.path, new Set());
        adj.get(p.path)!.add(t.path);
        adj.get(t.path)!.add(p.path);
      }
    }
    const ns: Node[] = pages.map((p) => ({
      id: p.path, title: p.title, deg: deg.get(p.path) || 0, x: 0, y: 0,
    }));
    return { edges: es, adjacency: adj, nodes: ns, nodesById: new Map(ns.map(node => [node.id, node])) };
  }, [pages]);

  const hasNodes = nodes.length > 0;
  useLayoutEffect(() => {
    const svg = svgRef.current;
    if (!svg) return;
    const behavior = zoom<SVGSVGElement, unknown>()
      .scaleExtent([MIN_ZOOM, MAX_ZOOM])
      .extent((): [[number, number], [number, number]] => [[0, 0], [sizeRef.current.w, sizeRef.current.h]])
      .filter(event => event.type === "wheel" || (
        !event.button && !event.ctrlKey && !(event.target instanceof Element && event.target.closest("[data-graph-node]"))
      ))
      .on("zoom", event => {
        layerRef.current?.setAttribute("transform", event.transform.toString());
        setScale(event.transform.k);
      });
    const selection = select(svg);
    selection.call(behavior).on("dblclick.zoom", null);
    const { w, h } = sizeRef.current;
    behavior.transform(selection, zoomIdentity.translate(w / 2, h / 2));
    navigation.current = behavior;
    return () => { selection.on(".zoom", null); navigation.current = undefined; };
  }, [hasNodes]);

  useLayoutEffect(() => {
    const el = wrapRef.current;
    if (!el) return;
    const observer = new ResizeObserver(([entry]) => {
      const { width: w, height: h } = entry.contentRect;
      const run = simulation.current;
      if (!w || !h) { run?.stop(); return; }
      const before = sizeRef.current;
      if (w === before.w && h === before.h) {
        if (run && run.alpha() > run.alphaMin()) run.restart();
        return;
      }
      sizeRef.current = { w, h };
      setSize({ w, h });
      const svg = svgRef.current;
      if (svg && navigation.current) {
        const view = zoomTransform(svg);
        navigation.current.transform(select(svg), view.translate((w - before.w) / (2 * view.k), (h - before.h) / (2 * view.k)));
      }
      if (run && run.alpha() > run.alphaMin()) run.restart();
    });
    observer.observe(el);
    return () => observer.disconnect();
  }, [hasNodes]);

  useEffect(() => {
    const { w, h } = sizeRef.current;
    const radius = Math.max(Math.min(w, h) * 0.32, Math.sqrt(nodes.length) * 18);
    nodes.forEach((node, i) => {
      const prior = previousNodes.current.get(node.id);
      const angle = i / nodes.length * Math.PI * 2;
      node.x = prior?.x ?? Math.cos(angle) * radius;
      node.y = prior?.y ?? Math.sin(angle) * radius;
    });
    const run = forceSimulation(nodes)
      .alpha(previousNodes.current.size ? 0.18 : 0.85)
      .velocityDecay(0.65)
      .force("links", forceLink<Node, { source: string; target: string }>(
        edges.map(edge => ({ source: edge.s, target: edge.t })),
      ).id(node => node.id).distance(85).strength(0.4))
      .force("repel", forceManyBody<Node>().strength(-85).distanceMax(500))
      .force("x", forceX<Node>(0).strength(0.025))
      .force("y", forceY<Node>(0).strength(0.025))
      .on("tick", () => setFrame(frame => frame + 1));
    previousNodes.current = nodesById;
    simulation.current = run;
    if (!wrapRef.current?.getBoundingClientRect().width) run.stop();
    setFrame(frame => frame + 1);
    return () => { run.stop(); simulation.current = null; };
  }, [nodes, edges, nodesById]);

  function fitGraph() {
    const svg = svgRef.current;
    if (!svg || !navigation.current || !nodes.length) return;
    const bounds = nodes.reduce((b, node) => ({
      left: Math.min(b.left, node.x), right: Math.max(b.right, node.x),
      top: Math.min(b.top, node.y), bottom: Math.max(b.bottom, node.y),
    }), { left: Infinity, right: -Infinity, top: Infinity, bottom: -Infinity });
    const { w, h } = sizeRef.current;
    const fit = Math.max(MIN_ZOOM, Math.min(1, (w - 90) / Math.max(1, bounds.right - bounds.left),
      (h - 90) / Math.max(1, bounds.bottom - bounds.top)));
    const x = (bounds.left + bounds.right) / 2, y = (bounds.top + bounds.bottom) / 2;
    navigation.current.transform(select(svg), zoomIdentity.translate(w / 2, h / 2).scale(fit).translate(-x, -y));
  }

  function zoomBy(multiplier: number) {
    if (svgRef.current) navigation.current?.scaleBy(select(svgRef.current), multiplier);
  }

  function centerSelected() {
    const node = selected && nodesById.get(selected);
    if (node && svgRef.current) navigation.current?.translateTo(select(svgRef.current), node.x, node.y);
  }

  useEffect(() => {
    const svg = svgRef.current;
    const node = selected && nodesById.get(selected);
    if (!svg || !node || !navigation.current) return;
    const [x, y] = zoomTransform(svg).apply([node.x, node.y]);
    const { w, h } = sizeRef.current;
    if (x < 24 || x > w - 24 || y < 24 || y > h - 24)
      navigation.current.translateTo(select(svg), node.x, node.y);
  }, [selected, nodesById]);

  function onDown(event: React.PointerEvent<SVGGElement>, node: Node) {
    if (event.button !== 0 || !event.isPrimary) return;
    event.currentTarget.setPointerCapture(event.pointerId);
    drag.current = { node, pointer: event.pointerId, x: event.clientX, y: event.clientY, moved: false };
  }

  function onMove(event: React.PointerEvent) {
    const gesture = drag.current, svg = svgRef.current;
    if (!gesture || !svg || gesture.pointer !== event.pointerId) return;
    if (!gesture.moved && Math.hypot(event.clientX - gesture.x, event.clientY - gesture.y) < 4) return;
    if (!gesture.moved) {
      gesture.moved = true;
      simulation.current?.alphaTarget(0.2).restart();
    }
    const rect = svg.getBoundingClientRect();
    const view = zoomTransform(svg);
    [gesture.node.fx, gesture.node.fy] = view.invert([event.clientX - rect.left, event.clientY - rect.top]);
  }

  function finishDrag(event: React.PointerEvent, cancelled = false) {
    const gesture = drag.current;
    if (!gesture || gesture.pointer !== event.pointerId) return;
    drag.current = null;
    gesture.node.fx = gesture.node.fy = null;
    simulation.current?.alphaTarget(0);
    if (!cancelled && !gesture.moved) onSelect(gesture.node.id);
  }

  const focus = hover || selected || null;
  const neigh = focus ? adjacency.get(focus) : null;
  const isHi = (id: string) => id === focus || (!!neigh && neigh.has(id));

  if (!nodes.length) {
    return (
      <div ref={wrapRef} className="flex h-[520px] items-center justify-center text-sm text-faint">
        {tKb("graph.empty")}
      </div>
    );
  }

  const cameraButton = "rounded-md p-1.5 text-muted hover:bg-card2 hover:text-txt disabled:opacity-40";
  return (
    <div
      ref={wrapRef}
      className="relative h-[560px] w-full overflow-hidden rounded-xl border border-line bg-base/40"
      style={{
        backgroundImage:
          "radial-gradient(120% 90% at 50% -10%, rgba(139,92,246,0.12), transparent 55%), radial-gradient(90% 70% at 85% 110%, rgba(96,165,250,0.08), transparent 60%)",
      }}
    >
      <div className="pointer-events-none absolute left-3 top-2 z-10 text-[11px] text-faint">
        {tKb("graph.hint", { pages: nodes.length, links: edges.length })}
      </div>
      <div className="absolute bottom-3 right-3 z-10 flex items-center gap-0.5 rounded-lg border border-line bg-card px-1 py-0.5 shadow-sm">
        <button type="button" className={cameraButton} disabled={scale <= MIN_ZOOM} aria-label={tKb("graph.zoomOut")}
          onClick={() => zoomBy(1 / 1.25)}><Minus size={16} aria-hidden /></button>
        <span className="w-10 text-center text-xs tabular-nums">{Math.round(scale * 100)}%</span>
        <button type="button" className={cameraButton} disabled={scale >= MAX_ZOOM} aria-label={tKb("graph.zoomIn")}
          onClick={() => zoomBy(1.25)}><Plus size={16} aria-hidden /></button>
        {selected && nodesById.has(selected) && <button type="button" className={cameraButton} aria-label={tKb("graph.centerSelected")}
          title={tKb("graph.centerSelected")} onClick={centerSelected}><Focus size={16} aria-hidden /></button>}
        <button type="button" className={cameraButton} aria-label={tKb("graph.fit")}
          title={tKb("graph.fit")} onClick={fitGraph}><Maximize size={16} aria-hidden /></button>
      </div>
      <svg
        ref={svgRef}
        width={size.w}
        height={size.h}
        viewBox={`0 0 ${size.w} ${size.h}`}
        className="block cursor-grab touch-none select-none active:cursor-grabbing"
        onPointerMove={onMove}
        onPointerUp={event => finishDrag(event)}
        onPointerCancel={event => finishDrag(event, true)}
        onLostPointerCapture={event => finishDrag(event, true)}
      >
        <g ref={layerRef}>
          {edges.map((e, i) => {
            const a = nodesById.get(e.s);
            const b = nodesById.get(e.t);
            if (!a || !b) return null;
            const hi = !!focus && (e.s === focus || e.t === focus);
            return <line key={i} x1={a.x} y1={a.y} x2={b.x} y2={b.y} stroke={hi ? COL_EDGE_HI : COL_EDGE} strokeWidth={hi ? 1.6 : 1} strokeOpacity={hi ? 0.9 : focus ? 0.25 : 0.6} />;
          })}
          {nodes.map((n) => {
            const sel = n.id === selected;
            const hi = isHi(n.id);
            const dim = !!focus && !hi;
            const r = 4 + Math.min(n.deg, 8);
            const showLabel = nodes.length <= 60 || hi;
            return (
              <g
                key={n.id}
                transform={`translate(${n.x},${n.y})`}
                data-graph-node
                role="button"
                tabIndex={0}
                aria-label={n.title}
                aria-pressed={sel}
                onKeyDown={e => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); onSelect(n.id); } }}
                className="cursor-pointer"
                onPointerDown={(e) => onDown(e, n)}
                onPointerEnter={() => setHover(n.id)}
                onPointerLeave={() => setHover((h) => (h === n.id ? null : h))}
                opacity={dim ? 0.3 : 1}
              >
                <title>{n.id}</title>
                <circle
                  r={hi ? r + 1.5 : r}
                  fill={sel ? COL_SEL : hi ? COL_NEIGH : COL_NODE}
                  stroke={sel ? "#fff" : "none"}
                  strokeWidth={sel ? 1.5 : 0}
                  style={{
                    transition: "fill .15s ease, r .15s ease",
                    filter: sel || hi ? "drop-shadow(0 0 6px rgba(167,139,250,0.7))" : "none",
                  }}
                />
                {showLabel && (
                  <text x={r + 4} y={3} fontSize={11} className={`pointer-events-none ${hi ? "fill-txt" : "fill-muted"}`}>
                    {n.title.length > 22 ? n.title.slice(0, 22) + "…" : n.title}
                  </text>
                )}
              </g>
            );
          })}
        </g>
      </svg>
    </div>
  );
}
