<script setup lang="ts">
import { CircleCheck, LogIn } from "@lucide/vue";
import { ref } from "vue";
import { useI18n } from "vue-i18n";
import { setupApi } from "@/api/endpoints";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiButton from "@/components/ui/UiButton.vue";
import { useSetupError } from "./useSetupError";

const props = defineProps<{ setupCode: string }>();
const emit = defineEmits<{ finished: []; codeRejected: []; signIn: [] }>();
const { t } = useI18n();
const { error, handle } = useSetupError(() => emit("codeRejected"));
const busy = ref(false);
const done = ref(false);

async function finish() {
  error.value = "";
  busy.value = true;
  try {
    await setupApi.finish(props.setupCode);
    done.value = true;
    emit("finished");
  } catch (err) {
    handle(err);
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <div v-if="!done" class="space-y-4">
    <p class="text-sm text-zinc-700 dark:text-zinc-300">{{ t("setup.finish.intro") }}</p>
    <ul class="list-disc space-y-1 pl-5 text-sm text-zinc-700 dark:text-zinc-300">
      <li>{{ t("setup.finish.ca") }}</li>
      <li>{{ t("setup.finish.close") }}</li>
      <li>{{ t("setup.finish.audit") }}</li>
    </ul>
    <UiAlert v-if="error" variant="error">{{ error }}</UiAlert>
    <UiButton :loading="busy" data-testid="finish" @click="finish">{{ t("setup.finish.submit") }}</UiButton>
  </div>
  <div v-else class="space-y-4" data-testid="setup-done">
    <p class="flex items-center gap-2 text-lg font-semibold">
      <CircleCheck class="size-6 text-emerald-600 dark:text-emerald-400" aria-hidden="true" />
      {{ t("setup.finish.doneTitle") }}
    </p>
    <p class="text-sm text-zinc-700 dark:text-zinc-300">{{ t("setup.finish.doneText") }}</p>
    <UiButton @click="emit('signIn')">
      <LogIn class="size-4" aria-hidden="true" />
      {{ t("setup.finish.toLogin") }}
    </UiButton>
  </div>
</template>
