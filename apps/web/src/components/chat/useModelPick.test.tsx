import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { patchSession, createSession } from "@/lib/runtime";
import { pushNotice } from "@/lib/notice";
import type { SessionMeta } from "@/lib/types";
import { useSessions } from "@/lib/store/useSessions";
import { useModelPick } from "./useModelPick";

vi.mock("next-intl", () => ({ useTranslations: () => (key: string) => key }));
vi.mock("next/navigation", () => ({ useRouter: () => ({}) }));
vi.mock("@/lib/notice", () => ({ pushNotice: vi.fn() }));
vi.mock("@/lib/runtime", () => ({ patchSession: vi.fn(), createSession: vi.fn() }));

const binding = { provider: "p", model: "full/id" };
const base = { id: "s", ...binding, thinking_effort: "high" } as SessionMeta;
const persistent = { ...base, thinking_effort: "auto", reasoning_mode: "persistent" } as const;
const config = {
  enabled: true, protocol: "openai-responses", default_model: binding.model,
  model_thinking_efforts: { "full/id": ["low", "high", "ultra"], small: ["low", "high"] },
  model_reasoning_modes: { "full/id": ["standard", "persistent"] },
  model_tags: { "full/id": { tag: "codex" }, small: { tag: "codex" } },
  model_service_tiers: { "full/id": ["follow", "priority"] },
};
function setup(session: SessionMeta | null = base, target: string | null = null, overrides: object = {}) {
  const applySessionPatch = vi.fn();
  const setSessionError = vi.fn();
  const g = { providers: { p: { ...config, ...overrides }, q: config }, agents: [], defaultProvider: "p", applySessionPatch };
  let picker!: ReturnType<typeof useModelPick>;
  let store!: ReturnType<typeof useSessions>;
  function Harness() {
    picker = useModelPick({ session, target, g: g as unknown as Parameters<typeof useModelPick>[0]["g"] });
    store = useSessions({ sessionsRef: { current: [] }, setSessionError, setActiveRunId: vi.fn(),
      setScheduleRun: vi.fn(), pruneTreeCollapsed: vi.fn() });
    return null;
  }
  renderToStaticMarkup(<Harness />);
  return { picker, applySessionPatch, store, setSessionError };
}

