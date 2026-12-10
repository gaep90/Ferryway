import { defineStore } from "pinia";
import { ref } from "vue";
import { alertsApi } from "@/api/alerts";

/** Unread alert count for the menu badge. Refreshed in the background (never extends the
 * session) and right after the user reads alerts. */
export const useAlertsStore = defineStore("alerts", () => {
  const unread = ref(0);
  const open = ref(0);

  async function refresh(background = true): Promise<void> {
    try {
      const summary = await alertsApi.summary({ background });
      unread.value = summary.unread;
      open.value = summary.open;
    } catch {
      // The badge keeps its last value; the next refresh tries again.
    }
  }

  function set(summary: { unread: number; open: number }) {
    unread.value = summary.unread;
    open.value = summary.open;
  }

  return { unread, open, refresh, set };
});

/** How often the menu badge is refreshed. */
export const ALERTS_BADGE_POLL_MS = 30_000;
