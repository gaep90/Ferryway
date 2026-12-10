import { defineStore } from "pinia";
import { ref } from "vue";
import { setupApi } from "@/api/endpoints";
import type { SetupStatus } from "@/api/types";

/** Whether the central is in first-install mode. Holds no secret: the setup code stays in the wizard. */
export const useSetupStore = defineStore("setup", () => {
  const status = ref<SetupStatus | null>(null);
  const failed = ref(false);

  async function load(force = false): Promise<SetupStatus | null> {
    if (status.value && !force) return status.value;
    try {
      status.value = await setupApi.status();
      failed.value = false;
    } catch {
      failed.value = true;
    }
    return status.value;
  }

  function markReady() {
    status.value = { mode: "ready" };
  }

  return { status, failed, load, markReady };
});
