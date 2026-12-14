/**
 * One place that tracks scene installations for every surface showing them (the gallery
 * panel, the settings table). A module-level store + useSyncExternalStore keeps both in
 * step: a job started from the settings row is "running" in the panel too, and the
 * server's one-job-per-scene rule (INSTALL_IN_PROGRESS) is never fought over.
 *
 * `installScene` resolves when the job reaches a terminal state so the caller can reload
 * whatever lists it shows; the attempt itself (job / refusal) always lands in the store.
 */
import { useSyncExternalStore } from "react";
import * as api from "@/lib/api/scenes";
import { nextPollDelay, type InstallAttempt } from "@/lib/sceneGallery";

type Attempts = Readonly<Record<string, InstallAttempt>>;

const EMPTY: InstallAttempt = Object.freeze({ job: null, problem: null, pending: false });
let attempts: Attempts = {};
const listeners = new Set<() => void>();
const running = new Set<string>();
const wakes = new Map<string, () => void>();

function emit(next: Attempts) {
  attempts = next;
  for (const listener of listeners) listener();
}

function patch(scene: string, change: Partial<InstallAttempt>) {
  emit({ ...attempts, [scene]: { ...(attempts[scene] ?? EMPTY), ...change } });
}

function sleep(scene: string, ms: number): Promise<void> {
  return new Promise(resolve => {
    const timer = setTimeout(() => { wakes.delete(scene); resolve(); }, ms);
    wakes.set(scene, () => { clearTimeout(timer); wakes.delete(scene); resolve(); });
  });
}

export function subscribeInstallations(listener: () => void): () => void {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

export function getInstallations(): Attempts {
  return attempts;
}

/** The store as a hook: re-renders on every attempt change. */
export function useSceneInstallations(): Attempts {
  return useSyncExternalStore(subscribeInstallations, getInstallations, getInstallations);
}

/**
 * Start (or update) one scene and poll it to the end. Never throws: a refusal or a
 * transport failure becomes the attempt's `problem`, shown by the caller.
 */
export async function installScene(id: string, options: { takeover?: boolean } = {}): Promise<InstallAttempt | undefined> {
  if (running.has(id)) return attempts[id];
  running.add(id);
  patch(id, { job: null, problem: null, pending: true });
  let delay = 0;
  try {
    let job: api.InstallJob;
    try {
      job = await api.startSceneInstall({ id, ...(options.takeover ? { takeover: true } : {}) });
    } catch (error) {
      patch(id, { pending: false, problem: problemOf(error) });
      return attempts[id];
    }
    patch(id, { job, pending: false });
    let failures = 0;
    while (job.state === "running") {
      await sleep(id, (delay = nextPollDelay(delay)));
      // Cancelled (the job now reads cancelled/succeeded) or replaced from another surface: that attempt owns it.
      const current = attempts[id]?.job;
      if (!current || current.id !== job.id || current.state !== "running") break;
      try {
        job = await api.getSceneInstallJob(job.id);
        failures = 0;
      } catch (error) {
        // A dropped poll is retried a few times before the job is reported as lost.
        if (++failures < 3) continue;
        patch(id, { job: null, problem: problemOf(error) });
        break;
      }
      patch(id, { job });
    }
  } finally {
    running.delete(id);
  }
  return attempts[id];
}

/** Cancel the scene's running job; a job already moving files reports its real outcome. */
export async function cancelInstall(id: string): Promise<void> {
  const job = attempts[id]?.job;
  if (!job || job.state !== "running") return;
  let latest: api.InstallJob | null;
  try {
    latest = await api.cancelSceneInstall(job.id);
  } catch (error) {
    // The job keeps running; polling continues so the row does not freeze.
    patch(id, { problem: problemOf(error) });
    return;
  }
  if (latest && attempts[id]?.job?.id === latest.id) patch(id, { job: latest });
  // Wakes the poll loop, which stops on the job's new state.
  wakes.get(id)?.();
}

function problemOf(error: unknown): api.GalleryProblem {
  if (error instanceof api.SceneGalleryError) return { code: error.code, message: error.message };
  // fetch rejecting (runtime down) reads as an unreachable gallery.
  return { code: "UNREACHABLE", message: error instanceof Error ? error.message : String(error) };
}

/** Tests only: drop every attempt so the next case starts clean. */
export function resetInstallationsForTests(): void {
  for (const wake of wakes.values()) wake();
  attempts = {};
  running.clear();
  listeners.clear();
}
