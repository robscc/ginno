import { BASE, json, jsonStrict } from "./core";

/** An external scene listed by the runtime (session-scene protocol v1). */
export interface ExternalSceneInfo {
  id: string;
  name: string;
  version: string;
  maxActors: number;
  /** canvas2d (protocol v1) draws with a 2D context; webgl (v2) owns an offscreen canvas, e.g. through Three.js. */
  renderer: "canvas2d" | "webgl";
  /** Only scenes the gallery manages carry these three (see scene_gallery.list_scenes). */
  managed?: "gallery";
  source?: string;
  installedAt?: string;
}

const ID = /^[a-z][a-z0-9-]{0,47}$/;
const BUILT_IN = new Set(["orbit"]);
const RENDERERS = ["canvas2d", "webgl"];
const VERSION = /^\d+\.\d+\.\d+$/;

function record(value: unknown): Record<string, unknown> | null {
  return value && typeof value === "object" && !Array.isArray(value) ? (value as Record<string, unknown>) : null;
}

function text(value: unknown, max: number): string | null {
  return typeof value === "string" && value.length <= max ? value : null;
}

/** Keeps only well-formed, unique, non-shadowing entries; anything else is dropped. */
export function parseSceneList(value: unknown): ExternalSceneInfo[] {
  const list = (value as { scenes?: unknown } | null)?.scenes;
  if (!Array.isArray(list)) return [];
  const seen = new Set<string>();
  const scenes: ExternalSceneInfo[] = [];
  for (const raw of list) {
    const item = record(raw);
    if (!item) continue;
    const { id, name, version, maxActors } = item;
    if (typeof id !== "string" || !ID.test(id) || BUILT_IN.has(id) || seen.has(id)) continue;
    if (typeof name !== "string" || !name.trim() || name.length > 80) continue;
    if (typeof version !== "string" || !VERSION.test(version)) continue;
    if (!Number.isInteger(maxActors) || (maxActors as number) < 1 || (maxActors as number) > 60) continue;
    const renderer = item.renderer ?? "canvas2d";
    if (!RENDERERS.includes(renderer as string)) continue;
    seen.add(id);
    // Provenance is optional and only trusted in its entirety: a malformed field drops just that field.
    const source = text(item.source, 512);
    const installedAt = text(item.installedAt, 64);
    const managed = item.managed === "gallery" && source ? { managed: "gallery" as const, source } : {};
    const scene: ExternalSceneInfo = {
      id, name: name.trim(), version, maxActors: maxActors as number, renderer: renderer as ExternalSceneInfo["renderer"],
      ...managed,
      ...(managed && installedAt ? { installedAt } : {}),
    };
    scenes.push(Object.freeze(scene));
  }
  return scenes;
}

/** GET /api/scenes — external scenes under $GINNO_HOME/scenes. */
export async function listExternalScenes(signal?: AbortSignal): Promise<ExternalSceneInfo[]> {
  return parseSceneList(await json(`${BASE}/scenes`, signal ? { signal } : undefined));
}

/** GET /api/scenes/{id}/code — the scene module as text. Never evaluated here. */
export async function getExternalSceneCode(id: string): Promise<string> {
  const response = await fetch(`${BASE}/scenes/${encodeURIComponent(id)}/code`);
  if (!response.ok) throw new Error(`scene code ${response.status}`);
  return response.text();
}

// ---------------------------------------------------------------- scene gallery

export type GalleryItemState = "installable" | "installed" | "update" | "incompatible" | "conflict";
export type GalleryManaged = "gallery" | "manual";

export interface GalleryItem {
  id: string;
  name: string;
  version: string;
  renderer: ExternalSceneInfo["renderer"];
  maxActors: number;
  description: string;
  author: string;
  license: string;
  /** A repository-relative path to a preview image, when the index lists one. */
  preview: string | null;
  bytes: number | null;
  minHostApi: number;
  origin: "index" | "tree";
  installed: boolean;
  installedVersion: string | null;
  managed: GalleryManaged | null;
  state: GalleryItemState;
}

export interface GalleryProblem { code: string; message: string }

export interface GalleryView {
  source: string;
  label: string;
  commit: string | null;
  /** Unix seconds of the last successful fetch. */
  fetchedAt: number | null;
  /** True when the gallery could not be reached and a previous clone is being shown. */
  stale: boolean;
  /** True while the runtime clones the source in the background (stale-while-revalidate). */
  refreshing: boolean;
  error: GalleryProblem | null;
  items: GalleryItem[];
  skipped: { id: string; reason: string }[];
}

const ITEM_STATES: readonly GalleryItemState[] = ["installable", "installed", "update", "incompatible", "conflict"];

