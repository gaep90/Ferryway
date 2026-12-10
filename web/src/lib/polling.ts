import { onBeforeUnmount, onMounted } from "vue";

/** Why a polling run happens. */
export interface PollRun {
  /** True for timer and tab-visibility runs: nobody asked for them, so the request must not
   * count as user activity (send it with `background: true`). False on mount and for an
   * explicit `refresh()` (after a user action). */
  background: boolean;
}

/**
 * Runs `task` on mount and then every `intervalMs` while the page is visible. Hidden tabs do
 * not poll; becoming visible again refreshes at once. Runs never overlap: a refresh asked during
 * a run happens right after it (as a user run if either asked for one).
 */
export function usePolling(task: (run: PollRun) => Promise<void>, intervalMs: number) {
  let timer: ReturnType<typeof setTimeout> | undefined;
  let stopped = false;
  let running = false;
  let again = false;
  let againBackground = true;

  const visible = () => typeof document === "undefined" || document.visibilityState !== "hidden";

  function schedule() {
    clearTimeout(timer);
    if (!stopped && visible()) timer = setTimeout(() => void run(true), intervalMs);
  }

  async function run(background: boolean): Promise<void> {
    if (stopped) return;
    if (running) {
      againBackground = again ? againBackground && background : background;
      again = true;
      return;
    }
    clearTimeout(timer);
    running = true;
    try {
      let current = background;
      do {
        again = false;
        // The task reports its own errors; polling goes on regardless.
        await task({ background: current }).catch(() => undefined);
        current = againBackground;
        againBackground = true;
      } while (again && !stopped);
    } finally {
      running = false;
    }
    schedule();
  }

  function onVisibility() {
    if (!visible()) clearTimeout(timer);
    else void run(true);
  }

  /** Refresh now after a user action (counts as activity). */
  function refresh(): Promise<void> {
    return run(false);
  }

  onMounted(() => {
    document.addEventListener("visibilitychange", onVisibility);
    void run(false);
  });
  onBeforeUnmount(() => {
    stopped = true;
    clearTimeout(timer);
    document.removeEventListener("visibilitychange", onVisibility);
  });

  return { refresh };
}
