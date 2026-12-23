<script setup lang="ts">
// Portainer's Git updates of a stack, paused by a migration or by a restore to another node:
// shown while their put back is pending, with "Try now" for administrators, and while they stay
// paused on purpose when the page passes a text for it (`paused`).
import { computed } from "vue";
import { useI18n } from "vue-i18n";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiButton from "@/components/ui/UiButton.vue";
import type { GitUpdates } from "@/lib/migrations";

const props = withDefaults(defineProps<{ updates: GitUpdates | null | undefined; admin: boolean; paused?: string }>(), { paused: "" });
const emit = defineEmits<{ retry: [] }>();
const { t } = useI18n();

const pending = computed(() => props.updates?.state === "restore_pending");
const text = computed(() => {
  // Without `kinds` no update is paused: only the record of a moved stack is still to be put right.
  if (pending.value) return t(props.updates?.kinds.length ? "migration.updates.pending" : "migration.updates.record");
  return props.updates?.state === "suspended" ? props.paused : "";
});
</script>

<template>
  <UiAlert v-if="text" :variant="pending ? 'warning' : 'info'" data-testid="git-updates">
    <p>{{ text }}</p>
    <UiButton v-if="pending && admin" class="mt-2" size="sm" variant="secondary" data-testid="git-updates-retry" @click="emit('retry')">
      {{ t("migration.switch.portainerRetry") }}
    </UiButton>
  </UiAlert>
</template>
