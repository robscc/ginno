/**
 * api/scenes.ts（外部会话场景：列表 + 代码下载）单元测试。
 *
 * 打桩 globalThis.fetch，真实走 core.json 的响应解析。代码接口按纯文本取回、
 * 非 2xx 必须抛错——宿主据此把该场景标记为不可用并回退，绝不把错误体当代码。
 */
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("../../i18n/provider", () => ({ currentLocale: () => "zh-CN" }));

import { BASE } from "./core";
import {
  cancelSceneInstall, getExternalSceneCode, getSceneInstallJob, listExternalScenes, listSceneGallery, parseGalleryProblem,
  parseGalleryView, parseInstallJob, parseSceneList, scenePreviewUrl, SceneGalleryError, startSceneInstall, uninstallScene,
} from "./scenes";

const ITEM = {
  id: "pulse", name: "脉冲", version: "1.0.0", renderer: "canvas2d", maxActors: 12, description: "同心圆环", author: "robscc",
  license: "MIT", preview: "docs/pulse.png", bytes: 9216, minHostApi: 1, origin: "index", installed: false, installedVersion: null,
  managed: null, state: "installable",
};
const VIEW = { source: "https://github.com/robscc/ginno-animation-gallery", label: "Ginno Animation Gallery", commit: "a".repeat(40), fetchedAt: 1765760000.5, stale: false, refreshing: false, error: null, items: [ITEM], skipped: [] };
const JOB = {
  id: "0123456789abcdef", scene: "pulse", kind: "install", state: "running", stages: { fetch: "running", validate: "waiting", activate: "waiting" },
  error: null, version: null, startedAt: 1765760000.25,
};
const PROBLEM = JSON.stringify({ code: "ID_CONFLICT", message: "a manually installed scene uses this id" });

afterEach(() => vi.unstubAllGlobals());

