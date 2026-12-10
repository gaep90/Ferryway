<script setup lang="ts">
import { Download } from "@lucide/vue";
import { computed, ref } from "vue";
import { useI18n } from "vue-i18n";
import { saveBlob } from "@/lib/download";
import CopyButton from "./CopyButton.vue";
import UiAlert from "./ui/UiAlert.vue";
import UiButton from "./ui/UiButton.vue";

const props = defineProps<{ codes: string[] }>();
const emit = defineEmits<{ done: [] }>();
const { t } = useI18n();
const stored = ref(false);
const asText = computed(() => props.codes.join("\n") + "\n");

function download() {
  saveBlob(new Blob([asText.value], { type: "text/plain" }), "ferryway-recovery-codes.txt");
}
</script>

<template>
  <div class="space-y-4">
    <UiAlert variant="warning" :title="t('recoveryCodes.onceTitle')">{{ t("recoveryCodes.intro") }}</UiAlert>
    <ol
      class="grid grid-cols-1 gap-x-6 gap-y-1.5 rounded-lg border border-zinc-200 bg-zinc-100 p-4 font-mono text-sm sm:grid-cols-2 dark:border-zinc-800 dark:bg-zinc-900"
      :aria-label="t('recoveryCodes.listLabel')"
      data-testid="recovery-codes"
    >
      <li v-for="(code, i) in codes" :key="i" class="flex gap-3">
        <span class="w-5 text-right text-zinc-500" aria-hidden="true">{{ i + 1 }}.</span>
        <span class="tracking-wider">{{ code }}</span>
      </li>
    </ol>
    <div class="flex flex-wrap gap-2">
      <CopyButton :text="asText" :label="t('recoveryCodes.copyAll')" />
      <UiButton variant="secondary" size="sm" @click="download">
        <Download class="size-4" aria-hidden="true" />
        {{ t("recoveryCodes.download") }}
      </UiButton>
    </div>
    <label class="flex items-start gap-2 text-sm">
      <input v-model="stored" type="checkbox" class="mt-0.5 size-4 accent-teal-700" data-testid="recovery-ack" />
      <span>{{ t("recoveryCodes.ack") }}</span>
    </label>
    <UiButton :disabled="!stored" data-testid="recovery-continue" @click="emit('done')">{{ t("common.continue") }}</UiButton>
  </div>
</template>
