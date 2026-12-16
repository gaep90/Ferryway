<script setup lang="ts">
// "Migrate to another node" in the stack page header (administrators). Disabled, with the
// reason as visible text, while a migration is open, when the stack's node is lost, or when the
// central says the stack cannot be migrated.
import { ArrowRightLeft } from "@lucide/vue";
import { computed, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { useRouter } from "vue-router";
import UiButton from "@/components/ui/UiButton.vue";
import { migrationsApi } from "@/lib/migrations";

const props = defineProps<{ stackId: string; missing: boolean; migrationOpen: boolean }>();
const { t, te } = useI18n();
const router = useRouter();
const notMigratable = ref<string | null>(null);

async function load() {
  notMigratable.value = null;
  if (props.missing || props.migrationOpen) return;
  try {
    const answer = await migrationsApi.targets(props.stackId);
    notMigratable.value = answer.migratable.ok ? null : (answer.migratable.reason ?? "other");
  } catch {
    // The central decides again when the migration is created.
    notMigratable.value = null;
  }
}
watch(() => [props.stackId, props.missing, props.migrationOpen], load, { immediate: true });

const reason = computed(() => {
  if (props.migrationOpen) return t("migration.stackActionDisabled.open");
  if (props.missing) return t("migration.stackActionDisabled.missing");
  if (!notMigratable.value) return "";
  const key = `migration.notMigratable.${notMigratable.value}`;
  return te(key) ? t(key) : t("migration.notMigratable.other", { reason: notMigratable.value });
});
</script>

<template>
  <div class="flex flex-col items-start gap-1">
    <UiButton
      variant="secondary"
      size="sm"
      :disabled="Boolean(reason)"
      :aria-describedby="reason ? 'migrate-reason' : undefined"
      data-testid="stack-migrate"
      @click="router.push({ name: 'migration-target', params: { id: stackId } })"
    >
      <ArrowRightLeft class="size-4" aria-hidden="true" />
      {{ t("migration.stackAction") }}
    </UiButton>
    <p v-if="reason" id="migrate-reason" class="max-w-md text-xs text-muted-foreground" data-testid="stack-migrate-reason">
      {{ reason }}
      <RouterLink v-if="missing" :to="{ name: 'restore-wizard', params: { id: stackId } }" class="text-primary hover:underline">{{
        t("migration.target.restoreLink")
      }}</RouterLink>
    </p>
  </div>
</template>