function parseProblem(value: unknown): GalleryProblem | null {
  const body = record(value) ?? record(record(value)?.detail);
  if (!body) return null;
  const code = text(body.code, 64);
  if (!code) return null;
  return Object.freeze({ code, message: text(body.message, 500) ?? "" });
}

/** The body's {code, message}; accepts the same object wrapped in `detail` (plain FastAPI style) too. */
export function parseGalleryProblem(value: unknown): GalleryProblem | null {
  const outer = record(value);
  if (!outer) return null;
  return parseProblem(outer) ?? parseProblem(outer.detail) ?? null;
}

function parseItem(value: unknown): GalleryItem | null {
  const row = record(value);
  if (!row) return null;
  const { id, name, version, maxActors, renderer } = row;
  if (typeof id !== "string" || !ID.test(id)) return null;
  if (typeof name !== "string" || !name.trim() || name.length > 80) return null;
  if (typeof version !== "string" || !VERSION.test(version)) return null;
  if (!Number.isInteger(maxActors) || (maxActors as number) < 1 || (maxActors as number) > 60) return null;
  if (!RENDERERS.includes(renderer as string)) return null;
  const state = ITEM_STATES.includes(row.state as GalleryItemState) ? (row.state as GalleryItemState) : null;
  if (!state) return null;
  const installed = row.installed === true;
  const installedVersion = text(row.installedVersion, 32);
  const managed = row.managed === "gallery" || row.managed === "manual" ? row.managed : null;
  const preview = text(row.preview, 240);
  return Object.freeze({
    id, name: name.trim(), version, maxActors: maxActors as number, renderer: renderer as GalleryItem["renderer"],
    description: text(row.description, 500) ?? "", author: text(row.author, 80) ?? "", license: text(row.license, 40) ?? "",
    preview: preview && !preview.startsWith("/") && !preview.includes("..") ? preview : null,
    bytes: Number.isInteger(row.bytes) && (row.bytes as number) >= 0 ? (row.bytes as number) : null,
    minHostApi: Number.isInteger(row.minHostApi) && (row.minHostApi as number) >= 1 ? (row.minHostApi as number) : 1,
    origin: row.origin === "tree" ? "tree" : "index",
    installed, installedVersion: installedVersion && VERSION.test(installedVersion) ? installedVersion : null,
    managed, state,
  });
}

const EMPTY_VIEW: GalleryView = Object.freeze({
  source: "", label: "", commit: null, fetchedAt: null, stale: false, refreshing: false, error: null, items: [], skipped: [],
});

/** GET /api/scenes/gallery — malformed rows are dropped; a malformed body reads as an empty gallery. */
export function parseGalleryView(value: unknown): GalleryView {
  const body = record(value);
  if (!body) return EMPTY_VIEW;
  const items = Array.isArray(body.items) ? body.items.map(parseItem).filter((item): item is GalleryItem => item !== null) : [];
  const seen = new Set<string>();
  const unique = items.filter(item => (seen.has(item.id) ? false : (seen.add(item.id), true)));
  const fetchedAt = typeof body.fetchedAt === "number" && Number.isFinite(body.fetchedAt) ? body.fetchedAt : null;
  const commit = text(body.commit, 64);
  return Object.freeze({
    source: text(body.source, 512) ?? "",
    label: text(body.label, 120) ?? "",
    commit,
    fetchedAt: commit ? fetchedAt : null,
    stale: body.stale === true,
    refreshing: body.refreshing === true,
    error: parseProblem(body.error),
    items: unique,
    skipped: Array.isArray(body.skipped)
      ? body.skipped.map(row => { const r = record(row); const id = text(r?.id, 64); return id ? { id, reason: text(r?.reason, 120) ?? "" } : null; })
        .filter((row): row is { id: string; reason: string } => row !== null)
      : [],
  });
}

export type InstallJobState = "running" | "succeeded" | "failed" | "cancelled";
export type StageState = "waiting" | "running" | "passed" | "failed";
export const INSTALL_STAGES = ["fetch", "validate", "activate"] as const;
export type InstallStage = (typeof INSTALL_STAGES)[number];

export interface InstallJob {
  id: string;
  scene: string;
  kind: "install" | "update";
  state: InstallJobState;
  stages: Record<InstallStage, StageState>;
  error: GalleryProblem | null;
  version: string | null;
  startedAt: number | null;
}

const JOB_STATES: readonly InstallJobState[] = ["running", "succeeded", "failed", "cancelled"];
const STAGE_STATES: readonly StageState[] = ["waiting", "running", "passed", "failed"];

