/**
 * Scene gallery UI logic without React or the DOM: what a button does for an item, how an
 * error code reads, how fast to poll, and which scene is left after one is removed.
 * Components in components/chat/race/gallery and the settings section both build on this.
 */
import {
  SceneGalleryError,
  INSTALL_STAGES,
  type GalleryItem,
  type GalleryProblem,
  type InstallJob,
  type InstallStage,
  type StageState,
} from "./api/scenes";

/** Window event: detail.id is the scene that was just uninstalled. */
export const SCENE_REMOVED_EVENT = "ginno:scene-removed";

/** Message keys under chat.race.gallery.errors. */
export type GalleryErrorKey =
  | "unreachable" | "invalidIndex" | "notFound" | "unsupportedApi" | "idConflict" | "digestMismatch"
  | "brokenFiles" | "gitUnavailable" | "inProgress" | "writeFailed" | "cancelled" | "sourceMismatch" | "unknown";

const BY_CODE: Readonly<Record<string, GalleryErrorKey>> = {
  SOURCE_UNREADABLE: "unreachable", SOURCE_UNREACHABLE: "unreachable", GIT_TIMEOUT: "unreachable",
  GIT_COMMAND_FAILED: "unreachable", NETWORK: "unreachable",
  INVALID_INDEX: "invalidIndex",
  NOT_FOUND_IN_SOURCE: "notFound",
  UNSUPPORTED_API: "unsupportedApi",
  ID_CONFLICT: "idConflict",
  DIGEST_MISMATCH: "digestMismatch",
  INVALID_MANIFEST: "brokenFiles", INVALID_SOURCE_FILES: "brokenFiles", TOO_LARGE: "brokenFiles",
  INVALID_CODE: "brokenFiles", SOURCE_TOO_LARGE: "brokenFiles",
  GIT_UNAVAILABLE: "gitUnavailable", GIT_NOT_FOUND: "gitUnavailable",
  INSTALL_IN_PROGRESS: "inProgress",
  WRITE_FAILED: "writeFailed",
  CANCELLED: "cancelled",
  SOURCE_MISMATCH: "sourceMismatch",
};

/** The message key for a problem. The server reports a missing git as SOURCE_UNREADABLE + the
 * connector's code in `message`, so that is recognised too. */
export function galleryErrorKey(problem: GalleryProblem | SceneGalleryError | null | undefined): GalleryErrorKey {
  if (!problem) return "unknown";
  // A specific connector code in the message (e.g. GIT_UNAVAILABLE) says more than the generic code.
  return BY_CODE[problem.message] ?? BY_CODE[problem.code] ?? "unknown";
}

/** Which scene the picker shows after `removed` is uninstalled: `fallback` (the built-in) when it was the chosen one. */
export function sceneAfterRemoval(removed: string, current: string, fallback: string): string {
  return removed === current ? fallback : current;
}

/** True when the server refused because a manually installed directory owns the id and a takeover would fix it. */
export function takeoverOffered(item: Pick<GalleryItem, "installed" | "managed"> | null | undefined, problem: GalleryProblem | null): boolean {
  return problem?.code === "ID_CONFLICT" && item?.installed === true && item?.managed === "manual";
}

export type PrimaryAction = "busy" | "retry" | "incompatible" | "install" | "update" | "use";

export interface InstallAttempt {
  /** Null until the server accepted the request. */
  job: InstallJob | null;
  /** The refusal (4xx) or transport failure of the last request; null while one is in flight or succeeded. */
  problem: GalleryProblem | null;
  pending: boolean;
}

/** The one prominent button for an item given its latest install attempt. */
export function primaryAction(item: Pick<GalleryItem, "installed" | "managed" | "state">, attempt: InstallAttempt | null | undefined): PrimaryAction {
  if (attempt?.pending || attempt?.job?.state === "running") return "busy";
  if (item.state === "incompatible" || item.state === "conflict") return "incompatible";
  if (attempt?.job?.state === "failed" || attempt?.job?.state === "cancelled" || attempt?.problem) return "retry";
  if (item.installed && item.managed === "gallery" && item.state === "update") return "update";
  if (item.installed) return "use";
  return "install";
}

/** Polling: 500 ms at first, doubling, never more than 5 s. */
export const POLL_START_MS = 500;
export const POLL_MAX_MS = 5000;

export function nextPollDelay(previous: number): number {
  return Math.min(POLL_MAX_MS, Math.max(POLL_START_MS, Math.round(previous * 1.5)));
}

export const STAGE_LABEL_KEYS = { fetch: "stageFetch", validate: "stageValidate", activate: "stageActivate" } as const;

export interface StageView { stage: InstallStage; state: StageState; labelKey: (typeof STAGE_LABEL_KEYS)[InstallStage] }

/** The job's three stages in order, as the step indicator draws them. */
export function stageView(job: Pick<InstallJob, "stages"> | null | undefined): StageView[] {
  const stages = job?.stages;
  return INSTALL_STAGES.map(stage => ({ stage, state: stages ? stages[stage] : "waiting", labelKey: STAGE_LABEL_KEYS[stage] }));
}

/** The stage to name in "获取失败：…" — the one that failed, else the one running. */
export function failingStage(job: Pick<InstallJob, "stages">): InstallStage {
  const failed = INSTALL_STAGES.find(stage => job.stages[stage] === "failed");
  if (failed) return failed;
  return INSTALL_STAGES.find(stage => job.stages[stage] === "running") ?? "fetch";
}

/** "12.3 KB" / "1.2 MB" from the listed size; null when the index lists none. */
export function formatBytes(bytes: number | null | undefined): string | null {
  if (bytes === null || bytes === undefined || !Number.isFinite(bytes) || bytes < 0) return null;
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(bytes < 10240 ? 1 : 0)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

export type SceneSource = "builtin" | "gallery" | "manual";

/** Where an installed scene came from: `builtinId` (the built-in), the gallery (it has a record), or a manual directory. */
export function sceneSource(scene: { id: string; managed?: "gallery" }, builtinId: string): SceneSource {
  if (scene.id === builtinId) return "builtin";
  return scene.managed === "gallery" ? "gallery" : "manual";
}

export const SCENES_DIR = "~/.ginno/scenes/";

/** Python's `%z` writes `+0800`; the Date parser wants `+08:00`. Anything else is returned as is. */
export function normalizeIsoOffset(value: string): string {
  return value.replace(/([+-]\d{2})(\d{2})$/, "$1:$2");
}

/** "12-15 14:20" in the user's locale; null when the server's timestamp cannot be read. */
export function formatInstalledAt(value: string | undefined, locale: string, now: Date = new Date()): string | null {
  if (!value) return null;
  const date = new Date(normalizeIsoOffset(value));
  if (Number.isNaN(date.getTime())) return null;
  const sameYear = date.getFullYear() === now.getFullYear();
  return new Intl.DateTimeFormat(locale, sameYear ? { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" } : { year: "numeric", month: "2-digit", day: "2-digit" }).format(date);
}

/** "上次检查" time for the gallery's fetchedAt (Unix seconds); null when it never fetched. */
export function formatFetchedAt(seconds: number | null | undefined, locale: string): string | null {
  return typeof seconds === "number" && Number.isFinite(seconds) && seconds > 0
    ? new Intl.DateTimeFormat(locale, { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" }).format(new Date(seconds * 1000))
    : null;
}
