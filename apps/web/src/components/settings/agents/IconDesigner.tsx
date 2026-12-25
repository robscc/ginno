"use client";

import { useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { Check, Pencil, Palette, RotateCcw } from "lucide-react";
import { AgentIcon } from "@/components/icons";
import { AGENT_HEX, agentHex } from "@/lib/theme";
import { blankIcon, iconDesign, styledIcon, isPixelIcon, paintPixel, pixelAt } from "@/lib/agents/pixelIcon";

export const glyphs = [
  "bot", "terminal", "code", "search", "pen-line", "message-square", "book", "star",
  "zap", "boxes", "workflow", "list", "clock", "eye", "brain", "compass", "feather",
  "flask", "globe", "layers", "lightbulb", "rocket", "shield", "wand", "server", "settings",
  "sparkles", "cat", "rabbit", "bird", "coffee", "palette", "languages", "chart", "music", "database",
];

type Design = { icon: string; color: string };

export function IconDesigner({ icon, color, onChange, hero, disabled }: Design & { hero?: boolean; disabled?: boolean; onChange: (value: Design) => void }) {
  const t = useTranslations("settings.agents.studio");
  const dialog = useRef<HTMLDialogElement>(null);
  const [gradient, setGradient] = useState(false);
  const [glyph, setGlyph] = useState("");
  const [pixels, setPixels] = useState(blankIcon);
  const [drawing, setDrawing] = useState(false);
  const [tone, setTone] = useState(color);
  const brush = useRef<boolean | null>(null);
  const active = drawing ? pixels : glyph;
  const hex = agentHex(tone);
  const preview = styledIcon(active, gradient);
  function start() {
    const design = iconDesign(icon);
    setGradient(design.gradient);
    setGlyph(isPixelIcon(design.glyph) ? "bot" : design.glyph);
    setPixels(isPixelIcon(design.glyph) ? design.glyph : blankIcon);
    setDrawing(isPixelIcon(design.glyph));
    setTone(color);
    dialog.current?.showModal();
  }
  return (
    <div className="shrink-0" data-icon-studio>
      <button type="button" disabled={disabled} aria-label={t("design")} title={t("design")} aria-haspopup="dialog" onClick={start}
        className={hero ? "relative grid h-12 w-12 place-items-center rounded-xl" : "inline-flex min-h-[var(--ui-control-h)] items-center gap-2 rounded-lg border border-line px-3 text-xs text-txt"}
        style={hero ? { background: agentHex(color) + "1a", color: agentHex(color) } : undefined}>
        {hero ? <><AgentIcon name={icon} className={iconDesign(icon).gradient ? "h-full w-full" : "h-6 w-6"} />
          {!disabled && <span className="absolute -bottom-1 -right-1 rounded-full border border-line bg-card p-1 text-muted"><Pencil size={11} /></span>}</>
          : <><Palette size={15} style={{ color: agentHex(color) }} />{t("design")}</>}
      </button>
      <dialog ref={dialog} aria-label={t("design")} className="m-auto w-[min(540px,94vw)] rounded-2xl border border-line bg-card p-4 text-txt shadow-xl backdrop:bg-black/40"
        onKeyDown={e => { if (e.key === "Escape") e.stopPropagation(); }}>
        <h3 className="mb-4 text-sm font-semibold">{t("design")}</h3>
        <div className="flex flex-wrap items-center gap-4">
          <div className="flex flex-wrap items-center gap-3 self-start">
            <div className="grid h-20 w-20 place-items-center rounded-2xl" style={{ background: hex + "1a", color: hex }}>
              <AgentIcon name={preview} className={gradient ? "h-full w-full" : "h-10 w-10"} />
            </div>
            <div className="flex flex-col items-center gap-1 text-[11px] text-muted">
              <AgentIcon name={preview} className="h-4 w-4" style={{ color: hex }} />{t("preview")}
            </div>
          </div>
          <div className="min-w-0 flex-[1_1_230px]">
            <div className="mb-2 flex gap-1">
              {[false, true].map(mode => <button type="button" key={String(mode)} aria-pressed={drawing === mode}
                className="rounded-md px-2 py-1 text-xs text-muted aria-pressed:bg-violet/10 aria-pressed:text-violet"
                onClick={() => setDrawing(mode)}>{t(mode ? "draw" : "library")}</button>)}
            </div>
            {drawing ? (
              <div className="flex flex-wrap items-start gap-3">
                <div className="grid w-40 max-w-full touch-none grid-cols-8 gap-px overflow-hidden rounded-lg border border-line bg-line"
                  onPointerCancel={() => { brush.current = null; }} onPointerLeave={() => { brush.current = null; }} onPointerUp={() => { brush.current = null; }}>
                  {Array.from({ length: 64 }, (_, i) => (
                    <button type="button" key={i} aria-label={`${i % 8 + 1}, ${Math.floor(i / 8) + 1}`} aria-pressed={pixelAt(pixels, i)}
                      className="aspect-square bg-card hover:brightness-90 focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-violet"
                      style={{ backgroundColor: pixelAt(pixels, i) ? hex : undefined }}
                      onPointerDown={e => {
                        if (e.button !== 0) return;
                        if (e.currentTarget.hasPointerCapture(e.pointerId)) e.currentTarget.releasePointerCapture(e.pointerId);
                        const on = !pixelAt(pixels, i);
                        brush.current = on;
                        setPixels(p => paintPixel(p, i, on));
                      }}
                      onPointerEnter={e => {
                        const on = brush.current;
                        if (e.buttons === 1 && on !== null) setPixels(p => paintPixel(p, i, on));
                      }}
                      onClick={e => { if (!e.detail) setPixels(p => paintPixel(p, i, !pixelAt(p, i))); }} />
                  ))}
                </div>
                <button type="button" onClick={() => setPixels(blankIcon)} className="flex items-center gap-1 text-xs text-muted hover:text-txt"><RotateCcw size={13} />{t("clear")}</button>
              </div>
            ) : (
              <div className="grid grid-cols-[repeat(auto-fill,minmax(32px,1fr))] gap-1">
                {glyphs.map(name => <button type="button" key={name} title={name} aria-label={name} aria-pressed={glyph === name}
                  className="grid h-8 place-items-center rounded-md border border-transparent text-muted hover:bg-card aria-pressed:bg-card"
                  style={glyph === name ? { color: hex, borderColor: hex } : undefined} onClick={() => setGlyph(name)}>
                  <AgentIcon name={name} className="h-[18px] w-[18px]" />
                </button>)}
              </div>
            )}
          </div>
        </div>
        <div className="mt-3 flex gap-2">
          {[false, true].map(value => <button key={String(value)} type="button" aria-pressed={gradient === value}
            onClick={() => setGradient(value)} className="rounded-lg border border-line px-3 py-1 text-xs aria-pressed:border-violet aria-pressed:text-violet">
            {t(value ? "gradient" : "light")}</button>)}
        </div>
        <div className="mt-3 flex flex-wrap items-center gap-2 border-t border-line pt-3">
          {Object.entries(AGENT_HEX).map(([name, value]) => <button type="button" key={name} aria-label={name} aria-pressed={tone === name}
            className="grid h-6 w-6 place-items-center rounded-full text-white" style={{ background: value }} onClick={() => setTone(name)}>
            {tone === name && <Check size={15} strokeWidth={3} />}
          </button>)}
          <div className="ml-auto flex items-center gap-3 text-xs">
            <button type="button" className="text-muted" onClick={() => dialog.current?.close()}>{t("cancel")}</button>
            <button type="button" className="rounded-lg bg-violet px-3 py-2 text-white disabled:opacity-40" disabled={!active || active === blankIcon}
              onClick={() => { onChange({ icon: preview, color: tone }); dialog.current?.close(); }}>{t("apply")}</button>
          </div>
        </div>
      </dialog>
    </div>
  );
}