/** A job body, or null when it is not one (the caller then treats the job as unknown). */
export function parseInstallJob(value: unknown): InstallJob | null {
  const body = record(value);
  if (!body) return null;
  const id = text(body.id, 64);
  const scene = text(body.scene, 64);
  if (!id || !scene || !JOB_STATES.includes(body.state as InstallJobState)) return null;
  const raw = record(body.stages);
  const stages = {} as Record<InstallStage, StageState>;
  for (const stage of INSTALL_STAGES) stages[stage] = raw && STAGE_STATES.includes(raw[stage] as StageState) ? (raw[stage] as StageState) : "waiting";
  const version = text(body.version, 32);
  return Object.freeze({
    id, scene, kind: body.kind === "update" ? "update" : "install", state: body.state as InstallJobState, stages,
    error: parseProblem(body.error), version: version && VERSION.test(version) ? version : null,
    startedAt: typeof body.startedAt === "number" && Number.isFinite(body.startedAt) ? body.startedAt : null,
  });
}

/** A gallery error: `code` is the server's machine code (INVALID_INDEX, ID_CONFLICT, …). */
export class SceneGalleryError extends Error {
  readonly code: string;
  readonly status: number | undefined;
  constructor(code: string, message: string, status?: number) {
    super(message || code);
    this.name = "SceneGalleryError";
    this.code = code;
    this.status = status;
  }
}

/** jsonStrict throws a plain Error carrying the body as `cause`; lift it into a coded error. */
function asGalleryError(error: unknown): SceneGalleryError {
  if (error instanceof SceneGalleryError) return error;
  const problem = parseGalleryProblem((error as { cause?: unknown } | null)?.cause);
  return new SceneGalleryError(
    problem?.code ?? "UNREACHABLE",
    problem?.message ?? (error instanceof Error ? error.message : ""),
    (error as { ginnoStatus?: number } | null)?.ginnoStatus,
  );
}

/** jsonStrict + the coded error: every gallery call reports a refusal as SceneGalleryError. */
async function send(input: string, init: RequestInit = {}): Promise<unknown> {
  try {
    return await jsonStrict(input, init);
  } catch (error) {
    throw asGalleryError(error);
  }
}

function jobOf(payload: unknown): InstallJob {
  const job = parseInstallJob(payload);
  if (!job) throw new SceneGalleryError("BAD_JOB", "the runtime returned an unreadable job");
  return job;
}

const JSON_HEADERS = { "Content-Type": "application/json" };

/** GET /api/scenes/gallery?refresh= — the catalog with each item's local state. */
export async function listSceneGallery(options: { refresh?: boolean; signal?: AbortSignal } = {}): Promise<GalleryView> {
  const query = options.refresh ? "?refresh=true" : "";
  return parseGalleryView(await send(`${BASE}/scenes/gallery${query}`, { signal: options.signal }));
}

/** GET /api/scenes/gallery/{id}/preview — the <img src>; the runtime proxies the bitmap. */
export function scenePreviewUrl(id: string): string {
  return `${BASE}/scenes/gallery/${encodeURIComponent(id)}/preview`;
}

/** POST /api/scenes/installations — 202 + the running job; a 4xx carries {code, message}. */
export async function startSceneInstall(body: { id: string; takeover?: boolean }): Promise<InstallJob> {
  return jobOf(await send(`${BASE}/scenes/installations`, { method: "POST", headers: JSON_HEADERS, body: JSON.stringify(body) }));
}

/** GET /api/scenes/installations/{job} — poll until state is not "running". */
export async function getSceneInstallJob(jobId: string): Promise<InstallJob> {
  return jobOf(await send(`${BASE}/scenes/installations/${encodeURIComponent(jobId)}`));
}

/** DELETE /api/scenes/installations/{job} — cancel; a job already moving files reports its real outcome. */
export async function cancelSceneInstall(jobId: string): Promise<InstallJob | null> {
  return parseInstallJob(await send(`${BASE}/scenes/installations/${encodeURIComponent(jobId)}`, { method: "DELETE" }));
}

export interface UninstallResult { ok: boolean; id: string; managed: boolean }

/** DELETE /api/scenes/{id} — remove the directory and its install record (built-ins are refused). */
export async function uninstallScene(id: string): Promise<UninstallResult> {
  const body = record(await send(`${BASE}/scenes/${encodeURIComponent(id)}`, { method: "DELETE" }));
  if (!body || body.ok !== true || body.id !== id) throw new SceneGalleryError("BAD_RESULT", "the runtime did not confirm the removal");
  return { ok: true, id, managed: body.managed === true };
}