describe("api/scenes", () => {
  it("keeps the provenance of gallery-managed scenes and ignores a malformed one", () => {
    const [managed, noSource, brokenDate, manual] = parseSceneList({ scenes: [
      { id: "cycling", name: "自行车赛道", version: "1.1.0", maxActors: 12, renderer: "webgl", managed: "gallery", source: "https://github.com/robscc/ginno-animation-gallery", installedAt: "2026-12-15T10:00:00+0800" },
      { id: "no-source", name: "No source", version: "1.0.0", maxActors: 12, managed: "gallery" },
      { id: "bad-date", name: "Bad date", version: "1.0.0", maxActors: 12, managed: "gallery", source: "https://example.test/x.git", installedAt: 42 },
      { id: "rain", name: "雨滴", version: "0.3.0", maxActors: 12, managed: "manual", source: "https://example.test" },
    ] });
    expect(managed).toEqual({ id: "cycling", name: "自行车赛道", version: "1.1.0", maxActors: 12, renderer: "webgl", managed: "gallery", source: "https://github.com/robscc/ginno-animation-gallery", installedAt: "2026-12-15T10:00:00+0800" });
    expect(Object.isFrozen(managed)).toBe(true);
    // "gallery" without a usable source, or with an unreadable date, degrades to a plain (manual) scene.
    expect(noSource).not.toHaveProperty("managed");
    expect(brokenDate).toMatchObject({ managed: "gallery", source: "https://example.test/x.git" });
    expect(brokenDate).not.toHaveProperty("installedAt");
    expect(manual).not.toHaveProperty("managed");
    expect(manual).not.toHaveProperty("source");
  });
  it("lists external scenes through the shared JSON loader", async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({ scenes: [
      { id: "aquarium", name: "生态鱼缸", version: "1.0.0", maxActors: 12 },
      { id: "orbit", name: "shadow", version: "1.0.0", maxActors: 12 },
      // The cycling scene ships as a WebGL plugin, so its name is free to install.
      { id: "cycling", name: "自行车赛道", version: "1.0.0", maxActors: 18, renderer: "webgl" },
    ] })));
    vi.stubGlobal("fetch", fetchMock);
    expect(await listExternalScenes()).toEqual([
      { id: "aquarium", name: "生态鱼缸", version: "1.0.0", maxActors: 12, renderer: "canvas2d" },
      { id: "cycling", name: "自行车赛道", version: "1.0.0", maxActors: 18, renderer: "webgl" },
    ]);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0][0]).toBe(`${BASE}/scenes`);
  });

  it("downloads a scene's code as text, untouched", async () => {
    const code = "export default function create() { return { render() {} } }\n";
    const fetchMock = vi.fn().mockImplementation(() => Promise.resolve(new Response(code)));
    vi.stubGlobal("fetch", fetchMock);
    expect(await getExternalSceneCode("pixel-town")).toBe(code);
    expect(fetchMock.mock.calls[0][0]).toBe(`${BASE}/scenes/pixel-town/code`);
    expect(await getExternalSceneCode("a/b")).toBe(code);
    expect(fetchMock.mock.calls[1][0]).toBe(`${BASE}/scenes/a%2Fb/code`);
  });

  it("rejects a failed code download instead of returning the error body", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response('{"detail":"not found"}', { status: 404 })));
    await expect(getExternalSceneCode("gone")).rejects.toThrow(/404/);
  });

  describe("gallery", () => {
    it("parses the catalog with local state", () => {
      const view = parseGalleryView({ ...VIEW, stale: true, skipped: [{ id: "broken", reason: "unsupported renderer or entry" }] });
      expect(view).toEqual({ ...VIEW, stale: true, items: [ITEM], skipped: [{ id: "broken", reason: "unsupported renderer or entry" }] });
      expect(Object.isFrozen(view.items[0])).toBe(true);
    });

    it("refreshing is true only when the runtime says so (older runtimes omit it)", () => {
      expect(parseGalleryView({ ...VIEW, refreshing: true }).refreshing).toBe(true);
      expect(parseGalleryView(VIEW).refreshing).toBe(false);
      expect(parseGalleryView({ ...VIEW, refreshing: "yes" }).refreshing).toBe(false);
    });

    it("drops malformed items and keeps the rest", () => {
      const view = parseGalleryView({ ...VIEW, items: [
        ITEM,
        { ...ITEM, id: "Bad-Id" },
        { ...ITEM, id: "nebula", state: "nonsense" },
        { ...ITEM, id: "cycling", renderer: "raytracer" },
        { ...ITEM, id: "x", version: "1.0" },
        { ...ITEM, id: "y", maxActors: 0 },
        null, "text",
        // Duplicates: the first one wins.
        ITEM,
        // Soft fields fall back instead of dropping the row.
        { ...ITEM, id: "storm", preview: "/etc/passwd", bytes: -1, minHostApi: 0, origin: "weird", managed: "robot", installedVersion: "1.0", description: 5 },
      ] });
      expect(view.items.map(item => item.id)).toEqual(["pulse", "storm"]);
      expect(view.items[1]).toMatchObject({ preview: null, bytes: null, minHostApi: 1, origin: "index", managed: null, installedVersion: null, description: "" });
    });

    it("reads an unreadable body as an empty gallery and keeps a nested or plain problem", () => {
      expect(parseGalleryView(null)).toEqual({ source: "", label: "", commit: null, fetchedAt: null, stale: false, refreshing: false, error: null, items: [], skipped: [] });
      expect(parseGalleryView({ ...VIEW, fetchedAt: "soon", error: { code: "SOURCE_UNREADABLE", message: "GIT_TIMEOUT" }, items: "nope", skipped: [{ reason: "x" }] }))
        .toMatchObject({ fetchedAt: null, error: { code: "SOURCE_UNREADABLE", message: "GIT_TIMEOUT" }, items: [], skipped: [] });
      expect(parseGalleryView({ ...VIEW, commit: null })).toMatchObject({ commit: null, fetchedAt: null });
      expect(parseGalleryProblem({ code: "ID_CONFLICT", message: "m" })).toEqual({ code: "ID_CONFLICT", message: "m" });
      expect(parseGalleryProblem({ detail: { code: "ID_CONFLICT", message: "m" } })).toEqual({ code: "ID_CONFLICT", message: "m" });
      expect(parseGalleryProblem({ detail: "not found" })).toBeNull();
      expect(parseGalleryProblem("<html>")).toBeNull();
    });

    it("lists the gallery (optionally refreshed) through the strict loader", async () => {
      const fetchMock = vi.fn().mockImplementation(() => Promise.resolve(new Response(JSON.stringify(VIEW))));
      vi.stubGlobal("fetch", fetchMock);
      expect(await listSceneGallery()).toEqual(VIEW);
      await listSceneGallery({ refresh: true });
      expect(fetchMock.mock.calls.map(call => call[0])).toEqual([`${BASE}/scenes/gallery`, `${BASE}/scenes/gallery?refresh=true`]);
    });

    it("refuses to pass a non-2xx body off as a catalog", async () => {
      vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(PROBLEM, { status: 422 })));
      await expect(listSceneGallery()).rejects.toMatchObject({ name: "SceneGalleryError", code: "ID_CONFLICT", status: 422 });
    });

    it("builds the preview URL next to the gallery", () => {
      expect(scenePreviewUrl("pulse")).toBe(`${BASE}/scenes/gallery/pulse/preview`);
      expect(scenePreviewUrl("a/b")).toBe(`${BASE}/scenes/gallery/a%2Fb/preview`);
    });
  });

  describe("installations", () => {
    it("starts a job with the id and the takeover flag only when asked", async () => {
      const fetchMock = vi.fn().mockImplementation(() => Promise.resolve(new Response(JSON.stringify(JOB), { status: 202 })));
      vi.stubGlobal("fetch", fetchMock);
      expect(await startSceneInstall({ id: "pulse" })).toEqual(JOB);
      await startSceneInstall({ id: "pulse", takeover: true });
      const calls = fetchMock.mock.calls.map(call => [call[0], call[1].method, call[1].body]);
      expect(calls).toEqual([
        [`${BASE}/scenes/installations`, "POST", JSON.stringify({ id: "pulse" })],
        [`${BASE}/scenes/installations`, "POST", JSON.stringify({ id: "pulse", takeover: true })],
      ]);
    });

    it("lifts a refusal into a coded error and rejects an unreadable job", async () => {
      vi.stubGlobal("fetch", vi.fn().mockImplementationOnce(() => Promise.resolve(new Response(PROBLEM, { status: 409 })))
        .mockImplementationOnce(() => Promise.resolve(new Response(JSON.stringify({ ok: true }), { status: 202 }))));
      const refused = await startSceneInstall({ id: "pulse" }).catch(error => error as SceneGalleryError);
      expect(refused).toBeInstanceOf(SceneGalleryError);
      expect(refused).toMatchObject({ code: "ID_CONFLICT", message: "a manually installed scene uses this id", status: 409 });
      await expect(startSceneInstall({ id: "pulse" })).rejects.toMatchObject({ code: "BAD_JOB" });
    });

    it("polls and cancels by job id", async () => {
      const done = { ...JOB, state: "succeeded", stages: { fetch: "passed", validate: "passed", activate: "passed" }, version: "1.0.0" };
      const cancelled = { ...JOB, state: "cancelled", error: { code: "CANCELLED", message: "" }, stages: { fetch: "waiting", validate: "waiting", activate: "waiting" } };
      const fetchMock = vi.fn().mockImplementationOnce(() => Promise.resolve(new Response(JSON.stringify(done))))
        .mockImplementationOnce(() => Promise.resolve(new Response(JSON.stringify(cancelled))));
      vi.stubGlobal("fetch", fetchMock);
      expect(await getSceneInstallJob(JOB.id)).toEqual(done);
      expect(await cancelSceneInstall(JOB.id)).toEqual(cancelled);
      expect(fetchMock.mock.calls.map(call => [call[0], call[1].method])).toEqual([
        [`${BASE}/scenes/installations/${JOB.id}`, undefined], [`${BASE}/scenes/installations/${JOB.id}`, "DELETE"],
      ]);
    });

    it("parses jobs leniently and refuses non-jobs", () => {
      expect(parseInstallJob(JOB)).toEqual(JOB);
      expect(parseInstallJob({ ...JOB, stages: { fetch: "later", validate: 1 }, error: { code: "WRITE_FAILED" }, version: "1.0", startedAt: "x" }))
        .toEqual({ ...JOB, stages: { fetch: "waiting", validate: "waiting", activate: "waiting" }, error: { code: "WRITE_FAILED", message: "" }, version: null, startedAt: null });
      expect(parseInstallJob({ ...JOB, id: "" })).toBeNull();
      expect(parseInstallJob({ ...JOB, state: "paused" })).toBeNull();
      expect(parseInstallJob({ id: JOB.id, state: "running" })).toBeNull();
      expect(parseInstallJob("job")).toBeNull();
    });

    it("uninstalls by id and reports refusals with their code", async () => {
      vi.stubGlobal("fetch", vi.fn()
        .mockImplementationOnce(() => Promise.resolve(new Response(JSON.stringify({ ok: true, id: "pulse", managed: true }))))
        .mockImplementationOnce(() => Promise.resolve(new Response(JSON.stringify({ code: "BUILT_IN_SCENE", message: "orbit" }), { status: 400 })))
        .mockImplementationOnce(() => Promise.resolve(new Response(JSON.stringify({ ok: true, id: "other", managed: false })))));
      expect(await uninstallScene("pulse")).toEqual({ ok: true, id: "pulse", managed: true });
      await expect(uninstallScene("orbit")).rejects.toMatchObject({ code: "BUILT_IN_SCENE", status: 400 });
      await expect(uninstallScene("pulse")).rejects.toMatchObject({ code: "BAD_RESULT" });
    });
  });
});
