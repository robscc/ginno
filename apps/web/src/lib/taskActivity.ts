// A change invalidates GETs that may already have captured an older snapshot.
// Subscribe only while the corresponding view (counts or details) is in use.
const subscribers = new Set<() => void>();

export function notifyTaskActivity() {
  for (const invalidate of subscribers) invalidate();
}

export function createTaskRefresh(refresh: () => Promise<unknown>) {
  let revision = 0;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let active = false;
  function invalidate() {
    ++revision;
    if (timer !== undefined) return;
    timer = setTimeout(() => {
      timer = undefined;
      void refresh();
    }, 100);
  }
  return {
    start() {
      active = true;
      subscribers.add(invalidate);
    },
    stop() {
      active = false;
      // Do not publish an old read into a newly reopened panel.
      ++revision;
      subscribers.delete(invalidate);
      clearTimeout(timer);
      timer = undefined;
    },
    begin() {
      clearTimeout(timer);
      timer = undefined;
      const atStart = revision;
      return () => {
        if (revision === atStart) return true;
        // A coalesced refresh may have joined the stale request. Follow it
        // once, after the hub has released its in-flight promise.
        if (active && timer === undefined) invalidate();
        return false;
      };
    },
  };
}
