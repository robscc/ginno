/**
 * lib/sceneGallery（场景库界面的纯逻辑）单元测试：按钮状态机、错误码 → 文案键、轮询退避、
 * 卸载后的回退、时间格式化。不涉及 React 与 DOM。
 */
import { describe, expect, it } from "vitest";
import type { GalleryItem, InstallJob } from "./api/scenes";
import {
  formatBytes, formatFetchedAt, formatInstalledAt, galleryErrorKey, nextPollDelay, POLL_MAX_MS, POLL_START_MS,
  normalizeIsoOffset, primaryAction, sceneAfterRemoval, sceneSource, stageView, takeoverOffered, failingStage,
} from "./sceneGallery";

const item = (patch: Partial<GalleryItem> = {}): GalleryItem => ({
  id: "pulse", name: "脉冲", version: "1.0.0", renderer: "canvas2d", maxActors: 12, description: "", author: "", license: "",
  preview: null, bytes: null, minHostApi: 1, origin: "index", installed: false, installedVersion: null, managed: null,
  state: "installable", ...patch,
});
const job = (patch: Partial<InstallJob> = {}): InstallJob => ({
  id: "job", scene: "pulse", kind: "install", state: "running", stages: { fetch: "waiting", validate: "waiting", activate: "waiting" },
  error: null, version: null, startedAt: null, ...patch,
});

describe("sceneGallery / error keys", () => {
  it("maps every code the server emits to a message key", () => {
    const cases: [string, string][] = [
      ["SOURCE_UNREADABLE", "unreachable"], ["SOURCE_UNREACHABLE", "unreachable"], ["INVALID_INDEX", "invalidIndex"],
      ["NOT_FOUND_IN_SOURCE", "notFound"], ["UNSUPPORTED_API", "unsupportedApi"], ["ID_CONFLICT", "idConflict"],
      ["DIGEST_MISMATCH", "digestMismatch"], ["INVALID_MANIFEST", "brokenFiles"], ["INVALID_SOURCE_FILES", "brokenFiles"],
      ["TOO_LARGE", "brokenFiles"], ["INSTALL_IN_PROGRESS", "inProgress"], ["WRITE_FAILED", "writeFailed"], ["CANCELLED", "cancelled"],
    ];
    for (const [code, key] of cases) expect(galleryErrorKey({ code, message: "" })).toBe(key);
  });

  it("recognises a missing git from the connector code in the message", () => {
    expect(galleryErrorKey({ code: "SOURCE_UNREADABLE", message: "GIT_UNAVAILABLE" })).toBe("gitUnavailable");
    expect(galleryErrorKey({ code: "SOURCE_UNREACHABLE", message: "GIT_UNAVAILABLE" })).toBe("gitUnavailable");
    expect(galleryErrorKey({ code: "SOURCE_UNREADABLE", message: "GIT_TIMEOUT" })).toBe("unreachable");
  });

  it("falls back to unknown and handles nothing", () => {
    expect(galleryErrorKey({ code: "SOMETHING_NEW", message: "" })).toBe("unknown");
    expect(galleryErrorKey(null)).toBe("unknown");
    expect(galleryErrorKey(undefined)).toBe("unknown");
  });
});

describe("sceneGallery / primary action", () => {
  it("offers install, use and update by local state", () => {
    expect(primaryAction(item(), null)).toBe("install");
    expect(primaryAction(item({ installed: true, managed: "gallery", state: "installed" }), null)).toBe("use");
    expect(primaryAction(item({ installed: true, managed: "manual", state: "installed" }), null)).toBe("use");
    expect(primaryAction(item({ installed: true, managed: "gallery", state: "update", installedVersion: "0.9.0" }), null)).toBe("update");
  });

  it("never installs an incompatible scene or one shadowing a built-in", () => {
    expect(primaryAction(item({ state: "incompatible", minHostApi: 2 }), null)).toBe("incompatible");
    expect(primaryAction(item({ id: "orbit", state: "conflict" }), null)).toBe("incompatible");
    // Whatever an older attempt did, an incompatible scene never offers a retry.
    expect(primaryAction(item({ state: "incompatible" }), { job: job({ state: "failed" }), problem: null, pending: false })).toBe("incompatible");
    expect(primaryAction(item({ state: "incompatible" }), { job: job(), problem: null, pending: false })).toBe("busy");
  });

  it("is busy while a job runs or the request is in flight, then retry after a failure or cancel", () => {
    expect(primaryAction(item(), { job: job(), problem: null, pending: false })).toBe("busy");
    expect(primaryAction(item(), { job: null, problem: null, pending: true })).toBe("busy");
    expect(primaryAction(item(), { job: job({ state: "failed", error: { code: "DIGEST_MISMATCH", message: "" } }), problem: null, pending: false })).toBe("retry");
    expect(primaryAction(item(), { job: job({ state: "cancelled", error: { code: "CANCELLED", message: "" } }), problem: null, pending: false })).toBe("retry");
    expect(primaryAction(item(), { job: null, problem: { code: "ID_CONFLICT", message: "" }, pending: false })).toBe("retry");
  });

  it("shows use instead of a second install once the job succeeded", () => {
    expect(primaryAction(item({ installed: true, managed: "gallery", state: "installed" }), { job: job({ state: "succeeded" }), problem: null, pending: false })).toBe("use");
  });

  it("offers a takeover only for a manual directory the gallery was refused to replace", () => {
    const conflict = { code: "ID_CONFLICT", message: "" };
    expect(takeoverOffered(item({ installed: true, managed: "manual" }), conflict)).toBe(true);
    expect(takeoverOffered(item(), conflict)).toBe(false);
    expect(takeoverOffered(item({ installed: true, managed: "gallery" }), conflict)).toBe(false);
    expect(takeoverOffered(item({ installed: true, managed: "manual" }), { code: "WRITE_FAILED", message: "" })).toBe(false);
    expect(takeoverOffered(undefined, conflict)).toBe(false);
  });
});

