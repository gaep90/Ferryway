<script setup lang="ts">
// Stack page banner while a migration of the stack is open (every role): what is going on and a
// link to the migration. After 7 days of waiting for the confirmation it turns to the warning
// tone and says how long it has waited.
import { computed, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import UiAlert from "@/components/ui/UiAlert.vue";
import { useLocale } from "@/i18n";
import { formatDateTime } from "@/lib/format";
import { migrationsApi, originStartFailed, waitingLong, type MigrationDetail } from "@/lib/migrations";

const props = defineProps<{ migration: { id: string; state: string } }>();
const { t } = useI18n();
const { locale } = useLocale();
const detail = ref<MigrationDetail | null>(null);

async function load() {
  try {
    detail.value = await migrationsApi.get(props.migration.id, { background: true });
  } catch {
    detail.value = null;
  }
}
// The stack page polls; the banner reads the migration again when its state changes.
watch(() => `${props.migration.id}:${props.migration.state}`, load, { immediate: true });

const names = computed(() => ({
  from: detail.value?.from_node_name ?? "",
  to: detail.value?.to_node_name ?? "",
  days: detail.value?.waiting_days ?? 0,
  date: formatDateTime(detail.value?.switched_at, locale.value),
}));
const look = computed<{ variant: "info" | "success" | "warning" | "error"; text: string }>(() => {
  const s = props.migration.state;
  if (!detail.value) return { variant: s === "rollback_failed" ? "error" : "info", text: t(s === "rollback_failed" ? "migration.banner.stopped" : "migration.banner.opened") };
  if (s === "pending_confirmation") {
    if (detail.value.can.return_lost || detail.value.arrival_healthy === false) return { variant: "error", text: t("migration.banner.newNotWell", names.value) };
    return waitingLong(detail.value)
      ? { variant: "warning", text: t("migration.banner.pendingLong", names.value) }
      : { variant: "info", text: t("migration.banner.pending", names.value) };
  }
  if (s === "rollback_failed") return { variant: "error", text: t("migration.banner.stopped") };
  if (s === "rolled_back" && originStartFailed(detail.value)) return { variant: "error", text: t("migration.banner.notStarted", names.value) };
  if (s === "rolled_back") return { variant: "warning", text: t("migration.banner.attention", names.value) };
  // Nothing runs: the migration waits for the user.
  if (s === "ready" || s === "precopied") return { variant: "info", text: t("migration.banner.toContinue", names.value) };
  return { variant: "info", text: t("migration.banner.running", names.value) };
});
</script>

<template>
  <UiAlert :variant="look.variant" data-testid="migration-banner">
    <p>{{ look.text }}</p>
    <RouterLink
      :to="{ name: 'migration', params: { id: migration.id } }"
      class="mt-1 inline-block font-medium text-primary hover:underline"
      data-testid="migration-banner-link"
      >{{ t("migration.open") }}</RouterLink
    >
  </UiAlert>
</template>
