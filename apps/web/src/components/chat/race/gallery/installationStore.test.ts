/**
 * installationStore（场景安装任务跟踪）单元测试：发起安装后轮询到终态、请求体只在
 * 明确要求时带 takeover、拒绝（4xx）落到 problem、取消、轮询丢失。
 * api 层整体打桩；计时用假时钟推进。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/lib/api/scenes", () => ({
  startSceneInstall: vi.fn(),
  getSceneInstallJob: vi.fn(),
  cancelSceneInstall: vi.fn(),
  SceneGalleryError: class SceneGalleryError extends Error {
    code: string;
    constructor(code: string, message = "") { super(message || code); this.code = code; }
  },
}));

import * as api from "@/lib/api/scenes";
import type { InstallJob } from "@/lib/api/scenes";
import { cancelInstall, getInstallations, installScene, resetInstallationsForTests, subscribeInstallations } from "./installationStore";

const mocked = vi.mocked(api);
const JOB: InstallJob = {
  id: "job1", scene: "pulse", kind: "install", state: "running", stages: { fetch: "running", validate: "waiting", activate: "waiting" },
  error: null, version: null, startedAt: 1,
};
const FAILED: InstallJob = { ...JOB, state: "failed", stages: { fetch: "passed", validate: "failed", activate: "waiting" }, error: { code: "DIGEST_MISMATCH", message: "manifest does not match" } };
const DONE: InstallJob = { ...JOB, state: "succeeded", stages: { fetch: "passed", validate: "passed", activate: "passed" }, version: "1.0.0" };

beforeEach(() => { resetInstallationsForTests(); vi.useFakeTimers(); mocked.startSceneInstall.mockReset(); mocked.getSceneInstallJob.mockReset(); mocked.cancelSceneInstall.mockReset(); });
afterEach(() => { vi.useRealTimers(); });

/** Runs the store's timers in 1 s steps until `predicate` holds or the budget is spent. */
async function advanceUntil(predicate: () => boolean, budgetMs = 90_000) {
  for (let waited = 0; !predicate() && waited < budgetMs; waited += 1000) await vi.advanceTimersByTimeAsync(1000);
  expect(predicate()).toBe(true);
}

