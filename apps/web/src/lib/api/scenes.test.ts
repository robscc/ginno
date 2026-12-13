/**
 * api/scenes.ts（外部会话场景：列表 + 代码下载）单元测试。
 *
 * 打桩 globalThis.fetch，真实走 core.json 的响应解析。代码接口按纯文本取回、
 * 非 2xx 必须抛错——宿主据此把该场景标记为不可用并回退，绝不把错误体当代码。
 */
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("../../i18n/provider", () => ({ currentLocale: () => "zh-CN" }));

import { BASE } from "./core";
import { getExternalSceneCode, listExternalScenes } from "./scenes";

afterEach(() => vi.unstubAllGlobals());

describe("api/scenes", () => {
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
});
