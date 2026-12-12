import { defineStore } from "pinia";
import { ref } from "vue";
import { alertsApi } from "@/api/alerts";

/** Unread alert count for the menu badge. Refreshed in the background (never extends the
 * session) and right after the user reads alerts. Responses are applied in the order they were
 * asked for: a summary requested before a newer refresh or `set()` that is already applied is
 * dropped, so a slow background poll cannot bring back a stale count. */
export const useAlertsStore = defineStore("alerts", () => {
  const unread = ref(0);
  const open = ref(0);
  let requested = 0;
  let applied = 0;

  function apply(seq: number, summary: { unread: number; open: number }) {
    if (seq < applied) return;
    applied = seq;
    unread.value = summary.unread;
    open.value = summary.open;
  }

  async function refresh(background = true): Promise<void> {
    const seq = ++requested;
    try {
      apply(seq, await alertsApi.summary({ background }));
    } catch {
      // The badge keeps its last value; the next refresh tries again.
    }
  }

  function set(summary: { unread: number; open: number }) {
    apply(++requested, summary);
  }

  return { unread, open, refresh, set };
});

/** How often the menu badge is refreshed. */
export const ALERTS_BADGE_POLL_MS = 30_000;