describe("installationStore", () => {
  it("tracks a job from acceptance through the stages to success, notifying subscribers", async () => {
    mocked.startSceneInstall.mockResolvedValue(JOB);
    mocked.getSceneInstallJob
      .mockResolvedValueOnce({ ...JOB, stages: { fetch: "passed", validate: "running", activate: "waiting" } } as InstallJob)
      .mockResolvedValueOnce(DONE);
    const seen: string[] = [];
    subscribeInstallations(() => seen.push(getInstallations().pulse?.job?.state ?? (getInstallations().pulse?.pending ? "pending" : "none")));

    const done = installScene("pulse");
    expect(getInstallations().pulse).toMatchObject({ pending: true, job: null, problem: null });
    await vi.advanceTimersByTimeAsync(0);
    expect(getInstallations().pulse).toMatchObject({ pending: false, job: { id: "job1", state: "running" } });
    expect(mocked.getSceneInstallJob).not.toHaveBeenCalled();
    await advanceUntil(() => getInstallations().pulse?.job?.state === "succeeded");
    expect(await done).toMatchObject({ job: { id: "job1", state: "succeeded", version: "1.0.0" }, problem: null });
    expect(mocked.getSceneInstallJob).toHaveBeenCalledTimes(2);
    expect(mocked.getSceneInstallJob.mock.calls[0][0]).toBe("job1");
    expect(seen).toEqual(["pending", "running", "running", "succeeded"]);
  });

  it("sends only the id unless a takeover is asked for", async () => {
    mocked.startSceneInstall.mockResolvedValue(JOB);
    mocked.getSceneInstallJob.mockResolvedValue(DONE);
    void installScene("pulse");
    await vi.advanceTimersByTimeAsync(0);
    expect(mocked.startSceneInstall).toHaveBeenCalledWith({ id: "pulse" });
    resetInstallationsForTests();
    void installScene("pulse", { takeover: true });
    await vi.advanceTimersByTimeAsync(0);
    expect(mocked.startSceneInstall).toHaveBeenLastCalledWith({ id: "pulse", takeover: true });
  });

  it("keeps a refusal as the attempt's problem and leaves no job", async () => {
    mocked.startSceneInstall.mockRejectedValue(new api.SceneGalleryError("ID_CONFLICT", "a manually installed scene uses this id", 409));
    const result = await installScene("pulse");
    expect(result).toMatchObject({ pending: false, job: null, problem: { code: "ID_CONFLICT", message: "a manually installed scene uses this id" } });
    expect(mocked.getSceneInstallJob).not.toHaveBeenCalled();
  });

  it("reads a transport failure as an unreachable gallery", async () => {
    mocked.startSceneInstall.mockRejectedValue(new TypeError("fetch failed"));
    expect(await installScene("pulse")).toMatchObject({ problem: { code: "UNREACHABLE", message: "fetch failed" } });
  });

  it("does not start a second job for the same scene while one is in flight", async () => {
    let release!: (job: typeof JOB) => void;
    mocked.startSceneInstall.mockImplementation(() => new Promise(resolve => { release = resolve; }));
    const first = installScene("pulse");
    await installScene("pulse");
    expect(mocked.startSceneInstall).toHaveBeenCalledTimes(1);
    release(JOB);
    await vi.advanceTimersByTimeAsync(0);
    mocked.getSceneInstallJob.mockResolvedValue(DONE);
    await advanceUntil(() => getInstallations().pulse?.job?.state === "succeeded");
    await first;
  });

  it("shows a failed stage and its code, and a retry after it", async () => {
    mocked.startSceneInstall.mockResolvedValue(JOB);
    mocked.getSceneInstallJob.mockResolvedValue(FAILED);
    const first = installScene("pulse");
    await advanceUntil(() => getInstallations().pulse?.job?.state === "failed");
    expect(await first).toMatchObject({ job: { state: "failed", stages: { validate: "failed" }, error: { code: "DIGEST_MISMATCH" } } });
    mocked.getSceneInstallJob.mockResolvedValue(DONE);
    const retry = installScene("pulse");
    await vi.advanceTimersByTimeAsync(0);
    expect(mocked.startSceneInstall).toHaveBeenCalledTimes(2);
    await advanceUntil(() => getInstallations().pulse?.job?.state === "succeeded");
    await retry;
  });

  it("cancels through the job id and stops polling once the job is no longer running", async () => {
    const cancelled: InstallJob = { ...JOB, state: "cancelled", error: { code: "CANCELLED", message: "" } };
    mocked.startSceneInstall.mockResolvedValue(JOB);
    mocked.getSceneInstallJob.mockResolvedValue(JOB);
    mocked.cancelSceneInstall.mockResolvedValue(cancelled);
    const done = installScene("pulse");
    await vi.advanceTimersByTimeAsync(0);
    await cancelInstall("pulse");
    expect(mocked.cancelSceneInstall).toHaveBeenCalledWith("job1");
    expect(getInstallations().pulse?.job).toEqual(cancelled);
    await done;
    expect(getInstallations().pulse?.job?.state).toBe("cancelled");
    expect(mocked.getSceneInstallJob).not.toHaveBeenCalled();
  });

  it("keeps polling when the cancel request itself fails", async () => {
    mocked.startSceneInstall.mockResolvedValue(JOB);
    mocked.getSceneInstallJob.mockResolvedValue(JOB);
    mocked.cancelSceneInstall.mockRejectedValue(new api.SceneGalleryError("JOB_NOT_FOUND", "job1", 404));
    const done = installScene("pulse");
    await vi.advanceTimersByTimeAsync(0);
    await cancelInstall("pulse");
    expect(getInstallations().pulse).toMatchObject({ job: { state: "running" }, problem: { code: "JOB_NOT_FOUND" } });
    await advanceUntil(() => mocked.getSceneInstallJob.mock.calls.length >= 2);
    expect(getInstallations().pulse?.job?.state).toBe("running");
    resetInstallationsForTests();
    await done;
  });

  it("gives up on a job whose status cannot be read and reports it", async () => {
    mocked.startSceneInstall.mockResolvedValue(JOB);
    mocked.getSceneInstallJob.mockRejectedValue(new api.SceneGalleryError("JOB_NOT_FOUND", "job1", 404));
    const done = installScene("pulse");
    await advanceUntil(() => getInstallations().pulse?.problem !== null && getInstallations().pulse?.problem !== undefined, 90_000);
    await done;
    expect(getInstallations().pulse).toMatchObject({ job: null, problem: { code: "JOB_NOT_FOUND" } });
    expect(mocked.getSceneInstallJob).toHaveBeenCalledTimes(3);
  });
});