beforeEach(() => vi.resetAllMocks());
describe("composer model settings", () => {
  it("requires explicit full-ID support and a local chat", async () => {
    expect(setup(null).picker.persistentAvailable).toBe(true);
    expect(setup(null, "peer:remote").picker.persistentAvailable).toBe(false);
    for (const data of [{ model: "id" }, { remote_peer: "remote" }, { channel: "external" }, { sync_readonly: true }]) {
      const { picker } = setup({ ...base, ...data } as SessionMeta);
      expect(picker.persistentAvailable).toBe(false);
      await picker.pickThinking("persistent");
    }
    expect(patchSession).not.toHaveBeenCalled();
  });

  it("ignores stale derived capabilities after tag removal or protocol changes", async () => {
    for (const session of [null, persistent]) {
      for (const overrides of [{ model_tags: {} }, { protocol: "anthropic" }, { protocol: "openai-compatible" }]) {
        const { picker } = setup(session, null, overrides);
        expect(picker.persistentAvailable).toBe(false);
        expect(picker.persistent).toBe(false);
        if (overrides.protocol !== "openai-compatible") expect(picker.serviceTiers).toEqual([]);
        if (overrides.model_tags) expect(picker.effortLevels).toBeUndefined();
        await picker.pickThinking("persistent");
      }
    }
    expect(setup(base, null, { model_tags: {}, thinking_mode: "none" }).picker.effortLevels).toEqual([]);
    expect(patchSession).not.toHaveBeenCalled();
  });

  it("enters and exits in one PATCH each, with no fixed effort in persistent mode", async () => {
    const { picker, applySessionPatch } = setup();
    vi.mocked(patchSession).mockResolvedValueOnce({ ok: true, session: persistent });
    await picker.pickThinking("persistent");
    expect(patchSession).toHaveBeenCalledTimes(1);
    expect(patchSession).toHaveBeenCalledWith("s", { ...binding, reasoning_mode: "persistent", thinking_effort: "auto" });
    expect(applySessionPatch).toHaveBeenCalledWith("s", { ...binding, reasoning_mode: "persistent", thinking_effort: "auto" }, expect.objectContaining({ ...binding, thinking_effort: "high" }));
    vi.mocked(patchSession).mockResolvedValueOnce({ ok: true, session: { ...base, reasoning_mode: "standard" } });
    await setup(persistent).picker.pickThinking("high");
    expect(patchSession).toHaveBeenCalledTimes(2);
    expect(patchSession).toHaveBeenLastCalledWith("s", { ...binding, reasoning_mode: "standard", thinking_effort: "high" });
  });

  it("keeps the previous choice on transport failure or a legacy success without mode", async () => {
    const { picker, applySessionPatch } = setup();
    vi.mocked(patchSession).mockRejectedValueOnce(new Error("offline")).mockResolvedValueOnce({ ok: true, session: { ...base, thinking_effort: "auto" } });
    for (let i = 0; i < 2; i++) {
      const action = picker.pickThinking("persistent");
      await expect(picker.pendingModelSave("s")).resolves.toBe(false);
      await action;
    }
    expect(pushNotice).toHaveBeenCalledTimes(2);
    expect(applySessionPatch).not.toHaveBeenCalled();
  });

  it("rejects a legacy create response before first send and normalizes the POST", async () => {
    const { store, setSessionError } = setup(null);
    vi.mocked(createSession).mockResolvedValueOnce(base).mockResolvedValueOnce(persistent);
    const opts = { ...binding, reasoning_mode: "persistent", thinking_effort: "high" } as const;
    await expect(store.newSession(undefined, opts)).resolves.toBeNull();
    expect(setSessionError).toHaveBeenLastCalledWith("persistentFailed");
    expect(createSession).toHaveBeenCalledWith(expect.objectContaining({ ...binding, reasoning_mode: "persistent", thinking_effort: "auto" }));
    await expect(store.newSession(undefined, opts)).resolves.toEqual(persistent);
  });

  it("only patches speed on the same binding and never carries paid speed or persistent across providers", async () => {
    const { picker, applySessionPatch } = setup(persistent);
    vi.mocked(patchSession).mockResolvedValueOnce({ ok: true, session: { ...persistent, service_tier: "priority" } });
    await picker.pickServiceTier("priority");
    expect(patchSession).toHaveBeenCalledWith("s", { expected_provider: "p", expected_model: "full/id", service_tier: "priority" });
    expect(applySessionPatch).toHaveBeenCalledWith("s", { service_tier: "priority" }, expect.objectContaining(binding));
    const next = { provider: "q", model: "full/id", reasoning_mode: "standard", thinking_effort: "auto" } as const;
    vi.mocked(patchSession).mockResolvedValueOnce({ ok: true, session: { ...base, ...next, service_tier: "follow" } });
    await setup({ ...persistent, service_tier: "priority" }).picker.pickModel("q", "full/id");
    expect(patchSession).toHaveBeenLastCalledWith("s", next);
    expect(pushNotice).toHaveBeenCalledWith("info", "model.persistentReset · serviceTier.reset", expect.anything());
  });

  it("clamps a model switch and announces the actual downgrade", async () => {
    const next = { provider: "p", model: "small", reasoning_mode: "standard", thinking_effort: "high" } as const;
    vi.mocked(patchSession).mockResolvedValueOnce({ ok: true, session: { ...base, ...next } });
    await setup({ ...base, thinking_effort: "ultra" }).picker.pickModel("p", "small");
    expect(patchSession).toHaveBeenCalledWith("s", next);
    expect(pushNotice).toHaveBeenCalledWith("info", "model.adjusted", expect.anything());
  });
});
