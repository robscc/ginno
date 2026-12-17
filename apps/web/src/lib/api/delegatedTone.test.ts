import { beforeEach, expect, it, vi } from "vitest";
import { jsonStrict } from "./core";
import { loadTone, saveTone, toneKey } from "./delegatedTone";

vi.mock("./core", () => ({ BASE: "/api", H: {}, jsonStrict: vi.fn() }));
const request = vi.mocked(jsonStrict);
const signal = new AbortController().signal;
const key = "mock:demo:chat#1";
beforeEach(() => request.mockReset());

it("uses the sending instance and full binding, including embedded colons", async () => {
  expect(toneKey({ instance_id: "mock", binding_ref: "demo:chat#1" })).toBe(key);
  for (const instance_id of ["", "a:b", "a/b", "a b", "x".repeat(512)]) {
    expect(toneKey({ instance_id, binding_ref: "demo" })).toBeNull();
  }
  request.mockResolvedValue({ prefs: { [key]: { tone_text: "private" } } });
  expect(await loadTone(key, signal)).toBe("private");
  expect(await loadTone("other:demo:chat#1", signal)).toBe("");
  expect(await loadTone("mock:demo:chat#2", signal)).toBe("");
});

it("rejects bad reads and mismatched acknowledgements and allows explicit retry", async () => {
  request.mockResolvedValueOnce({ prefs: { [key]: {} } });
  await expect(loadTone(key, signal)).rejects.toThrow();
  request.mockResolvedValueOnce({ contact_key: "other", tone_text: "a" });
  await expect(saveTone(key, "a")).rejects.toThrow();
  request.mockResolvedValueOnce({ contact_key: key, tone_text: null });
  expect(await saveTone(key, "")).toBe("");
  expect(request).toHaveBeenLastCalledWith("/api/delegated-chat/voice-prefs/mock%3Ademo%3Achat%231",
    expect.objectContaining({ method: "PUT", body: '{"tone_text":""}' }));
});

it("waits for a pending save on reselect and never queues duplicate writes", async () => {
  let finish!: () => void;
  request.mockReturnValueOnce(new Promise((resolve) => {
    finish = () => resolve({ contact_key: key, tone_text: "new" });
  })).mockResolvedValueOnce({ prefs: { [key]: { tone_text: "new" } } });
  const saving = saveTone(key, "new");
  const loading = loadTone(key, signal);
  await expect(saveTone(key, "old")).rejects.toThrow();
  expect(request).toHaveBeenCalledTimes(1);
  finish();
  await saving;
  expect(await loading).toBe("new");
  expect(request).toHaveBeenCalledTimes(2);
});