describe("sceneGallery / polling and stages", () => {
  it("backs off from 500 ms to at most 5 s", () => {
    expect(nextPollDelay(0)).toBe(POLL_START_MS);
    expect(nextPollDelay(500)).toBe(750);
    let delay = 0;
    const seen: number[] = [];
    for (let i = 0; i < 12; i++) seen.push(delay = nextPollDelay(delay));
    expect(seen.slice(0, 3)).toEqual([500, 750, 1125]);
    expect(Math.max(...seen)).toBe(POLL_MAX_MS);
    expect(seen.at(-1)).toBe(POLL_MAX_MS);
  });

  it("draws the three stages in order and names the failed one", () => {
    expect(stageView(job({ stages: { fetch: "passed", validate: "failed", activate: "waiting" } })).map(stage => [stage.stage, stage.state, stage.labelKey]))
      .toEqual([["fetch", "passed", "stageFetch"], ["validate", "failed", "stageValidate"], ["activate", "waiting", "stageActivate"]]);
    expect(stageView(null).every(stage => stage.state === "waiting")).toBe(true);
    expect(failingStage(job({ stages: { fetch: "passed", validate: "passed", activate: "failed" } }))).toBe("activate");
    expect(failingStage(job({ stages: { fetch: "running", validate: "waiting", activate: "waiting" } }))).toBe("fetch");
  });
});

describe("sceneGallery / removal, sources and formats", () => {
  it("falls back to the given scene only when the removed one was chosen", () => {
    expect(sceneAfterRemoval("pulse", "pulse", "orbit")).toBe("orbit");
    expect(sceneAfterRemoval("pulse", "cycling", "orbit")).toBe("cycling");
  });

  it("tells built-in, gallery and manual scenes apart", () => {
    expect(sceneSource({ id: "orbit" }, "orbit")).toBe("builtin");
    expect(sceneSource({ id: "pulse", managed: "gallery" }, "orbit")).toBe("gallery");
    expect(sceneSource({ id: "pulse" }, "orbit")).toBe("manual");
  });

  it("formats sizes and tolerates missing ones", () => {
    expect(formatBytes(null)).toBeNull();
    expect(formatBytes(undefined)).toBeNull();
    expect(formatBytes(-1)).toBeNull();
    expect(formatBytes(9216)).toBe("9.0 KB");
    expect(formatBytes(537 * 1024)).toBe("537 KB");
    expect(formatBytes(1.18 * 1024 * 1024)).toBe("1.2 MB");
  });

  it("reads the server's timestamps", () => {
    expect(normalizeIsoOffset("2026-12-15T10:00:00+0800")).toBe("2026-12-15T10:00:00+08:00");
    expect(normalizeIsoOffset("2026-12-15T10:00:00+08:00")).toBe("2026-12-15T10:00:00+08:00");
    const now = new Date("2026-12-15T12:00:00+08:00");
    const stamp = new Intl.DateTimeFormat("en-GB", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" });
    // %z without the colon is still read as the same instant.
    expect(formatInstalledAt("2026-12-15T10:00:00+0800", "en-GB", now)).toBe(stamp.format(new Date("2026-12-15T10:00:00+08:00")));
    expect(formatInstalledAt("2025-01-02T10:00:00+0800", "en-GB", now)).toMatch(/^0?2\/0?1\/2025$/);
    expect(formatInstalledAt("yesterday", "en", now)).toBeNull();
    expect(formatInstalledAt(undefined, "en", now)).toBeNull();
    expect(formatFetchedAt(1765754400, "en-GB")).toBe(stamp.format(new Date(1765754400 * 1000)));
    expect(formatFetchedAt(null, "en")).toBeNull();
  });
});
